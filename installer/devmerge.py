"""The checkout's working tree merged with the current dev, as GitHub tests a PR (refs/pull/N/merge).

The merge runs on the host in git's object store, never in the working tree: the working tree (tracked plus
untracked-but-not-ignored files) is written to a tree through a temporary copy of the index, committed on top of
HEAD, and merged with `origin/dev` by `git merge-tree --write-tree` (git 2.38+). The result is the list of files
whose merged content differs from the working tree (`DevMerge.files`), which the test container's sync copies in
from git instead of from the checkout. When dev is already in the branch the merge is skipped: nothing differs.
The commits and trees it writes are unreachable and go with git's next gc.
"""
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

REMOTE = "origin"
BRANCH = "dev"
GITLINK = "160000"
FETCH_TIMEOUT = 60
# a fetch must fail, not wait on a credential prompt (a terminal one, or Git Credential Manager's window)
NO_PROMPT = {"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
# commit-tree needs an identity; a machine without one configured must still merge
IDENTITY = {"GIT_AUTHOR_NAME": "p4m", "GIT_AUTHOR_EMAIL": "p4m@localhost",
            "GIT_COMMITTER_NAME": "p4m", "GIT_COMMITTER_EMAIL": "p4m@localhost"}


# printed by `p4m test lint|ember`; `ai test` reads the leading words (ai/lib/tests.py MERGE_LINE)
MERGED_LINE = "p4m: merged with {ref} {commit}{stale}{note}"
STALE = " [stale: fetch failed]"
CONFLICT_LINE = "p4m: conflicts with dev: merge {ref} into the branch first ({paths})"
UNMERGED_LINE = "p4m: not merged with dev: {reason}"
FETCH_FAILED_LINE = "p4m: could not fetch {ref}, merging the local copy: {reason}"


class DevMergeError(Exception):
    """The merge could not be computed (no dev ref, git too old)."""


class DevMergeConflict(Exception):
    """The working tree conflicts with dev; `paths` are the conflicted files."""

    def __init__(self, paths):
        super().__init__(", ".join(paths))
        self.paths = paths


@dataclass(frozen=True)
class Blob:
    sha: str
    mode: str           # git file mode, e.g. "100644"


@dataclass
class DevMerge:
    ref: str                                    # e.g. "origin/dev"
    commit: str                                 # the dev commit merged
    files: dict = field(default_factory=dict)   # path -> Blob of the merged content, or None (deleted by the merge)

    @property
    def short(self):
        return self.commit[:10]


def _git(checkout, *args, env=None, check=True, input=None, timeout=None):
    try:
        r = subprocess.run(["git", "-C", str(checkout), *args], capture_output=True, input=input, timeout=timeout,
                           env={**os.environ, **env} if env else None, stdin=None if input else subprocess.DEVNULL)
    except FileNotFoundError:
        raise DevMergeError("git is not installed or not on PATH")
    if check and r.returncode != 0:
        raise DevMergeError(f"git {' '.join(args)}: {r.stderr.decode('utf-8', 'replace').strip()}")
    return r


def _out(r):
    return r.stdout.decode("utf-8", "replace").strip()


def fetch(checkout, remote=REMOTE, branch=BRANCH):
    """Update `remote/branch`. Returns None, or git's error when the fetch failed (the old ref is then used)."""
    try:
        r = _git(checkout, "fetch", "--quiet", "--no-tags", remote,
                 f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}", env=NO_PROMPT, check=False,
                 timeout=FETCH_TIMEOUT)
    except subprocess.TimeoutExpired:
        return f"timed out after {FETCH_TIMEOUT}s"
    return None if r.returncode == 0 else (r.stderr.decode("utf-8", "replace").strip() or "fetch failed")


def working_tree(checkout):
    """The tree of the working tree as `git add -A` would stage it, written without touching the real index."""
    real = Path(checkout) / _out(_git(checkout, "rev-parse", "--git-path", "index"))
    with tempfile.TemporaryDirectory(prefix="p4m-merge-") as tmp:
        index = Path(tmp) / "index"
        if real.exists():
            shutil.copyfile(real, index)        # its stat cache: only changed files are hashed again
        env = {"GIT_INDEX_FILE": str(index)}
        _git(checkout, "add", "-A", env=env)
        return _out(_git(checkout, "write-tree", env=env))


