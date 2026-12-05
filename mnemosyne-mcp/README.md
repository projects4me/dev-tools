# mnemosyne-mcp — Mnemosyne for Claude Code, with a fresh token per request

A stdio MCP server that forwards every message to Mnemosyne's MCP endpoint (`$MNEMOSYNE_URL/mcp`, streamable HTTP,
stateless). Mnemosyne checks a Gaia token on every call, and Claude Code fixes an HTTP server's headers when it
connects, so a long run would keep an expired token. This bridge reads the token on each request instead.
Pure Python standard library: nothing to install.

## How it works

- Reads newline-delimited JSON-RPC from stdin and POSTs each message to `$MNEMOSYNE_URL/mcp` with
  `Accept: application/json, text/event-stream` and `Authorization: Bearer <token>`. After `initialize` it also sends
  the agreed `MCP-Protocol-Version`.
- A request's reply (JSON, or an SSE stream read up to its single response) goes to stdout as Mnemosyne sent it,
  including Mnemosyne's own JSON-RPC errors. A notification is forwarded and gets no reply.
- **Token** = the caller's own Gaia identity, with the same settings as the `gaia` MCP server, through gaia-mcp's
  client (loaded in-process):
  - `GAIA_TOKEN_FILE` set (a Talos run's delegated token): the file is read on every request, so a renewed token is
    used from the next call on;
  - otherwise it signs in with `GAIA_*` (client credentials, or `GAIA_EMAIL` + `GAIA_PASSWORD`) and caches the token
    until shortly before it expires.
- **401**: retried once with a new token (the file read again, or a new sign-in).
- **Errors** become a JSON-RPC error on the request (code `-32000`) with a plain message, and the bridge keeps
  running: Mnemosyne unreachable, 401 after the retry, 403, 4xx/5xx without a JSON-RPC body, no token. For a
  notification the problem goes to stderr. Tokens are never logged.

## Settings

From the environment. Keys missing there are read from gaia-mcp's env file (`GAIA_MCP_ENV`, default
`dev-tools/gaia-mcp/gaia-mcp.env`), like the `gaia` server; that holds for every key below, `MNEMOSYNE_*` too.

| Variable | Meaning |
|---|---|
| `MNEMOSYNE_URL` | Mnemosyne's base URL (required), e.g. `https://mnemosyne.local-projects4.me` |
| `MNEMOSYNE_CA_FILE` | CA bundle for Mnemosyne's TLS (the local Caddy CA); defaults to `GAIA_CA_FILE` |
| `MNEMOSYNE_TIMEOUT` | Seconds per request (default 60) |
| `GAIA_TOKEN_FILE`, `GAIA_URL`, `GAIA_CLIENT_ID`, `GAIA_CLIENT_SECRET`, `GAIA_EMAIL`, `GAIA_PASSWORD`, `GAIA_CA_FILE` | The Gaia identity, as for gaia-mcp (see its README) |

Without `MNEMOSYNE_URL`, or with a CA file that can't be read, it exits with code 2 and says why on stderr.

## Run

Claude Code starts it as a stdio server: the command is `dev-tools/mnemosyne-mcp/mnemosyne-mcp`
(`mnemosyne-mcp.cmd` on Windows), with `MNEMOSYNE_URL` in its env. `dev-tools/installer/p4m mcp register`
registers it with Claude Code (user scope, name `mnemosyne`) while `MNEMOSYNE_URL` is set in `gaia-mcp.env`, and removes
the registration when it isn't. The bridge signs in with your own `gaia-mcp.env` identity; the command never reads or
writes credentials, is idempotent, and re-points a registration that names another folder. `p4m configure` runs it too.

## Tests

`dev-tools/ai/ai test dev-tools` (or, from this folder, `python -m unittest discover -s tests`): the bridge
against a fake Mnemosyne on a free local port, plus `server.py` end to end over stdio.
