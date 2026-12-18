"""Per-issue workspaces: each Talos run works in <workspace>/.runs/issue-N, so runs never switch branches under
each other.

The folder holds the issue's repo as a git worktree on claude-issue-N, the tooling linked in (a junction on
Windows, a symlink elsewhere) and the workspace CLAUDE.md and .claude, so `dev-tools/ai/ai`, the prompts and the
allowed tools work unchanged with the folder as cwd. Talos names it in P4M_WORKSPACE, which `ai` follows to find
the repo. A workspace is sticky: it stays (with any uncommitted work) until it is removed when the issue is done.
"""

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path


RUNS_DIR = ".runs"
# the same name as ai/lib/common.py RUNTIME_NAME
RUNTIME_NAME = ".dev-tools-runtime"     # where the `ai` wrapper looks for the tooling (installer/runtime.py)
NO_WORKTREE = ("pr4m",)                  # the workspace root repo is worked in place, never as a worktree
REPO_PATH = {}                           # repo name -> folder in the workspace, when they differ
SHARED = ("CLAUDE.md",)                  # copied from the workspace
LINKED = (".claude",)                    # linked to the workspace's folder (skills, agents, settings)


class WorkspaceError(Exception):
    """A workspace step failed; the message says which and why."""


class BranchCheckedOut(WorkspaceError):
    """claude-issue-N is checked out in another folder, so git refuses a second worktree on it."""

    def __init__(self, branch, folder):
        self.branch, self.folder = branch, folder
        super().__init__(f"branch {branch} is checked out in {folder}")


def ai_common():
    """ai/lib/common.py, the one place that knows each repo's base branch. Loaded by file because `lib` is also
    the name of this package; common.py's imports are the standard library's."""
    spec = importlib.util.spec_from_file_location(
        "ai_common", Path(__file__).resolve().parents[2] / "ai" / "lib" / "common.py")
    if "ai_common" not in sys.modules:
        module = importlib.util.module_from_spec(spec)
        sys.modules["ai_common"] = module
        spec.loader.exec_module(module)
    return sys.modules["ai_common"]


def base_branch(repo):
    return ai_common().base_branch(repo)


def applies(repo):
    """Whether a run on this repo gets a worktree (the workspace root repo and an issue without a repo don't)."""
    return bool(repo) and repo not in NO_WORKTREE


def branch_name(issue):
    return f"claude-issue-{issue}"


def path(root, issue):
    return Path(root) / RUNS_DIR / f"issue-{issue}"


def repo_folder(root, issue, repo):
    """The repo's folder in the issue's workspace."""
    return path(root, issue) / REPO_PATH.get(repo, repo)


def _git(cwd, *args, check=True):
    cp = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                        errors="replace", stdin=subprocess.DEVNULL)
    if check and cp.returncode != 0:
        raise WorkspaceError(f"git {' '.join(args)} failed in {cwd}: {(cp.stderr or cp.stdout).strip()}")
    return cp.stdout.strip()


def link(target, link_path):
    """A directory link: a junction on Windows (no admin or developer mode needed), a symlink elsewhere."""
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link_path))
    else:
        os.symlink(str(target), str(link_path), target_is_directory=True)


def is_link(p):
    p = Path(p)
    if p.is_symlink():
        return True
    if os.name == "nt":
        try:
            return bool(os.readlink(p))  # readlink reads junctions too (Python 3.8+)
        except (OSError, ValueError):
            return False
    return False


def unlink(p):
    """Remove a link without touching what it points to."""
    if os.name == "nt" and not Path(p).is_symlink():
        os.rmdir(p)                      # a junction: rmdir removes the link, not the target
    else:
        os.unlink(p)


