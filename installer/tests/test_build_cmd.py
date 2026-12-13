"""Unit tests for `p4m test build` and PrometheusTestContainer.build_app. Run: python -m unittest discover -s tests"""

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import dockercli  # noqa: E402
import p4m  # noqa: E402
import testenv  # noqa: E402


class Result:
    def __init__(self, returncode=0, stdout=""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, ""


class BuildAppTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.box = testenv.PrometheusTestContainer(Path(self.dir.name) / "prometheus", self.dir.name)
        self.calls = []

    def build(self, result):
        def docker(*args, **kwargs):
            self.calls.append((args, kwargs))
            if isinstance(result, Exception):
                raise result
            return result if args[0] == "exec" else Result()
        out = Path(self.dir.name) / "out" / "after"
        with mock.patch.object(testenv, "_docker", docker):
            return self.box.build_app(out, {"API_HOST_DEV": "https://api.x"}, timeout=5), out

    def test_builds_for_development_with_the_env_then_copies_the_build_out(self):
        (ok, message), out = self.build(Result(0, "Built project successfully"))
        self.assertTrue(ok, message)
        (exec_args, exec_kwargs), (cp_args, _) = self.calls
        self.assertEqual(exec_args[:3], ("exec", "-e", "API_HOST_DEV=https://api.x"))
        self.assertIn(f"--environment=development --output-path={testenv.APP_DIR}", exec_args[-1])
        self.assertEqual(exec_kwargs["timeout"], 5)
        self.assertEqual(cp_args, ("cp", f"{self.box.name}:{testenv.APP_DIR}/.", str(out)))

    def test_a_failed_build_returns_its_output_and_copies_nothing(self):
        (ok, message), _ = self.build(Result(1, "Build Error: oops"))
        self.assertFalse(ok)
        self.assertIn("Build Error: oops", message)
        self.assertEqual(len(self.calls), 1)

    def test_a_build_past_its_timeout_fails_with_a_message(self):
        (ok, message), _ = self.build(dockercli.DockerTimeout("slow"))
        self.assertFalse(ok)
        self.assertIn("did not finish within 5s", message)


class BuildCommandTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.checkout = Path(self.dir.name) / "prometheus"
        (self.checkout / ".git").mkdir(parents=True)
        for name, value in (("ensure_docker", mock.Mock()), ("migrate_legacy_layout", mock.Mock())):
            patcher = mock.patch.object(p4m, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_build(self, built):
        box = mock.Mock(name="box", **{"ensure.return_value": False, "sync.return_value": ["a.js"],
                                       "build_app.return_value": built})
        box.name = "p4m-test-prometheus-x"
        out = io.StringIO()
        with mock.patch.object(testenv, "PrometheusTestContainer", return_value=box), \
                mock.patch.object(p4m, "base_url_env", return_value={"prometheus": {"API_HOST_DEV": "https://api.d"}}), \
                mock.patch.object(p4m.inuse, "using", return_value=contextlib.nullcontext()), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                code = p4m.main(["test", "build", "--src", str(self.checkout), "--out", "/tmp/dist"])
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), box

    def test_builds_the_checkout_as_it_is_against_the_stack_urls(self):
        code, out, box = self.run_build((True, "development build copied to /tmp/dist"))
        self.assertEqual(code, 0)
        box.sync.assert_called_once_with()             # no merge with dev: the branch as it is
        box.build_app.assert_called_once_with("/tmp/dist", {"API_HOST_DEV": "https://api.d"})
        self.assertIn("copied to /tmp/dist", out)

    def test_a_failed_build_exits_non_zero_with_its_message(self):
        code, out, _ = self.run_build((False, "development build failed:\nBuild Error"))
        self.assertNotEqual(code, 0)
        self.assertIn("Build Error", out)


if __name__ == "__main__":
    unittest.main()
