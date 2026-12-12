"""Nestor's shipped agent.json: Docs access is read-only."""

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


if __name__ == "__main__":
    unittest.main()
