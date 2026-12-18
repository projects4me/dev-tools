#!/usr/bin/env python3
"""
search-mcp — a read-only stdio MCP server for code search in a Talos run folder: `search` (git grep over the
folder's git checkouts) and `read_ranges` (line ranges of several files in one call). Talos gives it to agy runs,
which have no search tool of their own (see README.md).

Usage: server.py <run folder>
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lib.protocol import Server  # noqa: E402
from lib.root import Root  # noqa: E402


def log(msg):
    """stdout carries the protocol, so diagnostics go to stderr."""
    print(f"[search-mcp] {msg}", file=sys.stderr, flush=True)


def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main(argv=None):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(prog="search-mcp", description="Read-only code search MCP server (stdio).")
    parser.add_argument("root", help="the run folder: its git checkouts are searched, nothing outside it is read")
    args = parser.parse_args(argv)
    folder = Path(args.root)
    if not folder.is_dir():
        log(f"the run folder {folder} does not exist")
        return 2
    Server(Root(folder), send, log).run(sys.stdin)
    return 0


if __name__ == "__main__":
    sys.exit(main())