def ensure(root, tools, issue, repo):
    """Create the issue's workspace if needed (idempotent) and return its path.

    root: the workspace (holds the repos); tools: the dev-tools copy Talos runs from (the runtime copy).
    The worktree is made on claude-issue-N: an existing branch is reused, a new one starts at origin/<base>.
    git refuses a branch checked out in another worktree, which keeps two runs off one branch.
    An agy run's own files are written by its engine before the run (runner.Job.prepare, agy_workspace.py).
    """
    root, tools = Path(root), Path(tools)
    folder = path(root, issue)
    folder.mkdir(parents=True, exist_ok=True)
    name = REPO_PATH.get(repo, repo)
    if is_link(folder / name):
        # A link in the repo's place (a dev-tools/ link to the runtime copy, made when the issue was in another
        # repo) has the copy's .git behind it, so the run would work in the copy instead of its own worktree.
        unlink(folder / name)
    if not (folder / name / ".git").exists():
        _add_worktree(root / name, folder / name, issue, base_branch(repo))
    follow_remote(folder / name, issue)
    _share(root, tools, folder, name)
    return folder


def _share(root, tools, folder, name):
    """Link the tooling and the shared folders into the workspace folder and copy the shared files."""
    # The `ai` wrapper hands over to <its folder>/../../.dev-tools-runtime when that exists, so this link sends
    # the run's `dev-tools/ai/ai` to the tooling Talos runs from, also when dev-tools/ is the issue's worktree.
    links = {RUNTIME_NAME: tools, **{n: root / n for n in LINKED}}
    if name != "dev-tools":
        links["dev-tools"] = tools
    share(root, folder, links)


def share(root, folder, links):
    """Lay out a run folder under <root>/.runs: create it (and the .gitignore that keeps the runs out of the
    workspace repo's `git status`), point each of `links` (name -> target) at its target, re-pointing a link left
    at another or a vanished target (a moved workspace, another tooling copy), and copy the SHARED files. A target
    that doesn't exist gets no link."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    ignore = Path(root) / RUNS_DIR / ".gitignore"
    if not ignore.exists():
        ignore.write_text("*\n", encoding="utf-8")
    for name, target in links.items():
        where = folder / name
        if is_link(where) and not _points_at(where, target):
            unlink(where)
        if Path(target).exists() and not os.path.lexists(where):
            link(target, where)
    for file_name in SHARED:
        if (Path(root) / file_name).exists():
            shutil.copyfile(Path(root) / file_name, folder / file_name)


def _points_at(link_path, target):
    try:
        return Path(os.path.realpath(link_path)) == Path(os.path.realpath(target)) and Path(target).exists()
    except OSError:
        return False


def base_checkout(root, tools, issue, repo):
    """A throwaway workspace (<root>/.runs/base-issue-N) with the repo detached at origin/<base>, for running tests
    on the base branch without touching the issue's own workspace; the repo's folder in it. One left over from an
    earlier check is removed first."""
    root, tools = Path(root), Path(tools)
    folder = scratch_path(root, issue)
    remove_checkout(root, folder)
    name = REPO_PATH.get(repo, repo)
    main = root / name
    if not (main / ".git").exists():
        raise WorkspaceError(f"no git checkout at {main}")
    folder.mkdir(parents=True)
    _git(main, "fetch", "-q", "origin")
    _git(main, "worktree", "add", "--detach", str(folder / name), f"origin/{base_branch(repo)}")
    _share(root, tools, folder, name)
    return folder / name


def scratch_path(root, issue):
    return Path(root) / RUNS_DIR / f"base-issue-{issue}"


def remove_checkout(root, folder):
    """Remove a throwaway workspace: its worktrees (discarding any changes), its links (never their targets) and the
    folder. Nothing to do when it is gone."""
    root, folder = Path(root), Path(folder)
    if not folder.exists():
        return
    for child in folder.iterdir():
        if not is_link(child) and (child / ".git").is_file():
            _git(root / child.name, "worktree", "remove", "--force", str(child))
    for child in folder.iterdir():
        if is_link(child):
            unlink(child)
    shutil.rmtree(folder)


def _add_worktree(main, dest, issue, base):
    if not (main / ".git").exists():
        raise WorkspaceError(f"no git checkout at {main}")
    branch = branch_name(issue)
    _git(main, "fetch", "-q", "origin")
    _git(main, "worktree", "prune")
    if _git(main, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False):
        held = _checked_out_in(main, branch)
        if held and held != Path(dest).resolve():
            raise BranchCheckedOut(branch, held)
        behind = _git(main, "rev-list", "--count", f"{branch}..origin/{base}", check=False)
        state = f"{behind} commits behind" if behind not in ("", "0") else "not behind"
        print(f"talos: reusing {branch} in {main.name}: {state} origin/{base} (not rebased)", file=sys.stderr)
        _git(main, "worktree", "add", str(dest), branch)
    else:
        _git(main, "worktree", "add", "-b", branch, str(dest), f"origin/{base}")


def follow_remote(worktree, issue):
    """Fast-forward claude-issue-N to the copy on GitHub when that moved ahead (Agent Agamemnon updates a PR branch
    that fell behind its base) and the local branch has nothing of its own: a clean tree whose head GitHub's branch
    contains. Anything else is left alone. Returns True when it moved the branch."""
    branch = branch_name(issue)
    _git(worktree, "fetch", "-q", "origin", branch, check=False)       # a branch never pushed has no copy: fine
    remote = _git(worktree, "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}", check=False)
    if not remote or _git(worktree, "rev-parse", "HEAD", check=False) == remote:
        return False
    if _git(worktree, "status", "--porcelain", check=False) or not _succeeds(
            worktree, "merge-base", "--is-ancestor", "HEAD", remote):
        return False
    _git(worktree, "merge", "--ff-only", "-q", remote)
    print(f"talos: {branch} fast-forwarded to origin/{branch} ({remote[:7]})", file=sys.stderr)
    return True


def _succeeds(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, stdin=subprocess.DEVNULL).returncode == 0


def branch_holder(root, repo, issue):
    """The folder outside the issue's own workspace where claude-issue-N of the repo is checked out, or None. Reads
    git's worktree list only (nothing is pruned or changed); a listed folder that no longer exists holds nothing."""
    main = Path(root) / repo
    if not (main / ".git").exists():
        return None
    held = _checked_out_in(main, branch_name(issue))
    if held is None or held == (path(root, issue) / repo).resolve() or not held.exists():
        return None
    return held


