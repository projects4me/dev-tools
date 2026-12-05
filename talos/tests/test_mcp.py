"""The MCP config Talos writes: gaia always, the mnemosyne bridge only when MNEMOSYNE_URL is set for the agent."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import mcp  # noqa: E402


class McpConfigTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def servers(self, *args):
        path = mcp.mcp_config(self.tmp / "state" / "mcp.json", *args)
        return json.loads(path.read_text(encoding="utf-8"))["mcpServers"]

    def env_file(self, text):
        path = self.tmp / "gaia-mcp.env"
        path.write_text(text, encoding="utf-8")
        return str(path)

    def test_without_the_url_only_gaia_is_registered(self):
        self.assertEqual(list(self.servers()), ["gaia"])
        self.assertEqual(list(self.servers(self.env_file("GAIA_URL=https://g\n"), {"EXTRA": "1"})), ["gaia"])

    def test_the_url_in_the_gaia_env_registers_the_bridge(self):
        servers = self.servers(self.env_file("GAIA_URL=https://g\nMNEMOSYNE_URL=https://m\n"), {})
        self.assertEqual(list(servers), ["gaia", "mnemosyne"])
        self.assertEqual(servers["mnemosyne"]["command"], sys.executable)
        self.assertEqual(servers["mnemosyne"]["args"], [str(mcp.MNEMOSYNE_MCP / "server.py")])
        self.assertEqual(servers["mnemosyne"]["env"], {"MNEMOSYNE_URL": "https://m"})

    def test_the_agents_own_env_overrides_the_gaia_env(self):
        servers = self.servers(self.env_file("MNEMOSYNE_URL=https://m\n"),
                               {"MNEMOSYNE_URL": "https://other", "MNEMOSYNE_CA_FILE": "/ca.pem"})
        self.assertEqual(servers["mnemosyne"]["env"], {"MNEMOSYNE_URL": "https://other",
                                                       "MNEMOSYNE_CA_FILE": "/ca.pem"})

    def test_the_bridge_carries_no_gaia_settings_so_it_inherits_the_agents(self):
        servers = self.servers(self.env_file("GAIA_TOKEN_FILE=/t\nMNEMOSYNE_URL=https://m\n"), {})
        self.assertNotIn("GAIA_TOKEN_FILE", servers["mnemosyne"]["env"])


if __name__ == "__main__":
    unittest.main()
