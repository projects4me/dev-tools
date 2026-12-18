"""The MCP side: newline-delimited JSON-RPC over stdio (initialize, ping, tools/list, tools/call), as gaia-mcp does it.
A tool's expected problem (a bad pattern, a refused path) is a tool result with isError, so the agent reads it."""

import json

from .ranges import MAX_FILES, read_ranges
from .search import MAX_CONTEXT, MAX_MATCHES, search

SERVER_NAME = "search"
SERVER_VERSION = "1.0.0"
SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
READ_ONLY = {"readOnlyHint": True}
INSTRUCTIONS = ("Code search for this run folder's git checkouts. Find code with `search` (not grep through the "
                "shell), then read just the lines you need with `read_ranges`, several files in one call, instead of "
                "reading whole files one by one.")

TOOLS = [
    {"name": "search", "annotations": READ_ONLY,
     "description": ("Search the code in the run folder's git checkouts (tracked and untracked files; git-ignored "
                     "and binary files are skipped) for a pattern. Returns each matching line as `<line>: <text>` "
                     f"under its file's path (relative to the run folder), at most {MAX_MATCHES} matching lines; the "
                     "reply says when there were more. Use it to find where something is defined or used, then "
                     "read_ranges to read around the hits."),
     "inputSchema": {"type": "object", "properties": {
         "pattern": {"type": "string", "description": "A Perl-style regular expression (e.g. `def \\w+_server\\(`), "
                                                      "or plain text with fixed_strings."},
         "fixed_strings": {"type": "boolean", "description": "Match the pattern as plain text (default false)."},
         "ignore_case": {"type": "boolean", "description": "Ignore case (default false)."},
         "paths": {"type": "array", "items": {"type": "string"},
                   "description": ("Globs that limit the files searched, relative to the run folder, e.g. "
                                   "`dev-tools/talos/**/*.py` (a first part that names a checkout searches only "
                                   "that one) or `*.py` (a glob without / matches file names in every folder).")},
         "context": {"type": "integer", "minimum": 0, "maximum": MAX_CONTEXT,
                     "description": "Lines to show before and after each match (default 0)."}},
         "required": ["pattern"]}},
    {"name": "read_ranges", "annotations": READ_ONLY,
     "description": ("Read line ranges of several files in one call, line-numbered. Each entry is a path (relative "
                     "to the run folder, or absolute inside it) with an optional start and end line (default: the "
                     "whole file). The reply is capped (about 2000 lines in all) and says where it was cut. A file "
                     "that can't be read gets an error line; the others are still read."),
     "inputSchema": {"type": "object", "properties": {
         "files": {"type": "array", "minItems": 1, "maxItems": MAX_FILES, "items": {
             "type": "object", "properties": {
                 "path": {"type": "string"},
                 "start": {"type": "integer", "minimum": 1, "description": "First line (default 1)."},
                 "end": {"type": "integer", "minimum": 1, "description": "Last line (default: the end)."}},
             "required": ["path"]}}},
         "required": ["files"]}},
]


class Server:
    def __init__(self, root, send, log=lambda msg: None):
        self.root = root
        self.send = send
        self.log = log

    def call(self, name, args):
        if name == "search":
            return search(self.root, args.get("pattern"), fixed_strings=_flag(args, "fixed_strings"),
                          ignore_case=_flag(args, "ignore_case"), paths=args.get("paths"),
                          context=args.get("context", 0))
        if name == "read_ranges":
            return read_ranges(self.root, args.get("files"))
        raise LookupError(f"Unknown tool: {name}")

    def handle(self, msg):
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "initialize":
            requested = params.get("protocolVersion")
            return {"protocolVersion": requested if requested in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0],
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                    "instructions": INSTRUCTIONS}
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": TOOLS}
        if method == "tools/call":
            args = params.get("arguments") or {}
            if not isinstance(args, dict):
                return _text("arguments must be an object", error=True)
            try:
                return _text(self.call(params.get("name"), args))
            except ValueError as e:
                return _text(str(e), error=True)
        raise LookupError(f"Method not found: {method}")

    def run(self, lines):
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                msg = None
            if not isinstance(msg, dict):
                self.send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
                continue
            if "id" not in msg:
                continue  # notification (e.g. notifications/initialized)
            try:
                self.send({"jsonrpc": "2.0", "id": msg["id"], "result": self.handle(msg)})
            except LookupError as e:
                self.send({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": str(e)}})
            except Exception as e:  # keep the server alive on unexpected errors
                self.log(f"error handling {msg.get('method')}: {e!r}")
                self.send({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32603, "message": str(e)}})


def _flag(args, name):
    value = args.get(name, False)
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be true or false, not {value!r}")
    return value


def _text(text, error=False):
    result = {"content": [{"type": "text", "text": text}]}
    if error:
        result["isError"] = True
    return result
