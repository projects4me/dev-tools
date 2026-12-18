"""`git grep` in one checkout: the agent's path globs as git pathspecs, and the run of git itself (tracked and untracked
files, not what git ignores, no binaries), stopped at a match limit or a time limit with every process it started."""

import threading

from . import process

ERROR_BYTES = 4096              # of git's stderr kept for the error message
NO_PCRE = "USE_LIBPCRE"         # git's error when it was built without Perl regexes
GIT = ["git"]


class SearchError(ValueError):
    """git grep refused the search (a bad pattern or glob, git missing); the message says why."""


class TimedOut(SearchError):
    """git grep ran out of time and was stopped."""


def pathspecs(globs, names):
    """{checkout name: its git pathspecs, [] for all of it} for the agent's globs (relative to the run folder). A
    glob whose first part names a checkout limits it to that checkout; a glob without '/' matches a file name in
    any folder; any other glob applies inside every checkout. Checkouts no glob applies to are left out."""
    if not globs:
        return {name: [] for name in names}
    specs = {}
    for glob in globs:
        if not isinstance(glob, str) or not glob.strip():
            raise SearchError("paths must be a list of globs (strings)")
        glob = glob.strip().replace("\\", "/").removeprefix("./")
        if glob.startswith("/") or ".." in glob.split("/"):
            raise SearchError(f"{glob}: a path glob is relative to the run folder, without '..'")
        first, _, rest = glob.partition("/")
        if first in names and first:
            specs.setdefault(first, []).append(f":(glob){rest or '**'}")
            continue
        spec = f":(glob){glob if '/' in glob else '**/' + glob}"
        for name in names:
            specs.setdefault(name, []).append(spec)
    return specs


def git_grep(checkout, args, limit, timeout):
    """(the matches as (file, line number, text), whether there were more than `limit`) of `git grep -n -z` with
    `args` in `checkout`. Stops git once it has found more than `limit`, or after `timeout` seconds (TimedOut).
    Raises SearchError when git fails. On a git built without Perl regexes a leading `-P` becomes `-E` (POSIX
    extended ones)."""
    try:
        return _run(checkout, args, limit, timeout)
    except SearchError as e:
        if NO_PCRE not in str(e) or args[:1] != ["-P"]:
            raise
    return _run(checkout, ["-E", *args[1:]], limit, timeout)


def _run(checkout, args, limit, timeout):
    try:
        proc = process.start([*GIT, "-C", str(checkout), "grep", "-n", "-z", "-I", "--untracked", "--no-color", *args])
    except OSError as e:
        raise SearchError(f"git could not be started: {e}")
    errors, expired = [], []
    reader = threading.Thread(target=_tail, args=(proc.stderr, errors), daemon=True)
    reader.start()
    timer = threading.Timer(max(timeout, 0), lambda: (expired.append(True), process.stop(proc)))
    timer.start()
    found, more = [], False
    try:
        for raw in proc.stdout:
            parts = raw.rstrip(b"\r\n").split(b"\0", 2)
            if len(parts) != 3 or not parts[1].isdigit():
                continue
            if len(found) == limit:
                more = True
                process.stop(proc)
                break
            found.append((parts[0].decode("utf-8", "replace"), int(parts[1]), parts[2].decode("utf-8", "replace")))
    finally:
        timer.cancel()
        proc.stdout.close()
        code = proc.wait()
        reader.join(5)
    if more:
        return found, more
    if expired and code not in (0, 1):
        raise TimedOut(f"git grep was stopped after {timeout:.0f} s")
    if code not in (0, 1):
        error = b"".join(errors).decode("utf-8", "replace").strip()
        raise SearchError(error.splitlines()[-1] if error else f"git grep failed (exit {code})")
    return found, more


def _tail(stream, kept):
    """Read `stream` to its end, keeping its last ERROR_BYTES in `kept`."""
    with stream:
        for chunk in iter(lambda: stream.read(ERROR_BYTES), b""):
            kept[:] = [b"".join(kept + [chunk])[-ERROR_BYTES:]]
