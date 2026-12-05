"""Reading the single JSON-RPC response out of an SSE stream.
Run: python -m unittest discover -s tests (from dev-tools/mnemosyne-mcp)"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib.transport import first_sse_message  # noqa: E402


def lines(text):
    return iter(line.encode() for line in text.splitlines(keepends=True))


class FirstSseMessageTest(unittest.TestCase):
    def test_skips_comments_and_non_response_events(self):
        stream = lines(': ping\n\n'
                       'event: message\ndata: {"jsonrpc": "2.0", "method": "notifications/progress"}\n\n'
                       'id: 7\r\nevent: message\r\ndata: {"jsonrpc": "2.0", "id": 1, "result": {}}\r\n\r\n')
        self.assertEqual(first_sse_message(stream), {"jsonrpc": "2.0", "id": 1, "result": {}})

    def test_joins_multi_line_data(self):
        stream = lines('data: {"jsonrpc": "2.0",\ndata: "id": 2, "error": {"code": 1, "message": "x"}}\n\n')
        self.assertEqual(first_sse_message(stream)["error"]["message"], "x")

    def test_stops_at_the_response_without_reading_the_rest(self):
        def stream():
            yield b'data: {"jsonrpc": "2.0", "id": 3, "result": {}}\n'
            yield b'\n'
            raise AssertionError("read past the response")
        self.assertEqual(first_sse_message(stream())["id"], 3)

    def test_a_last_event_without_a_blank_line_counts(self):
        self.assertEqual(first_sse_message(lines('data: {"jsonrpc": "2.0", "id": 4, "result": {}}'))["id"], 4)

    def test_no_response_is_none(self):
        self.assertIsNone(first_sse_message(lines(': ping\n\ndata: not json\n\n')))


if __name__ == "__main__":
    unittest.main()
