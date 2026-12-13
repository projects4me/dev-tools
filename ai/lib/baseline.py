"""Which tests already fail on the base branch, by name, cached per base commit.

`ai test` uses this to tell a new failure from an old one without stashing and re-running by hand. The
baseline runs on a detached worktree of the base commit (dev-tools/ai/state/baseline/<repo>), so the
branch being worked on is never touched.
"""

import json
import os
import shutil
import time

from .common import AiError, STATE_DIR, git, p4m, run, say, state_locked

BASELINE_DIR = STATE_DIR / "baseline"
SCHEMA = "checkout"          # entries recorded before the test database took the checkout's schema are discarded
LOCK_WAIT = 3 * 3600         # another run's baseline runs whole suites: wait for it rather than fail
KEEP_COMMITS = 5             # parallel Talos runs sit on a few merge-bases: keep each one's baseline, oldest dropped
REPLACE_TRIES = 20           # Windows refuses to replace a file another run is reading: retry briefly
REPLACE_PAUSE = 0.05


def _file(repo):
    return STATE_DIR / f"baseline-{repo}.json"


def _commits(repo):
    """{sha: {suite: [failing test names]}}, oldest saved first. Reads the single-commit file of earlier versions;
    an unreadable file, another schema or another shape is no baseline."""
    try:
        data = json.loads(_file(repo).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        return {}
    commits = {data["sha"]: data.get("suites")} if "sha" in data else data.get("commits")
    if not isinstance(commits, dict):
        return {}
    return {sha: suites for sha, suites in commits.items() if isinstance(sha, str) and isinstance(suites, dict)}


def _write(repo, commits):
    """Replaces the file whole, so a reader never sees half of it. Callers hold the baseline lock."""
    STATE_DIR.mkdir(exist_ok=True)
    path = _file(repo)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(json.dumps({"schema": SCHEMA, "commits": commits}, indent=2), encoding="utf-8")
        for attempt in range(REPLACE_TRIES):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == REPLACE_TRIES - 1:
                    raise
                time.sleep(REPLACE_PAUSE)
    except OSError as e:
        tmp.unlink(missing_ok=True)
        raise AiError(f"could not write the {repo} baseline {path}: {e}")


def load(repo, sha):
    """{suite: [failing test names]} recorded for base commit `sha` (may hold only some suites)."""
    return _commits(repo).get(sha, {})


def recent_failures(repo, suite, exclude):
    """{test name: newest base commit it failed on} for `suite` over the recorded base commits other than `exclude`:
    the candidates worth re-running on the base (`confirm`) before a branch failure is called new."""
    found = {}
    for sha, suites in _commits(repo).items():       # oldest first: a newer commit overwrites an older one
        if sha != exclude:
            for name in suites.get(suite) or []:
                found[name] = sha
    return found


def previous(repo, sha, suite, is_ancestor):
    """(commit, failing names) of the newest recorded base commit before `sha` that ran `suite` and is_ancestor(commit,
    sha); (None, None) when there is none, so nothing can be called new on `sha`."""
    for other, suites in reversed(list(_commits(repo).items())):     # newest saved first
        if other != sha and suite in suites and is_ancestor(other, sha):
            return other, suites[suite] or []
    return None, None


def is_clean_base(repo, sha):
    """Whether the checkout is the base commit `sha` itself with no tracked change: its failures are the base's, so
    its own baseline would excuse every one of them."""
    if not sha or (git(repo, "rev-parse", "HEAD", check=False) or "") != sha:
        return False
    return not (git(repo, "status", "--porcelain", "--untracked-files=no", check=False) or "").strip()


def save(repo, sha, suite, failures):
    """Records `suite`'s failures on `sha`, makes `sha` the newest commit and drops all but the newest
    KEEP_COMMITS. Callers hold the baseline lock."""
    commits = _commits(repo)
    suites = commits.pop(sha, {})
    suites[suite] = sorted(set(failures))
    commits[sha] = suites
    _write(repo, dict(list(commits.items())[-KEEP_COMMITS:]))


def forget(repo, sha):
    """Drops the baseline recorded for `sha`, keeping the other commits', so the next require runs it again."""
    with state_locked(f"baseline-{repo}", wait_seconds=LOCK_WAIT,
                      waiting=f"waiting for another run's {repo} baseline"):
        commits = _commits(repo)
        if commits.pop(sha, None) is not None:
            _write(repo, commits)


def _linked(path):
    """Whether the checkout's `.git` still leads to a git dir. A worktree's `.git` is a file naming its folder in the
    repo's git dir (`gitdir: <path>`, absolute or relative to the checkout); that folder is gone once the workspace
    moves (Windows to Linux) or the worktree is pruned, and git then refuses every command in the checkout."""
    link = path / ".git"
    if link.is_dir():
        return True
    try:
        text = link.read_text(encoding="utf-8").strip()
    except OSError:
        return False
    return text.startswith("gitdir:") and (path / text[len("gitdir:"):].strip()).is_dir()


def worktree(repo, sha):
    """A detached worktree of the repo at `sha`, created or moved there; returns its path."""
    path = BASELINE_DIR / repo
    if path.exists() and not _linked(path):
        say(f"baseline worktree {path} has no working .git link: rebuilding it")
        shutil.rmtree(path)
    if not path.exists():
        BASELINE_DIR.mkdir(parents=True, exist_ok=True)
        git(repo, "worktree", "prune")
        git(repo, "worktree", "add", "--detach", "-f", str(path), sha)
    else:
        run(["git", "-C", str(path), "checkout", "-q", "--detach", "-f", sha])
        run(["git", "-C", str(path), "clean", "-qfd"])
    say(f"baseline worktree {path} at {sha[:8]}")
    return path


def require(repo, sha, suites, runner):
    """Make sure the baseline has `suites` for `sha`, running the missing ones with runner(suite, src).
    Parallel Talos runs share the baseline worktree and its test container, so one run at a time fills it;
    the others then find the suites it recorded."""
    try:
        with state_locked(f"baseline-{repo}", wait_seconds=LOCK_WAIT,
                          waiting=f"waiting for another run's {repo} baseline"):
            return _require(repo, sha, suites, runner)
    except AiError:
        have = load(repo, sha)      # the run holding the lock may have recorded what this one needs
        if all(s in have for s in suites):
            return have
        raise


def _require(repo, sha, suites, runner):
    have = load(repo, sha)
    missing = [s for s in suites if s not in have]
    if not missing:
        drop_container(repo)
        return have
    say(f"\nbaseline: running {', '.join(missing)} on {sha[:8]} to classify failures (one-off per base commit)")
    src = worktree(repo, sha)
    try:
        for suite in missing:
            result = runner(suite, src)
            if result.summary.startswith("no summary"):
                raise AiError(f"baseline run of {suite} produced no summary; see {result.log}")
            if "setup failed: " in result.summary:           # p4m could not prepare the container: no tests ran
                raise AiError(f"baseline run of {suite} could not set up its container ({result.summary})")
            save(repo, sha, suite, result.failures)
            say(f"baseline {suite}: {len(result.failures)} failing on {sha[:8]}")
    finally:
        drop_container(repo)
    return load(repo, sha)


def drop_container(repo):
    """Remove the baseline worktree's test container: a baseline run is one-off per base commit. Also
    called when nothing is missing, because a hard-killed run (taskkill /F, a timed-out tool call) never
    reaches require's `finally` and leaves it running."""
    if (BASELINE_DIR / repo).exists():
        run(p4m("test", "clean", "--src", str(BASELINE_DIR / repo)), check=False)
