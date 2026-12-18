"""What an agy run finds in its run folder in place of Claude Code's own setup (the engine writes it before each run).

agy reads AGENTS.md (not CLAUDE.md), `.agents/mcp_config.json` (it has no --mcp-config), `.agents/hooks.json`,
`.agents/skills/<name>/` and `.agents/rules/*.md`. The workspace's Claude auto-memory (memory.py), which Claude runs
get through `autoMemoryDirectory`, comes as an always-on rule holding its index plus the memory files in
`.agents/memory/`, read-only: agy writes no lessons back. One always-on rule is agy's alone (agy/reading.md:
search before reading, ranged reads, no large file whole), for the reading habits its runs showed. The workspace's
Claude agents (`.claude/agents/*.md`: the reviewers, test-runner, deep-reasoner) come as agy subagents in
`.agents/agents/` (agy_agents.py), which agy calls with invoke_subagent (adt-5850). The agent's tool rules agy can't
express (agy_guard.py) go in `.agents/talos-guard.json`, which the guard hook reads. The files are written into the
run folder, next to the repos' worktrees, never into them: the folder's .runs/.gitignore keeps them out of the
workspace's git status, and a Claude run gets none of them.
"""

import json
import os
import re
import shutil
from pathlib import Path

from . import agy_agents, agy_guard, agy_hook
from .config import AGY_READING_RULE
from .frontmatter import FRONTMATTER, unquote

AGENTS_DIR, AGENTS_FILE = ".agents", "AGENTS.md"      # what prepare writes into the run folder
AGENTS_MD = ("# Agent instructions\n\nThe instructions for this workspace are in CLAUDE.md in this folder; read it "
             "first and follow it. Where it names Claude Code tools or skills, use your own equivalents.\n")
GUARD_TIMEOUT = 10
MEMORY_RULE = "talos-memory.md"
READING_RULE = "talos-reading.md"
RULE_LIMIT = 24_000             # agy reads at most this many bytes of a rule file
MEMORY_HEADER = ("---\ntrigger: always_on\n---\n# Workspace memory\n\nLessons learned in this workspace, not in "
                 "CLAUDE.md. Each line names a file in `.agents/memory/`: before acting where one applies, open it "
                 "and follow it. Read-only: don't edit these files.\n\n")


def prepare(root, folder, tools, servers, memory_dir=None, guard_rules=None):
    """Write the agy files into the run `folder`; `root` is the workspace (its .claude holds the skills and rules),
    `tools` the runtime copy the guard protects, `servers` the MCP servers (mcp.mcp_servers), `memory_dir` the
    workspace's auto-memory folder (memory.folder), None or missing for none, and `guard_rules` the agent's rules
    for the hook (agy_guard.rules), None for none."""
    root, folder = Path(root), Path(folder)
    (folder / AGENTS_FILE).write_text(AGENTS_MD, encoding="utf-8")
    agents = folder / AGENTS_DIR
    agents.mkdir(exist_ok=True)
    (agents / "mcp_config.json").write_text(json.dumps({"mcpServers": servers}, indent=2), encoding="utf-8")
    rules = None
    if guard_rules is not None:
        rules = agy_guard.rules_path(folder)
        # a glob's dev-tools/ names what the folder's own dev-tools is (an issue run: the runtime copy or the issue's
        # worktree; an idea turn: the workspace's checkout), not always the runtime copy
        dev_tools = Path(folder) / "dev-tools"
        alias = os.path.realpath(dev_tools) if os.path.lexists(dev_tools) else tools
        agy_guard.write_rules(rules, guard_rules, [folder, root], {"dev-tools": alias})
    elif agy_guard.rules_path(folder).exists():
        agy_guard.rules_path(folder).unlink()          # another agent's rules from an earlier run
    (agents / "hooks.json").write_text(json.dumps(hooks(tools, rules), indent=2), encoding="utf-8")
    copy_skills(root / ".claude" / "skills", agents / "skills")
    write_rules(root / ".claude" / "rules", agents / "rules")
    write_reading_rule(agents / "rules")
    agy_agents.write_agents(root / ".claude" / "agents", agents / "agents")
    write_memory(Path(memory_dir) if memory_dir else None, agents)


def hooks(tools, rules=None):
    """hooks.json: the guard on every tool call (the runtime copy, and the agent's `rules` file when given)."""
    hook = {"type": "command", "command": agy_hook.command(tools, rules=rules), "timeout": GUARD_TIMEOUT}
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


def write_reading_rule(dest):
    """agy's own reading rule (agy/reading.md from the running copy), always on; write_rules runs first."""
    dest.mkdir(parents=True, exist_ok=True)
    (dest / READING_RULE).write_text(translate_rule(AGY_READING_RULE.read_text(encoding="utf-8")), encoding="utf-8")


def write_memory(source, agents):
    """The memory files copied into .agents/memory (replacing the last run's) and their index as an always-on rule;
    nothing when the workspace has no MEMORY.md. write_rules runs first, so the rules folder holds no old copy."""
    dest = agents / "memory"
    if dest.exists():
        shutil.rmtree(dest)
    index = source / "MEMORY.md" if source else None
    if not index or not index.is_file():
        return
    dest.mkdir()
    for path in sorted(source.glob("*.md")):
        if path.name != "MEMORY.md":
            shutil.copyfile(path, dest / path.name)
    rules = agents / "rules"
    rules.mkdir(exist_ok=True)
    (rules / MEMORY_RULE).write_text(memory_rule(index.read_text(encoding="utf-8")), encoding="utf-8")


def memory_rule(index):
    """The rule text: the header, then the index cut at a whole line when it would pass agy's rule size limit."""
    cut = "\n(The index is cut here at agy's rule size limit; the remaining memories are still in .agents/memory/.)\n"
    text = MEMORY_HEADER + index
    if len(text.encode("utf-8")) <= RULE_LIMIT:
        return text
    budget = RULE_LIMIT - len((MEMORY_HEADER + cut).encode("utf-8"))
    kept = []
    for line in index.splitlines(True):
        budget -= len(line.encode("utf-8"))
        if budget < 0:
            break
        kept.append(line)
    return MEMORY_HEADER + "".join(kept).rstrip("\n") + "\n" + cut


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
