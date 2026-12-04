import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ai"))

from lib import common, ship, tests  # noqa: E402

PYTEST_OUT = ("=== short test summary info ===\nFAILED tests/test_a.py::test_x - boom\n"
              "=== 1 failed, 4 passed in 0.50s ===\n")


class MnemosyneRegistrationTest(unittest.TestCase):
    def test_repo_project_and_base_branch(self):
        self.assertEqual(common.REPOS["mnemosyne"], "Projects4Me/mnemosyne")
        self.assertEqual(common.PROJECT_FOR_REPO["mnemosyne"], "A Mnemosyne")
        self.assertEqual(common.base_branch("mnemosyne"), "main")
        self.assertEqual(ship.SHORTCODE["A Mnemosyne"], "am")

    def test_suite_is_registered(self):
        self.assertEqual(tests.SUITES["mnemosyne"], ["mnemosyne"])

    def test_agent_configs_map_the_project_to_the_repo(self):
        for rel in ("talos/agents/odysseus/agent.json", "talos/agents/nestor/agent.json",
                    "talos/agents/gaia-runtime/template.json"):
            cfg = json.loads((ROOT / rel).read_text(encoding="utf-8"))
            self.assertEqual(cfg["projects"].get("A Mnemosyne"), "mnemosyne", rel)

    def test_missing_compose_file_fails_with_a_message(self):
        with tempfile.TemporaryDirectory() as d:
            r = tests.mnemosyne(d)
        self.assertNotEqual(r.rc, 0)
        self.assertIn("docker-compose.test.yml", r.summary)

    def test_runs_compose_with_a_unique_project_and_always_tears_down(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "docker-compose.test.yml").write_text("services: {}", encoding="utf-8")
            with mock.patch.object(tests, "_run_logged", return_value=(1, PYTEST_OUT, "log")) as run, \
                    mock.patch.object(tests.subprocess, "run") as down:
                r = tests.mnemosyne(d)
                tests.mnemosyne(d)
            up = run.call_args_list[0].args[1]
            self.assertIn("--exit-code-from", up)
            self.assertEqual(up[up.index("--exit-code-from") + 1], "tests")
            self.assertEqual(down.call_args_list[0].args[0][-2:], ["down", "-v"])
            projects = {c.args[1][c.args[1].index("-p") + 1] for c in run.call_args_list}
            self.assertEqual(len(projects), 2)
        self.assertEqual(r.rc, 1)
        self.assertEqual(r.failures, ["tests/test_a.py::test_x"])
        self.assertIn("1 failed, 4 passed", r.summary)

    def test_teardown_runs_when_the_run_is_interrupted(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "docker-compose.test.yml").write_text("services: {}", encoding="utf-8")
            with mock.patch.object(tests, "_run_logged", side_effect=KeyboardInterrupt), \
                    mock.patch.object(tests.subprocess, "run") as down:
                with self.assertRaises(KeyboardInterrupt):
                    tests.mnemosyne(d)
            down.assert_called_once()


if __name__ == "__main__":
    unittest.main()
