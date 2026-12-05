"""The bridge against a fake Mnemosyne over real HTTP: pass-through, token per request, 401 retry, errors.
Run: python -m unittest discover -s tests (from dev-tools/mnemosyne-mcp)"""

import os
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_mnemosyne import FakeMnemosyne  # noqa: E402
from lib.bridge import SERVER_ERROR, Bridge  # noqa: E402
from lib.token_source import TokenSource  # noqa: E402
from lib.transport import McpHttp  # noqa: E402

INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test"}}}
LIST = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
CALL = {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "list_facts", "arguments": {}}}
INITIALIZED = {"jsonrpc": "2.0", "method": "notifications/initialized"}


class SignedInGaia:
    """Stands in for gaia-mcp's Gaia when it signs in itself: caches its token until it is told to forget it."""

    def __init__(self, tokens):
        self.tokens = list(tokens)
        self.access_token = None
        self.sign_ins = 0

    def token(self):
        if not self.access_token:
            self.sign_ins += 1
            self.access_token = self.tokens.pop(0)
        return self.access_token

    def forget_token(self):
        self.access_token = None


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class TokenFileCase(unittest.TestCase):
    """A real gaia-mcp client reading GAIA_TOKEN_FILE, as in a Talos run."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.token_file = Path(tmp.name) / "token"
        self.token_file.write_text("good", encoding="utf-8")
        env = mock.patch.dict(os.environ, {"GAIA_TOKEN_FILE": str(self.token_file)})
        env.start()
        self.addCleanup(env.stop)
        self.logged = []

    def bridge(self, url):
        return Bridge(McpHttp(url, timeout=5), TokenSource(), log=self.logged.append)


class PassThroughTest(TokenFileCase):
    def test_initialize_list_and_call_come_back_as_mnemosyne_sent_them(self):
        with FakeMnemosyne() as fake:
            bridge = self.bridge(fake.url)
            init = bridge.forward(INIT)
            self.assertIsNone(bridge.forward(INITIALIZED))
            tools = bridge.forward(LIST)
            call = bridge.forward(CALL)
        self.assertEqual(init["id"], 1)
        self.assertEqual(init["result"]["serverInfo"]["name"], "mnemosyne")
        self.assertEqual(tools, {"jsonrpc": "2.0", "id": 2, "result": {"tools": fake.answer(LIST)["result"]["tools"]}})
        self.assertEqual(call["result"]["content"][0]["text"], "called list_facts")
        self.assertEqual([m for m, _, _ in fake.seen], ["initialize", "notifications/initialized", "tools/list",
                                                        "tools/call"])

    def test_requests_after_initialize_carry_the_agreed_protocol_version(self):
        with FakeMnemosyne() as fake:
            bridge = self.bridge(fake.url)
            bridge.forward(INIT)
            bridge.forward(LIST)
        self.assertEqual([v for _, _, v in fake.seen], [None, "2025-06-18"])

    def test_an_sse_reply_is_read_to_its_response(self):
        with FakeMnemosyne(sse=True) as fake:
            reply = self.bridge(fake.url).forward(LIST)
        self.assertEqual(reply["id"], 2)
        self.assertEqual(reply["result"]["tools"][0]["name"], "list_facts")

    def test_a_notification_is_forwarded_and_gets_no_reply(self):
        with FakeMnemosyne() as fake:
            self.assertIsNone(self.bridge(fake.url).forward(INITIALIZED))
        self.assertEqual(fake.seen, [("notifications/initialized", "good", None)])
        self.assertEqual(self.logged, [])

    def test_mnemosynes_own_json_rpc_error_is_passed_through(self):
        with FakeMnemosyne() as fake:
            reply = self.bridge(fake.url).forward({"jsonrpc": "2.0", "id": 9, "method": "nope"})
        self.assertEqual(reply["error"], {"code": -32601, "message": "Method not found: nope"})


class TokenTest(TokenFileCase):
    def test_a_changed_token_file_is_used_on_the_next_call(self):
        with FakeMnemosyne(valid_tokens=("good", "renewed")) as fake:
            bridge = self.bridge(fake.url)
            bridge.forward(LIST)
            self.token_file.write_text("renewed\n", encoding="utf-8")
            reply = bridge.forward(CALL)
        self.assertIn("result", reply)
        self.assertEqual([t for _, t, _ in fake.seen], ["good", "renewed"])

    def test_a_401_retries_once_with_a_new_signed_in_token(self):
        gaia = SignedInGaia(["expired", "fresh"])
        with FakeMnemosyne(valid_tokens=("fresh",)) as fake:
            bridge = Bridge(McpHttp(fake.url, timeout=5), TokenSource(gaia=gaia))
            reply = bridge.forward(LIST)
            bridge.forward(CALL)
        self.assertIn("result", reply)
        self.assertEqual([t for _, t, _ in fake.seen], ["expired", "fresh", "fresh"])
        self.assertEqual(gaia.sign_ins, 2)

    def test_a_second_401_is_an_error_that_does_not_show_the_token(self):
        with FakeMnemosyne(valid_tokens=("other",)) as fake:
            reply = self.bridge(fake.url).forward(LIST)
        self.assertEqual(len(fake.seen), 2)
        self.assertEqual(reply["id"], 2)
        self.assertEqual(reply["error"]["code"], SERVER_ERROR)
        self.assertIn("refused the Gaia token (401)", reply["error"]["message"])
        self.assertIn("Invalid or expired token", reply["error"]["message"])
        self.assertNotIn("good", reply["error"]["message"])

    def test_an_unreadable_token_file_is_an_error_not_a_crash(self):
        self.token_file.unlink()
        with FakeMnemosyne() as fake:
            reply = self.bridge(fake.url).forward(LIST)
        self.assertEqual(fake.seen, [])
        self.assertIn("No Gaia token for Mnemosyne", reply["error"]["message"])
        self.assertIn("GAIA_TOKEN_FILE", reply["error"]["message"])


class FailureTest(TokenFileCase):
    def test_mnemosyne_down_is_a_json_rpc_error(self):
        reply = self.bridge(f"http://127.0.0.1:{free_port()}").forward(LIST)
        self.assertEqual(reply["id"], 2)
        self.assertEqual(reply["error"]["code"], SERVER_ERROR)
        self.assertIn("Cannot reach Mnemosyne", reply["error"]["message"])

    def test_mnemosyne_down_for_a_notification_is_logged_only(self):
        self.assertIsNone(self.bridge(f"http://127.0.0.1:{free_port()}").forward(INITIALIZED))
        self.assertEqual(len(self.logged), 1)
        self.assertIn("notifications/initialized not delivered: Cannot reach Mnemosyne", self.logged[0])

    def test_403_and_5xx_are_errors_with_the_status_and_detail(self):
        for status, words in ((403, "denied access (403): forced 403"), (500, "failed (500): forced 500"),
                              (503, "failed (503): forced 503")):
            with self.subTest(status=status), FakeMnemosyne(statuses=[status]) as fake:
                reply = self.bridge(fake.url).forward(LIST)
                self.assertEqual(len(fake.seen), 1)
                self.assertIn(words, reply["error"]["message"])

    def test_an_empty_reply_to_a_request_is_an_error(self):
        with FakeMnemosyne(statuses=[202]) as fake:
            reply = self.bridge(fake.url).forward(LIST)
        self.assertIn("no JSON-RPC response (202)", reply["error"]["message"])


if __name__ == "__main__":
    unittest.main()
