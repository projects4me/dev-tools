"""gaia-mcp's Gaia client, loaded in-process (the tracker is reached only through gaia-mcp). It is imported under its
own module name: `server` would be this tool's server.py."""

import importlib.util
import sys
from pathlib import Path

GAIA_MCP_SERVER = Path(__file__).resolve().parent.parent.parent / "gaia-mcp" / "server.py"
MODULE = "gaia_mcp_server"


def load():
    """The gaia-mcp server module (Gaia, GaiaError, load_env_file, LOCAL_DIR), loaded once."""
    if MODULE not in sys.modules:
        spec = importlib.util.spec_from_file_location(MODULE, GAIA_MCP_SERVER)
        module = importlib.util.module_from_spec(spec)
        sys.modules[MODULE] = module
        spec.loader.exec_module(module)
    return sys.modules[MODULE]
