"""Unit tests for `p4m test prepare prometheus`. Run: python -m unittest discover -s tests"""

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import p4m  # noqa: E402
import testenv  # noqa: E402


class PrepareCommandTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.checkout = Path(self.dir.name) / "prometheus"
        (self.checkout / ".git").mkdir(parents=True)
        for name, value in (("ensure_docker", mock.Mock()), ("migrate_legacy_layout", mock.Mock())):
            p = mock.patch.object(p4m, name, value)
            p.start()
            self.addCleanup(p.stop)

    def run_prepare(self, prepare, *extra):
        out = io.StringIO()
        with mock.patch.object(testenv, "prepare_prometheus", prepare), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(out):
            code = p4m.main(["test", "prepare", "prometheus", *extra])
        return code, out.getvalue()

    def test_ready_is_a_no_op(self):
        prepare = mock.Mock(return_value=(False, False))
        code, out = self.run_prepare(prepare, "--checkout", str(self.checkout))
        self.assertEqual(code, 0)
        prepare.assert_called_once_with(self.checkout.resolve())
        self.assertIn("already ready", out)
        self.assertIn(f"preparing the prometheus checkout {self.checkout.resolve()}", out)
        self.assertNotIn("testing", out)

    def test_missing_image_reports_build_and_install(self):
        code, out = self.run_prepare(mock.Mock(return_value=(True, True)), "--checkout", str(self.checkout))
        self.assertEqual(code, 0)
        self.assertIn("built the test image", out)
        self.assertIn("installed node_modules", out)

    def test_missing_stamp_reports_install_only(self):
        code, out = self.run_prepare(mock.Mock(return_value=(False, True)), "--checkout", str(self.checkout))
        self.assertEqual(code, 0)
        self.assertNotIn("built the test image", out)
        self.assertIn("installed node_modules", out)

    def test_failure_is_a_clear_error_and_exit_1(self):
        failing = mock.Mock(side_effect=testenv.TestEnvError("npm install into v failed (exit 1)"))
        code, out = self.run_prepare(failing, "--checkout", str(self.checkout))
        self.assertEqual(code, 1)
        self.assertIn("npm install into v failed", out)
        self.assertNotIn("Traceback", out)

    def check(self, ready):
        out = io.StringIO()
        prepare = mock.Mock()
        with mock.patch.object(testenv, "prometheus_ready", ready), \
                mock.patch.object(testenv, "prepare_prometheus", prepare), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(out):
            code = p4m.main(["test", "prepare", "prometheus", "--check", "--checkout", str(self.checkout)])
        prepare.assert_not_called()                 # a check never builds or installs
        return code, out.getvalue()

    def test_check_ready_exits_0_with_one_line(self):
        ready = mock.Mock(return_value=True)
        code, out = self.check(ready)
        ready.assert_called_once_with(self.checkout.resolve())
        self.assertEqual(code, 0)
        self.assertEqual(len(out.strip().splitlines()), 1)
        self.assertIn("ready", out)

    def test_check_cold_exits_not_ready_with_one_line(self):
        code, out = self.check(mock.Mock(return_value=False))
        self.assertEqual(code, p4m.PREPARE_NOT_READY)
        self.assertEqual(code, 3)                   # not argparse's 2, not a generic error's 1
        self.assertEqual(len(out.strip().splitlines()), 1)
        self.assertIn("not ready", out)

    def test_check_that_cannot_tell_is_an_error_not_cold(self):
        code, out = self.check(mock.Mock(side_effect=testenv.TestEnvError("docker failed")))
        self.assertEqual(code, 1)
        self.assertIn("docker failed", out)

    def test_defaults_to_the_run_workspace_checkout(self):
        prepare = mock.Mock(return_value=(False, False))
        with mock.patch.dict("os.environ", {"P4M_WORKSPACE": self.dir.name}):
            self.assertEqual(self.run_prepare(prepare)[0], 0)
        prepare.assert_called_once_with(self.checkout.resolve())


class TestLimitsTest(unittest.TestCase):
    """PROMETHEUS_TEST_STALL / PROMETHEUS_TEST_TIMEOUT in p4m.env."""

    def test_default_when_unset(self):
        with mock.patch.object(p4m, "settings", return_value={}):
            self.assertEqual(p4m._test_seconds("PROMETHEUS_TEST_STALL", testenv.TEST_STALL), testenv.TEST_STALL)

    def test_value_from_settings(self):
        with mock.patch.object(p4m, "settings", return_value={"PROMETHEUS_TEST_TIMEOUT": " 5400 "}):
            self.assertEqual(p4m._test_seconds("PROMETHEUS_TEST_TIMEOUT", testenv.TEST_TIMEOUT), 5400)

    def test_bad_value_is_refused(self):
        for raw in ("", "0", "ten", "-5"):
            with mock.patch.object(p4m, "settings", return_value={"PROMETHEUS_TEST_STALL": raw}), \
                    self.assertRaises(ValueError):
                p4m._test_seconds("PROMETHEUS_TEST_STALL", testenv.TEST_STALL)


