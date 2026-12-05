"""A fake Mnemosyne MCP endpoint on 127.0.0.1, port 0: answers initialize, tools/list and tools/call as JSON or SSE,
accepts notifications with 202, and records each request's bearer token and protocol-version header."""

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOOLS = [{"name": "list_facts", "description": "Workspace facts", "inputSchema": {"type": "object"}}]


class FakeMnemosyne:
    def __init__(self, sse=False, valid_tokens=("good",), statuses=()):
        self.sse = sse
        self.valid_tokens = set(valid_tokens)
        self.statuses = list(statuses)     # forced HTTP statuses for the next requests, then normal answers
        self.seen = []                     # (method, bearer token, MCP-Protocol-Version header)
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                fake.handle(self)

            def log_message(self, *args):
                pass

        class Server(ThreadingHTTPServer):
            allow_reuse_address = os.name != "nt"
            daemon_threads = True

        self.httpd = Server(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()

    def handle(self, h):
        message = json.loads(h.rfile.read(int(h.headers["Content-Length"])))
        token = h.headers.get("Authorization", "").removeprefix("Bearer ")
        self.seen.append((message.get("method"), token, h.headers.get("MCP-Protocol-Version")))
        if h.path != "/mcp":
            return self.send(h, 404, {"detail": "Not Found"})
        if self.statuses:
            status = self.statuses.pop(0)
            return self.send(h, status, {"detail": f"forced {status}"})
        if token not in self.valid_tokens:
            return self.send(h, 401, {"detail": "Invalid or expired token"})
        if "id" not in message:
            return self.send(h, 202, None)
        self.send(h, 200, {"jsonrpc": "2.0", "id": message["id"], **self.answer(message)})

    @staticmethod
    def answer(message):
        method, params = message["method"], message.get("params") or {}
        if method == "initialize":
            return {"result": {"protocolVersion": params.get("protocolVersion"), "capabilities": {"tools": {}},
                               "serverInfo": {"name": "mnemosyne", "version": "test"}}}
        if method == "tools/list":
            return {"result": {"tools": TOOLS}}
        if method == "tools/call":
            return {"result": {"content": [{"type": "text", "text": f"called {params['name']}"}]}}
        return {"error": {"code": -32601, "message": f"Method not found: {method}"}}

    def send(self, h, status, body):
        if body is None:
            h.send_response(status)
            h.send_header("Content-Length", "0")
            h.end_headers()
            return
        if self.sse and status == 200:
            # A comment line, then the response as an event named "message"
            data = (": keep-alive\n\nevent: message\ndata: " + json.dumps(body) + "\n\n").encode()
            h.send_response(200)
            h.send_header("Content-Type", "text/event-stream")
            h.send_header("Content-Length", str(len(data)))
            h.end_headers()
            h.wfile.write(data)
            return
        data = json.dumps(body).encode()
        h.send_response(status)
        h.send_header("Content-Type", "application/json")
        h.send_header("Content-Length", str(len(data)))
        h.end_headers()
        h.wfile.write(data)
