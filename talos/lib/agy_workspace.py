"""What an agy run finds in its issue workspace in place of Claude Code's own setup (workspaces._share calls this).

agy reads AGENTS.md (not CLAUDE.md), `.agents/mcp_config.json` (it has no --mcp-config), `.agents/hooks.json`,
`.agents/skills/<name>/` and `.agents/rules/*.md`. The files are written into the run folder, next to the repos'
worktrees, never into them: the folder's .runs/.gitignore keeps them out of the workspace's git status, and a
Claude run gets none of them.
"""

import json
import re
import shutil
from pathlib import Path

from . import agy_hook

AGENTS_MD = ("# Agent instructions\n\nThe instructions for this workspace are in CLAUDE.md in this folder; read it "
             "first and follow it. Where it names Claude Code tools or skills, use your own equivalents.\n")
GUARD_TIMEOUT = 10
FRONTMATTER = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?", re.S)


def prepare(root, folder, tools, servers):
    """Write the agy files into the run `folder`; `root` is the workspace (its .claude holds the skills and rules),
    `tools` the runtime copy the guard protects and `servers` the MCP servers (mcp.mcp_servers)."""
    root, folder = Path(root), Path(folder)
    (folder / "AGENTS.md").write_text(AGENTS_MD, encoding="utf-8")
    agents = folder / ".agents"
    agents.mkdir(exist_ok=True)
    (agents / "mcp_config.json").write_text(json.dumps({"mcpServers": servers}, indent=2), encoding="utf-8")
    (agents / "hooks.json").write_text(json.dumps(hooks(tools), indent=2), encoding="utf-8")
    copy_skills(root / ".claude" / "skills", agents / "skills")
    write_rules(root / ".claude" / "rules", agents / "rules")


def hooks(tools):
    """hooks.json: the runtime-copy guard on every tool call."""
    hook = {"type": "command", "command": agy_hook.command(tools), "timeout": GUARD_TIMEOUT}
    return {"talos-guard": {"PreToolUse": [{"matcher": "*", "hooks": [hook]}]}}


def copy_skills(source, dest):
    """The skill folders copied (agy doesn't follow a link to .claude/skills), replacing the last run's copy."""
    if dest.exists():
        shutil.rmtree(dest)
    if source.is_dir():
        shutil.copytree(source, dest)


def write_rules(source, dest):
    """One agy rule per Claude rule, replacing the last run's."""
    if dest.exists():
        shutil.rmtree(dest)
    if not source.is_dir():
        return
    dest.mkdir(parents=True)
    for rule in sorted(source.glob("*.md")):
        (dest / rule.name).write_text(translate_rule(rule.read_text(encoding="utf-8")), encoding="utf-8")


def translate_rule(text):
    """A Claude rule as an agy one: `paths:` globs become `trigger: glob` with `globs:`, a rule without paths is
    `trigger: always_on` (a rule with no valid trigger is silently dropped)."""
    match = FRONTMATTER.match(text)
    paths = frontmatter_paths(match.group(1)) if match else []
    body = text[match.end():] if match else text
    if paths:
        header = f'trigger: glob\nglobs: {json.dumps(",".join(paths))}'
    else:
        header = "trigger: always_on"
    return f"---\n{header}\n---\n{body}"


def frontmatter_paths(block):
    """The globs of a rule's `paths:` key: a block list, an inline [a, b] list or one scalar."""
    paths, listing = [], False
    for line in block.splitlines():
        item = re.match(r"^\s*-\s*(.+?)\s*$", line)
        if listing and item:
            paths.append(unquote(item.group(1)))
            continue
        key = re.match(r"^paths:\s*(.*?)\s*$", line)
        listing = bool(key)
        if key and key.group(1).startswith("["):
            paths += [unquote(p) for p in key.group(1).strip("[]").split(",") if p.strip()]
        elif key and key.group(1):
            paths.append(unquote(key.group(1)))
    return paths


def unquote(value):
    value = value.strip()
    return value[1:-1] if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'" else value
