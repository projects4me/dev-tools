"""The folder an ideas turn runs in when its engine reads its setup from there (agy: AGENTS.md, .agents/ MCP
servers, guard hook, skills, rules; Engine.needs_run_folder).

A Claude turn runs in the workspace root and gets its MCP config and hooks as flags. An agy turn gets them only from
the folder it runs in, and the workspace root is the engineer's checkout, so each such turn gets its own folder,
`<workspace>/.runs/ideas/<label>` (the .runs/.gitignore keeps it out of git; workspace_gc removes only issue-N
folders). It is laid out as the workspace looks to a Claude turn, which sees the whole workspace: every top-level
folder of the workspace (the repos, `dev-tools` with its per-machine state such as Nestor's map.md, `.claude`, and
any other) is linked, so a path relative to the workspace resolves the same, and what the agent may write is still
kept by its rules (the guard hook); `.dev-tools-runtime` links to the copy Talos runs from (the `ai` wrapper hands
over to it), and CLAUDE.md is copied. A link to a folder the workspace no longer has is removed.
"""

import shutil
from pathlib import Path

from .. import workspaces

IDEAS_DIR = "ideas"
NOT_LINKED = {".git", workspaces.RUNS_DIR, workspaces.RUNTIME_NAME}   # the repo, the run folders, linked to `tools`


def path(root, label):
    return Path(root) / workspaces.RUNS_DIR / IDEAS_DIR / label


def prepare(root, tools, label, own=()):
    """Create (or refresh) the turn's folder and return it; `tools` is the runtime copy Talos runs from, `own` the
    names the engine writes there (Engine.folder_entries), which are never linked."""
    root, folder = Path(root), path(root, label)
    links = {entry.name: entry for entry in _workspace_folders(root, own)}
    links[workspaces.RUNTIME_NAME] = Path(tools)
    if folder.is_dir():
        for child in folder.iterdir():          # a folder the workspace renamed or removed since the last turn
            if child.name not in links and workspaces.is_link(child):
                workspaces.unlink(child)
    workspaces.share(root, folder, links)
    return folder


def _workspace_folders(root, own):
    skip = NOT_LINKED | set(own)
    return [entry for entry in sorted(root.iterdir()) if entry.is_dir() and entry.name not in skip]


def for_turn(engine, agent, mcp, root, tools, label):
    """The folder a streamed turn of `engine` starts in: the workspace root, or for an engine that reads its setup
    from there (needs_run_folder) the turn's own folder, laid out and set up for `agent`; None means the root."""
    if not engine.needs_run_folder:
        return None
    folder = prepare(root, tools, label, engine.folder_entries)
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
