"""The workspace's Claude agents (`.claude/agents/*.md`) as agy subagents in a run folder's `.agents/agents/`, which
agy calls with invoke_subagent (adt-5850): the same name, description and body, `subagent: true`, `mainAgent: false`,
the model left to inherit, and the Claude tools mapped to agy's, so an agent without edit tools gets none. Every
agent is translated, not a fixed list, so a new one needs no change here.
"""

import json
import shutil

from . import frontmatter
from .config import TalosError
from .frontmatter import FRONTMATTER, unquote

# a Claude agent's tools as agy's (agy's migrate-agent-settings skill); a tool with no equivalent is dropped. Grep and
# Glob are lossy: agy has no search tool of its own, so an agent that also has Bash searches through run_command
AGENT_TOOLS = {"Read": "read_file", "Grep": "read_file", "Glob": "read_file", "Bash": "run_command",
               "Edit": "edit_file", "MultiEdit": "edit_file", "Write": "write_file", "WebFetch": "search_web",
               "WebSearch": "search_web"}
ALL_TOOLS = ("read_file", "edit_file", "write_file", "run_command", "manage_task", "search_web")  # Claude: no `tools`
READ_ONLY_TOOLS = ("read_file",)    # tools given but none mapped: the least an agent can do, never more than it had
BUILT_IN_AGENTS = {"self", "research", "browser", "image-generator"}


def write_agents(source, dest):
    """One agy subagent per Claude agent, replacing the last run's. Two agents with one name (also after the
    built-in prefix) are an error naming both files: agy would keep only one, silently."""
    if dest.exists():
        shutil.rmtree(dest)
    if not source.is_dir():
        return
    dest.mkdir(parents=True)
    seen = {}
    for agent in sorted(source.glob("*.md")):
        name, text = translate_agent(agent.read_text(encoding="utf-8"), agent.stem, agent)
        if name in seen:
            raise TalosError(f"agents {seen[name].name} and {agent.name} in {source} both become the agy agent "
                             f"'{name}': rename one")
        seen[name] = agent
        (dest / agent.name).write_text(text, encoding="utf-8")


def translate_agent(text, stem, path=None):
    """(name, file text) of a Claude agent as an agy subagent: its name (the file's when it has none; prefixed when
    agy has it built in), description and tools mapped to agy's, `subagent: true`, `mainAgent: false`, and its body
    as the system prompt. The model is left to inherit the run's (a Claude model name means nothing to agy). `path`
    names the file in errors."""
    match = FRONTMATTER.match(text)
    keys = frontmatter.keys(match.group(1), path or stem) if match else {}
    body = text[match.end():] if match else text
    name = keys.get("name") or stem
    if name in BUILT_IN_AGENTS:
        name = f"claude-{name}"
    header = (f"name: {json.dumps(name)}\ndescription: {json.dumps(keys.get('description') or name)}\n"
              f"subagent: true\nmainAgent: false\ntools: [{', '.join(agent_tools(keys.get('tools')))}]")
    return name, f"---\n{header}\n---\n{body}"


def agent_tools(value):
    """agy's tools for a Claude agent's `tools`: a string ("Bash(git diff:*), Read" or "[Bash, Read]") or a block
    list. None (no `tools`) means all, as in Claude; tools of which none maps give READ_ONLY_TOOLS, not `[]`."""
    if value is None:
        return list(ALL_TOOLS)
    items = value if isinstance(value, list) else split_top_level(value.strip().strip("[]"))
    mapped = {AGENT_TOOLS.get(unquote(item).split("(", 1)[0].strip()) for item in items}
    return [t for t in ALL_TOOLS if t in mapped] or list(READ_ONLY_TOOLS)


def split_top_level(value):
    """`value` split at the commas outside parentheses (`Bash(git diff:*, x), Read` is two tools)."""
    parts, depth, current = [], 0, ""
    for char in value:
        depth += {"(": 1, ")": -1}.get(char, 0)
        if char == "," and depth <= 0:
            parts.append(current)
            current = ""
        else:
            current += char
    return [p.strip() for p in parts + [current] if p.strip()]
