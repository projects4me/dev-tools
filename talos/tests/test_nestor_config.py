"""Nestor's shipped agent.json: Docs and idea access is read-only."""

import json
import unittest
from pathlib import Path

NESTOR = Path(__file__).resolve().parent.parent / "agents" / "nestor"


class NestorDocsToolsTest(unittest.TestCase):
    def setUp(self):
        self.config = json.loads((NESTOR / "agent.json").read_text(encoding="utf-8"))

    def test_docs_can_be_read(self):
        for tool in ("mcp__gaia__gaia_get_doc", "mcp__gaia__gaia_list_docs"):
            self.assertIn(tool, self.config["allowedTools"])
            self.assertNotIn(tool, self.config["deniedTools"])

    def test_docs_cannot_be_written(self):
        for tool in ("mcp__gaia__gaia_create_doc", "mcp__gaia__gaia_update_doc_content",
                     "mcp__gaia__gaia_link_docs", "mcp__gaia__gaia_unlink_docs"):
            self.assertIn(tool, self.config["deniedTools"])
            self.assertNotIn(tool, self.config["allowedTools"])

    def test_its_idea_can_be_read_but_not_written(self):
        # a fresh session is pointed to gaia_get_idea for older history; replies and plans are posted by Talos
        self.assertIn("mcp__gaia__gaia_get_idea", self.config["allowedTools"])
        for tool in ("mcp__gaia__gaia_add_idea_message", "mcp__gaia__gaia_add_idea_plan",
                     "mcp__gaia__gaia_update_idea_plan", "mcp__gaia__gaia_add_idea_plan_issue"):
            self.assertNotIn(tool, self.config["allowedTools"])


if __name__ == "__main__":
    unittest.main()
