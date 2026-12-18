"""server.py end to end over stdio, as agy starts it. Run: python -m unittest discover -s tests (from
dev-tools/search-mcp)"""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fixture import RunFolder  # noqa: E402

SERVER = Path(__file__).resolve().parent.parent / "server.py"


def request(id_, method, params=None):
    return json.dumps({"jsonrpc": "2.0", "id": id_, "method": method, **({"params": params} if params else {})})


class StdioTest(unittest.TestCase):
    def run_server(self, args, lines):
        return subprocess.run([sys.executable, str(SERVER), *args], input="\n".join(lines) + "\n",
                              capture_output=True, text=True, encoding="utf-8", timeout=60)

    def test_a_session_lists_and_calls_both_read_only_tools(self):
        run = RunFolder(self)
        done = self.run_server([str(run.folder)], [
            request(1, "initialize", {"protocolVersion": "2025-06-18"}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            "not json",
            request(2, "tools/list"),
            request(3, "tools/call", {"name": "search", "arguments": {"pattern": "def make_server"}}),
            request(4, "tools/call", {"name": "read_ranges",
                                      "arguments": {"files": [{"path": "app/main.py", "start": 4, "end": 4}]}}),
            request(5, "tools/call", {"name": "search", "arguments": {"pattern": "("}}),
            request(6, "tools/call", {"name": "nope", "arguments": {}}),
            request(7, "nope/method"),
            request(8, "tools/call", {"name": "search", "arguments": {"pattern": "x", "fixed_strings": "yes"}}),
        ])
        self.assertEqual(done.returncode, 0, done.stderr)
        replies = [json.loads(line) for line in done.stdout.splitlines()]
        self.assertEqual([r["id"] for r in replies], [1, None, 2, 3, 4, 5, 6, 7, 8])
        self.assertEqual(replies[0]["result"]["serverInfo"]["name"], "search")
        self.assertEqual(replies[0]["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(replies[1]["error"]["code"], -32700)
        tools = replies[2]["result"]["tools"]
        self.assertEqual([t["name"] for t in tools], ["search", "read_ranges"])
        self.assertTrue(all(t["annotations"]["readOnlyHint"] for t in tools))
        self.assertIn("app/main.py\n     4: def make_server(root):", replies[3]["result"]["content"][0]["text"])
        self.assertEqual(replies[4]["result"]["content"][0]["text"],
                         "==> app/main.py, lines 4-4 of 5 <==\n     4\tdef make_server(root):")
        self.assertTrue(replies[5]["result"]["isError"])
        self.assertEqual(replies[6]["error"]["code"], -32601)
        self.assertEqual(replies[7]["error"]["code"], -32601)
        self.assertTrue(replies[8]["result"]["isError"])
        self.assertIn("fixed_strings must be true or false", replies[8]["result"]["content"][0]["text"])

    def test_a_missing_run_folder_stops_with_a_clear_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            done = self.run_server([str(Path(tmp) / "gone")], [])
        self.assertEqual(done.returncode, 2)
        self.assertIn("does not exist", done.stderr)
        self.assertNotIn("Traceback", done.stderr)


if __name__ == "__main__":
    unittest.main()
