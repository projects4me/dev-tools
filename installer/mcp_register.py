"""Register the workspace's MCP servers (gaia, mnemosyne) with Claude Code. Idempotent; used by `p4m configure` and
`p4m mcp register`. Reads only MNEMOSYNE_URL from gaia-mcp.env and never writes any credential."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

GAIA_SERVER = "gaia"
MNEMOSYNE_SERVER = "mnemosyne"


def _say(msg=""):
    print(msg, flush=True)


def _ok(msg):
    _say(f"  ok    {msg}")


def _warn(msg):
    _say(f"  WARN  {msg}")


def find_claude():
    """The Claude Code CLI: on PATH, else the newest copy inside the VS Code extension (which doesn't add it to PATH)."""
    found = shutil.which("claude")
    if found:
        return found
    exe = "claude.exe" if os.name == "nt" else "claude"
    candidates = list((Path.home() / ".vscode" / "extensions").glob(f"anthropic.claude-code-*/resources/native-binary/{exe}"))

    def version(path):  # .../anthropic.claude-code-2.1.300-win32-x64/resources/native-binary/claude.exe
        parts = path.parents[2].name.split("-")
        return tuple(int(x) for x in parts[2].split(".") if x.isdigit()) if len(parts) > 2 else ()

    return str(max(candidates, key=version)) if candidates else None


def mnemosyne_url(env_file):
    """MNEMOSYNE_URL from the process environment, else the engineer's gaia-mcp.env ('' when unset); no other key is
    looked at."""
    if os.environ.get("MNEMOSYNE_URL"):
        return os.environ["MNEMOSYNE_URL"]
    if not env_file.exists():
        return ""
    for line in env_file.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.strip().partition("=")
        if sep and key.strip() == "MNEMOSYNE_URL":
            return value.strip().strip('"').strip("'")
    return ""


def _norm(text):
    return text.lower().replace("\\", "/")


def _register(claude, name, command, label):
    """Add `name` running `command` (a list), re-pointing a registration that differs. True when it ends up registered."""
    cmd = ["mcp", "add", "--scope", "user", name, "--", *command]
    current = subprocess.run([claude, "mcp", "get", name], capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if current.returncode == 0:
        if _norm(" ".join(command)) in _norm(current.stdout):
            _ok(f"{label} already registered for this workspace")
            return True
        removed = subprocess.run([claude, "mcp", "remove", name, "-s", "user"], capture_output=True, text=True,
                                 stdin=subprocess.DEVNULL)
        if removed.returncode != 0:
            _warn(f"could not replace the {label} registration: {(removed.stderr or removed.stdout).strip()[:200]}\n"
                  f"        run: \"{claude}\" mcp remove {name} -s user, then p4m mcp register")
            return False
        _ok(f"removed the {label} registration that differed from this workspace")
    r = subprocess.run([claude, *cmd], capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if r.returncode == 0:
        _ok(f"{label} registered with Claude Code (restart Claude Code to load it)")
        return True
    else:
        _warn(f"could not register {label}: {(r.stderr or r.stdout).strip()[:200]}\n"
              f"        run: \"{claude}\" " + " ".join(cmd))
        return False


def _unregister(claude, name, label):
    """Remove a registration of our launcher made earlier; nothing to do when there is none or it is someone else's."""
    current = subprocess.run([claude, "mcp", "get", name], capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if current.returncode != 0 or "mnemosyne-mcp" not in _norm(current.stdout):
        return True
    removed = subprocess.run([claude, "mcp", "remove", name, "-s", "user"], capture_output=True, text=True,
                             stdin=subprocess.DEVNULL)
    if removed.returncode != 0:
        _warn(f"could not remove the {label} registration: {(removed.stderr or removed.stdout).strip()[:200]}")
        return False
    _ok(f"removed the {label} registration (MNEMOSYNE_URL is not set)")
    return True


def mnemosyne_launcher(tools_dir):
    return tools_dir / "mnemosyne-mcp" / ("mnemosyne-mcp.cmd" if os.name == "nt" else "mnemosyne-mcp")


def register_mcp(tools_dir, env_file):
    """gaia always; mnemosyne only while MNEMOSYNE_URL is set, else a stale registration is removed. True when all
    went through (False with no CLI, or when an add or remove failed)."""
    server = tools_dir / "gaia-mcp" / "server.py"
    gaia_cmd = [sys.executable, str(server)]
    claude = find_claude()
    if not claude:
        _warn("Claude Code CLI not found (not on PATH, no VS Code extension); register the MCP servers yourself:\n"
              "        claude mcp add --scope user gaia -- " + " ".join(gaia_cmd))
        return False
    ok = _register(claude, GAIA_SERVER, gaia_cmd, "gaia MCP server")
    if mnemosyne_url(env_file):
        return _register(claude, MNEMOSYNE_SERVER, [str(mnemosyne_launcher(tools_dir))], "mnemosyne MCP server") and ok
    return _unregister(claude, MNEMOSYNE_SERVER, "mnemosyne MCP server") and ok
