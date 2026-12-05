#!/usr/bin/env python3
"""
mnemosyne-mcp — stdio MCP server that forwards every message to Mnemosyne's streamable-HTTP MCP endpoint.

Claude Code fixes an HTTP server's headers when it connects, so a long run would keep an expired Gaia token. This
bridge reads the token on every request instead (GAIA_TOKEN_FILE, or gaia-mcp's sign-in) and POSTs each
newline-delimited JSON-RPC message from stdin to $MNEMOSYNE_URL/mcp, writing the reply to stdout.

Settings come from the environment, falling back to gaia-mcp's env file like the gaia server (see README.md).
"""

import json
import os
import ssl
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lib import gaia_client  # noqa: E402
from lib.bridge import Bridge  # noqa: E402
from lib.token_source import TokenSource  # noqa: E402
from lib.transport import McpHttp  # noqa: E402


def log(msg):
    """stdout carries the protocol, so diagnostics go to stderr."""
    print(f"[mnemosyne-mcp] {msg}", file=sys.stderr, flush=True)


def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def run(bridge, lines):
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            message = None
        if not isinstance(message, dict):
            send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            continue
        reply = bridge.forward(message)
        if reply is not None:
            send(reply)


def main():
    gaia_mcp = gaia_client.load()
    gaia_mcp.load_env_file(os.environ.get("GAIA_MCP_ENV", os.path.join(gaia_mcp.LOCAL_DIR, "gaia-mcp.env")))
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stdin.reconfigure(encoding="utf-8")
    url = os.environ.get("MNEMOSYNE_URL", "").strip()
    if not url:
        log("MNEMOSYNE_URL is not set: give the Mnemosyne base URL (e.g. https://mnemosyne.local-projects4.me).")
        return 2
    try:
        timeout = float(os.environ.get("MNEMOSYNE_TIMEOUT") or 60)
    except ValueError:
        log(f"MNEMOSYNE_TIMEOUT is not a number of seconds: {os.environ['MNEMOSYNE_TIMEOUT']}")
        return 2
    ca_file = os.environ.get("MNEMOSYNE_CA_FILE") or os.environ.get("GAIA_CA_FILE")
    try:
        bridge = Bridge(McpHttp(url, ca_file=ca_file, timeout=timeout), TokenSource(), log=log)
    except (OSError, ssl.SSLError) as e:
        log(f"Cannot load the CA file (MNEMOSYNE_CA_FILE / GAIA_CA_FILE): {e}")
        return 2
    run(bridge, sys.stdin)
    return 0


if __name__ == "__main__":
    sys.exit(main())