class SyncGaiaOrderTest(unittest.TestCase):
    """The runtime folders are made writable before the copy (a root-run step may have left them root-only) and after."""

    def test_writable_then_copy_then_writable(self):
        calls = []
        box = mock.Mock()
        box.name = "p4m-test-gaia-slot3"
        box.make_writable.side_effect = lambda: calls.append("writable")
        box.sync.side_effect = lambda: calls.append("sync") or ["a"]
        with contextlib.redirect_stdout(io.StringIO()):
            p4m._sync_gaia(box)
        self.assertEqual(calls, ["writable", "sync", "writable"])

    def test_failed_copy_names_folders_and_owners(self):
        box = mock.Mock()
        box.name = "p4m-test-gaia-slot3"
        box.sync.side_effect = testenv.TestEnvError("tar: output/coverage/mvc: Cannot mkdir")
        box.runtime_owners.return_value = "output root 755;"
        box.run_processes.return_value = []
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(p4m.P4MError) as ctx:
            p4m._sync_gaia(box)
        self.assertIn("Cannot mkdir", str(ctx.exception))
        self.assertIn("output root 755", str(ctx.exception))

    def test_failed_copy_is_retried_once_from_scratch(self):
        calls = []
        box = mock.Mock()
        box.name = "p4m-test-gaia-slot3"
        box.stop_run_processes.side_effect = lambda: calls.append("stop") or []
        box.empty.side_effect = lambda: calls.append("empty")
        box.run_processes.return_value = []
        results = [testenv.TestEnvError("tar: output/coverage/mvc: Cannot mkdir"), ["a"]]

        def sync():
            calls.append("sync")
            r = results.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        box.sync.side_effect = sync
        with contextlib.redirect_stdout(io.StringIO()):
            p4m._sync_gaia(box, locked=True)
        self.assertEqual(calls, ["sync", "stop", "empty", "sync"])

    def test_without_the_lock_the_retry_neither_restarts_nor_empties(self):
        box = mock.Mock()
        box.name = "p4m-test-gaia-1234"
        box.sync.side_effect = testenv.TestEnvError("tar: output/coverage/mvc: Cannot mkdir")
        box.runtime_owners.return_value = ""
        box.run_processes.return_value = ["4200 php vendor/bin/phpunit -c tests/phpunit.xml"]
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(p4m.P4MError) as ctx:
            p4m._sync_gaia(box)
        box.stop_run_processes.assert_not_called()
        box.empty.assert_not_called()
        self.assertEqual(box.sync.call_count, 2)
        self.assertIn("phpunit.xml (left running", str(ctx.exception))

    def test_a_failed_restart_still_names_the_processes_found(self):
        box = mock.Mock()
        box.name = "p4m-test-gaia-slot3"
        box.sync.side_effect = testenv.TestEnvError("tar: Cannot mkdir")
        box.runtime_owners.return_value = ""
        box.run_processes.return_value = ["4200 bash tools/api-tester/harness/run-api-tests.sh"]
        box.stop_run_processes.side_effect = testenv.TestEnvError("p4m-test-gaia-slot3 did not open port 80 within 30s")
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(p4m.P4MError) as ctx:
            p4m._sync_gaia(box, locked=True)
        message = str(ctx.exception)
        self.assertIn("did not open port 80", message)
        self.assertIn("run-api-tests.sh (restarted", message)

    def test_a_second_failure_is_setup_failed_with_the_processes_found(self):
        box = mock.Mock()
        box.name = "p4m-test-gaia-slot3"
        box.sync.side_effect = testenv.TestEnvError("tar: output/coverage/mvc: Cannot mkdir")
        box.runtime_owners.return_value = "output root 755"
        box.run_processes.return_value = ["4200 bash tools/api-tester/harness/run-api-tests.sh"]
        box.stop_run_processes.return_value = box.run_processes.return_value
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(p4m.P4MError) as ctx:
            p4m._sync_gaia(box, locked=True)
        message = str(ctx.exception)
        self.assertTrue(message.startswith("setup failed: "))
        self.assertIn("run-api-tests.sh (restarted to stop them)", message)
        self.assertEqual(box.sync.call_count, 2)


class OrphanTakeoverTest(unittest.TestCase):
    """A run holding the container's lock stops a killed run's test processes before the tree is touched."""

    def box(self, locked, calls):
        fake = mock.Mock()
        fake.stop_run_processes.side_effect = lambda: calls.append("stop") or ["4200 phpunit"]
        fake.ensure.side_effect = lambda: calls.append("ensure") or False
        fake.php_version.return_value = ""
        with mock.patch.object(testenv, "GaiaTestContainer", return_value=fake), \
                mock.patch.object(testenv, "dockerfile_php_version", return_value=""), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            p4m._gaia_test_box(Path("."), 2, locked=locked)
        return out.getvalue()

    def test_a_takeover_stops_a_live_orphan_first(self):
        calls = []
        said = self.box(True, calls)
        self.assertEqual(calls, ["stop", "ensure"])
        self.assertIn("4200 phpunit", said)

    def test_without_the_lock_nothing_is_stopped(self):
        calls = []
        self.box(False, calls)
        self.assertEqual(calls, ["ensure"])


if __name__ == "__main__":
    unittest.main()
