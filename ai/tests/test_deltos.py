import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ai"))

from lib import common, ship, tests  # noqa: E402


class DeltosRegistrationTest(unittest.TestCase):
    def test_repo_project_and_base_branch(self):
        self.assertEqual(common.REPOS["deltos"], "Projects4Me/deltos")
        self.assertEqual(common.PROJECT_FOR_REPO["deltos"], "A Deltos")
        self.assertEqual(common.base_branch("deltos"), "main")
        self.assertEqual(ship.SHORTCODE["A Deltos"], "ad")

    def test_deltos_suite_is_registered(self):
        self.assertEqual(tests.SUITES["deltos"], ["deltos"])

    def test_node_test_output_is_parsed(self):
        out = "ok 1 - a\nnot ok 2 - b broke\n# tests 2\n# pass 1\n# fail 1\n"
        r = tests._node_test_result("deltos", out, "log", 1)
        self.assertEqual(r.failures, ["b broke"])
        self.assertEqual(r.failed_count, 1)
        self.assertIn("# tests 2", r.summary)

    def test_node_test_output_without_summary(self):
        r = tests._node_test_result("deltos", "boom", "log", 1)
        self.assertIn("no summary", r.summary)

    def test_agent_configs_map_the_project_to_the_repo(self):
        for rel in ("talos/agents/odysseus/agent.json", "talos/agents/nestor/agent.json",
                    "talos/agents/gaia-runtime/template.json"):
            cfg = json.loads((ROOT / rel).read_text(encoding="utf-8"))
            self.assertEqual(cfg["projects"].get("A Deltos"), "deltos", rel)


if __name__ == "__main__":
    unittest.main()
