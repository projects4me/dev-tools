"""adt-5848: agy runs get the read-only code search server (search-mcp), allowed by their permission rules, unless
the agent has Read(<glob>) denials the server wouldn't keep; Claude runs don't get it (they have Grep and Read)."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import engines, mcp  # noqa: E402
from lib.engines import agy  # noqa: E402
from test_policy import make_agent  # noqa: E402


class AgySearchServerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / "run"
        self.folder.mkdir()
        self.mcp = mcp.mcp_config(Path(tmp.name) / "mcp.json")
        self.runtime = Path(tmp.name) / "runtime"

    def prepare(self, agent):
        with mock.patch.object(agy.memory, "folder", lambda root: None):
            engines.get("agy").prepare(self.folder, agent, self.mcp, self.runtime)
        return json.loads((self.folder / ".agents" / "mcp_config.json").read_text(encoding="utf-8"))["mcpServers"]

    def test_an_agy_run_gets_the_server_for_its_folder_from_this_copy(self):
        servers = self.prepare(make_agent(allowed_tools=["Read", "Edit"], denied_tools=["Bash(git push:*)"]))
        self.assertEqual(list(servers), ["gaia", "search"])
        self.assertEqual(servers["search"], {"type": "stdio", "command": sys.executable,
                                             "args": [str(mcp.SEARCH_MCP / "server.py"), str(self.folder)]})
        self.assertTrue((mcp.SEARCH_MCP / "server.py").is_file())

    def test_the_started_server_answers_from_the_run_folder(self):
        servers = self.prepare(make_agent(allowed_tools=["Read"], denied_tools=[]))
        (self.folder / "notes.md").write_text("hello\n", encoding="utf-8")
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "read_ranges", "arguments": {
            "files": [{"path": "notes.md"}]}}}
        done = subprocess.run([servers["search"]["command"], *servers["search"]["args"]], input=json.dumps(call) + "\n",
                              capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertIn("1\thello", json.loads(done.stdout)["result"]["content"][0]["text"])

    def test_agys_rules_allow_the_servers_tools_without_the_agent_naming_them(self):
        for agent in (make_agent(allowed_tools=["Read", "Edit"]), make_agent(kind="ideas", allowed_tools=["Read"]),
                      make_agent(allowed_tools=["mcp__search"])):
            settings = json.loads(agy.permission_args(agent)[-1])["permissions"]
            self.assertEqual(settings["allow"].count("mcp(search/*)"), 1)

    def test_an_agent_with_read_denials_gets_neither_the_server_nor_its_rule(self):
        agent = make_agent(allowed_tools=["Read"], denied_tools=["Read(**/*.env)"])
        self.assertNotIn("search", self.prepare(agent))
        self.assertNotIn("mcp(search/*)", json.loads(agy.permission_args(agent)[-1])["permissions"]["allow"])
        self.assertFalse(agy.may_search(agent))
        self.assertTrue(agy.may_search(make_agent(denied_tools=["Bash(git push:*)", "Edit"])))

    def test_a_claude_run_does_not_get_it(self):
        self.assertNotIn("search", json.loads(self.mcp.read_text(encoding="utf-8"))["mcpServers"])
        self.assertNotIn("search", mcp.mcp_servers(None, {"MNEMOSYNE_URL": "https://m"}))


if __name__ == "__main__":
    unittest.main()
