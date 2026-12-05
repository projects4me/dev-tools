"""server.py end to end over stdio, as Claude Code starts it, against a fake Mnemosyne.
Run: python -m unittest discover -s tests (from dev-tools/mnemosyne-mcp)"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_mnemosyne import FakeMnemosyne  # noqa: E402

SERVER = Path(__file__).resolve().parent.parent / "server.py"


class StdioTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        token_file = Path(tmp.name) / "token"
        token_file.write_text("good", encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GAIA_", "MNEMOSYNE_"))}
        self.env = dict(env, GAIA_TOKEN_FILE=str(token_file), GAIA_MCP_ENV=str(Path(tmp.name) / "none.env"))

    def run_server(self, stdin, **env):
        return subprocess.run([sys.executable, str(SERVER)], input=stdin, capture_output=True, text=True,
                              encoding="utf-8", env=dict(self.env, **env), timeout=30)

    def test_requests_get_replies_notifications_none_and_bad_lines_a_parse_error(self):
        stdin = "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            "",
            "not json",
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
        ]) + "\n"
        with FakeMnemosyne() as fake:
            done = self.run_server(stdin, MNEMOSYNE_URL=fake.url + "/")
        self.assertEqual(done.returncode, 0, done.stderr)
        replies = [json.loads(line) for line in done.stdout.splitlines()]
        self.assertEqual([r["id"] for r in replies], [1, None, 2])
        self.assertEqual(replies[1]["error"]["code"], -32700)
        self.assertEqual(replies[2]["result"]["tools"][0]["name"], "list_facts")
        self.assertEqual(len(fake.seen), 3)

    def test_no_mnemosyne_url_stops_with_a_clear_message(self):
        done = self.run_server("")
        self.assertEqual(done.returncode, 2)
        self.assertIn("MNEMOSYNE_URL is not set", done.stderr)
        self.assertNotIn("Traceback", done.stderr)

    def test_a_missing_ca_file_stops_with_a_clear_message(self):
        done = self.run_server("", MNEMOSYNE_URL="https://mnemosyne.invalid", MNEMOSYNE_CA_FILE="no-such-ca.pem")
        self.assertEqual(done.returncode, 2)
        self.assertIn("Cannot load the CA file", done.stderr)
        self.assertNotIn("Traceback", done.stderr)


if __name__ == "__main__":
    unittest.main()