def changed_files(checkout, old_tree, new_tree):
    """{path: Blob or None} of the files that differ from `old_tree` to `new_tree` (gitlinks left out)."""
    out = _git(checkout, "diff-tree", "-r", "-z", "--no-renames", old_tree, new_tree).stdout.decode("utf-8", "replace")
    parts = out.split("\0")
    files = {}
    for meta, path in zip(parts[0::2], parts[1::2]):
        if not meta.startswith(":"):
            continue
        _, new_mode, _, new_sha, status = meta[1:].split(" ")
        if new_mode == GITLINK:
            continue
        files[path] = None if status.startswith("D") else Blob(new_sha, new_mode)
    return files


def merge_with_dev(checkout, remote=REMOTE, branch=BRANCH):
    """A DevMerge of the working tree with `remote/branch` (fetch first). Raises DevMergeConflict on a conflict,
    DevMergeError when the merge can't be computed."""
    ref = f"{remote}/{branch}"
    r = _git(checkout, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False)
    if r.returncode != 0:
        raise DevMergeError(f"no {ref} in {checkout}")
    dev = _out(r)
    if _git(checkout, "merge-base", "--is-ancestor", dev, "HEAD", check=False).returncode == 0:
        return DevMerge(ref, dev)               # dev is already in the branch
    tree = working_tree(checkout)
    head = _out(_git(checkout, "rev-parse", "HEAD"))
    ours = _out(_git(checkout, "commit-tree", tree, "-p", head, "-m", "p4m: working tree", env=IDENTITY))
    r = _git(checkout, "merge-tree", "--write-tree", "--name-only", "--no-messages", "-z", ours, dev, check=False)
    lines = [l for l in r.stdout.decode("utf-8", "replace").split("\0") if l]   # -z: paths unquoted
    if r.returncode == 1:
        raise DevMergeConflict(sorted(set(lines[1:])))
    if r.returncode != 0 or not lines:
        raise DevMergeError(f"git merge-tree failed (git 2.38+ needed): {r.stderr.decode('utf-8', 'replace').strip()}")
    return DevMerge(ref, dev, changed_files(checkout, tree, lines[0]))


def read_blobs(checkout, shas):
    """{sha: bytes} for blob shas, read with one `git cat-file --batch`."""
    shas = list(dict.fromkeys(shas))
    if not shas:
        return {}
    out = _git(checkout, "cat-file", "--batch", input="".join(s + "\n" for s in shas).encode()).stdout
    blobs, pos = {}, 0
    for sha in shas:
        end = out.index(b"\n", pos)
        header = out[pos:end].decode().split()
        if len(header) != 3:
            raise DevMergeError(f"git cat-file: {sha} missing")
        size = int(header[2])
        blobs[sha] = out[end + 1:end + 1 + size]
        pos = end + 1 + size + 1
    return blobs


def prepare(checkout, remote=REMOTE, branch=BRANCH):
    """Fetch and merge for a test run: (DevMerge or None, [lines to print]). Raises DevMergeConflict."""
    ref, lines = f"{remote}/{branch}", []
    failed = fetch(checkout, remote, branch)
    if failed:
        lines.append(FETCH_FAILED_LINE.format(ref=ref, reason=failed.splitlines()[-1]))
    try:
        merge = merge_with_dev(checkout, remote, branch)
    except DevMergeError as e:
        return None, lines + [UNMERGED_LINE.format(reason=e)]
    note = " (already in the branch)" if not merge.files else f" ({len(merge.files)} file(s) differ from the checkout)"
    return merge, lines + [MERGED_LINE.format(ref=ref, commit=merge.short, stale=STALE if failed else "", note=note)]


def conflict_line(conflict, remote=REMOTE, branch=BRANCH):
    shown = conflict.paths[:5] + ([f"{len(conflict.paths) - 5} more"] if len(conflict.paths) > 5 else [])
    return CONFLICT_LINE.format(ref=f"{remote}/{branch}", paths=", ".join(shown))