def _checked_out_in(main, branch):
    """The folder where the branch is checked out (the main checkout or a worktree), or None."""
    folder = None
    for line in _git(main, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            folder = Path(line[len("worktree "):]).resolve()
        elif line == f"branch refs/heads/{branch}":
            return folder
    return None


def worktrees(root, issue):
    """The git worktrees in the issue's workspace (not the links to the shared folders)."""
    folder = path(root, issue)
    if not folder.is_dir():
        return []
    return [c for c in folder.iterdir() if not is_link(c) and (c / ".git").is_file()]


def dirty(root, issue):
    """Names of the issue's worktrees that have uncommitted changes."""
    return [w.name for w in worktrees(root, issue) if _git(w, "status", "--porcelain")]


def prune(root):
    """Drop the git bookkeeping of worktrees whose folders are gone, in every repo of the workspace."""
    for repo in sorted(p for p in Path(root).iterdir() if (p / ".git").exists()):
        _git(repo, "worktree", "prune", check=False)


def remove(root, issue, force=False):
    """Remove the issue's workspace: the links (never their targets), the worktrees (their branches stay) and the
    folder. Refuses when a worktree has uncommitted changes, unless force. Returns whether anything was there."""
    root = Path(root)
    folder = path(root, issue)
    if not folder.exists():
        return False
    worktrees = [c for c in folder.iterdir() if not is_link(c) and (c / ".git").is_file()]
    if not force:
        dirty = [w.name for w in worktrees if _git(w, "status", "--porcelain")]
        if dirty:
            raise WorkspaceError(f"uncommitted changes in {', '.join(dirty)} under {folder} (force to discard them)")
    for worktree in worktrees:           # worktrees first, so a failure leaves the workspace whole for a retry
        _git(root / worktree.name, "worktree", "remove", *(["--force"] if force else []), str(worktree))
    for child in folder.iterdir():       # links before the folder, so removing it can't reach into their targets
        if is_link(child):
            unlink(child)
    shutil.rmtree(folder)
    return True


def env(folder):
    """What a run in the workspace needs in its environment: `ai` resolves the repos from P4M_WORKSPACE."""
    return {"P4M_WORKSPACE": str(folder)}
