"""The folder an ideas turn runs in when its engine reads its setup from there (agy: AGENTS.md, .agents/ MCP
servers, guard hook, skills, rules; Engine.needs_run_folder).

A Claude turn runs in the workspace root and gets its MCP config and hooks as flags. An agy turn gets them only from
the folder it runs in, and the workspace root is the engineer's checkout, so each such turn gets its own folder,
`<workspace>/.runs/ideas/<label>` (the .runs/.gitignore keeps it out of git; workspace_gc removes only issue-N
folders). It is laid out as the workspace looks to a Claude turn: `dev-tools` and `.claude` link to the workspace's
own (so per-machine state such as Nestor's map.md is the real one), `.dev-tools-runtime` to the copy Talos runs from
(the `ai` wrapper hands over to it), and CLAUDE.md is copied.
"""

import shutil
from pathlib import Path

from .. import workspaces

IDEAS_DIR = "ideas"


def path(root, label):
    return Path(root) / workspaces.RUNS_DIR / IDEAS_DIR / label


def prepare(root, tools, label):
    """Create (or refresh) the turn's folder and return it; `tools` is the runtime copy Talos runs from."""
    root, folder = Path(root), path(root, label)
    links = {workspaces.RUNTIME_NAME: Path(tools), "dev-tools": root / "dev-tools",
             **{name: root / name for name in workspaces.LINKED}}
    workspaces.share(root, folder, links)
    return folder


def for_turn(engine, agent, mcp, root, tools, label):
    """The folder a streamed turn of `engine` starts in: the workspace root, or for an engine that reads its setup
    from there (needs_run_folder) the turn's own folder, laid out and set up for `agent`; None means the root."""
    if not engine.needs_run_folder:
        return None
    folder = prepare(root, tools, label)
    engine.prepare(folder, agent, mcp, tools)
    return folder


def remove(root, label):
    """Delete a turn's folder (a one-off run's, such as a replay's); the links go, not what they point at."""
    folder = path(root, label)
    if not folder.exists():
        return
    for child in folder.iterdir():
        if workspaces.is_link(child):
            workspaces.unlink(child)
    shutil.rmtree(folder, ignore_errors=True)
