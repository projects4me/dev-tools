"""The MCP config Talos gives its agents: the gaia server and, when configured, the mnemosyne bridge, both from the
copy Talos runs from; and the code search server agy runs get on top (search_server)."""

import json
import sys

from .config import DEV_TOOLS, GAIA_MCP, env_value

MNEMOSYNE_MCP = DEV_TOOLS / "mnemosyne-mcp"
MNEMOSYNE_KEYS = ("MNEMOSYNE_URL", "MNEMOSYNE_CA_FILE")
SEARCH_MCP = DEV_TOOLS / "search-mcp"
SEARCH = "search"       # the search server's name in an agy run's MCP config and permission rules
SEARCH_RULE = f"mcp({SEARCH}/*)"


def mnemosyne_settings(gaia_env=None, env=None):
    """The agent's MNEMOSYNE_URL (and MNEMOSYNE_CA_FILE): agent.json `env` first, then its Gaia env file
    (gaiaEnv, gaia-mcp.env). Empty when Mnemosyne isn't configured for it."""
    found = {}
    for key in MNEMOSYNE_KEYS:
        value = (env or {}).get(key) or (env_value(gaia_env, key) if gaia_env else "")
        if value:
            found[key] = value
    return found if found.get("MNEMOSYNE_URL") else {}


def mcp_servers(gaia_env=None, env=None):
    """The servers of the agent's MCP config: gaia, plus the mnemosyne bridge when MNEMOSYNE_URL is set for it."""
    servers = {"gaia": {"type": "stdio", "command": sys.executable, "args": [str(GAIA_MCP / "server.py")]}}
    settings = mnemosyne_settings(gaia_env, env)
    if settings:
        servers["mnemosyne"] = {"type": "stdio", "command": sys.executable,
                                "args": [str(MNEMOSYNE_MCP / "server.py")], "env": settings}
    return servers


def search_server(folder):
    """The read-only code search server (search-mcp) for an agy run in `folder`: agy has no search tool of its own
    (Claude runs have Grep and Read). Its tools are allowed by SEARCH_RULE."""
    return {"type": "stdio", "command": sys.executable, "args": [str(SEARCH_MCP / "server.py"), str(folder)]}


def mcp_config(path, gaia_env=None, env=None):
    """The agent's own MCP config: only the gaia server (plus the mnemosyne bridge when MNEMOSYNE_URL is set for
    the agent, see mnemosyne_settings) from this copy of dev-tools (--strict-mcp-config), so nothing else the
    engineer registered is loaded and a dev-tools branch being worked doesn't change the server under a running
    agent. The servers inherit the agent's GAIA_* environment, so the bridge uses its token (file)."""
    servers = mcp_servers(gaia_env, env)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"mcpServers": servers}, indent=2), encoding="utf-8")
    return path
