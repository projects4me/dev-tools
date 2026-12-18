"""search: a pattern over the run folder's git checkouts (git.py), each checkout in turn, within SEARCH_SECONDS.
Matches come from git; the context lines around them are read from the files. The reply is capped at MAX_MATCHES
matching lines and says when there were more."""

import time

from .files import read_lines
from .git import SearchError, TimedOut, git_grep, pathspecs
from .ranges import clip
from .root import TALOS_FILES

MAX_MATCHES = 200
MAX_CONTEXT = 10
SEARCH_SECONDS = 30             # one search, all checkouts together; then git is stopped
EXCLUDE_TALOS = f":(exclude){TALOS_FILES}"     # in a run folder that is itself a checkout


def search(root, pattern, fixed_strings=False, ignore_case=False, paths=None, context=0, grep=git_grep):
    """The reply text for a search."""
    if not isinstance(pattern, str) or not pattern:
        raise SearchError("pattern is required")
    if not isinstance(context, int) or isinstance(context, bool) or not 0 <= context <= MAX_CONTEXT:
        raise SearchError(f"context is a number of lines from 0 to {MAX_CONTEXT}")
    checkouts = root.checkouts()
    if not checkouts:
        return f"No git checkouts in the run folder ({root.folder}) to search."
    names = [name for name, _ in checkouts]
    specs = pathspecs(paths, names)
    flags = (["-F"] if fixed_strings else ["-P"]) + (["-i"] if ignore_case else []) + ["-e", pattern]
    matches, more, deadline = [], False, time.monotonic() + SEARCH_SECONDS
    for name, folder in checkouts:
        if name not in specs:
            continue
        spec = ["--", *specs[name], *([EXCLUDE_TALOS] if not name else [])]
        try:
            found, more = grep(folder, flags + spec, MAX_MATCHES - len(matches), _left(deadline))
        except TimedOut:
            raise SearchError(f"the search timed out after {SEARCH_SECONDS} s: narrow the pattern or the paths")
        matches += [(f"{name}/{file}" if name else file, folder / file, line, text) for file, line, text in found]
        if more:
            break
    return _reply(matches, more, context, [n or "." for n in names if n in specs])


def _left(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimedOut()
    return left


def _reply(matches, more, context, searched):
    files = {}
    for shown, path, line, text in matches:
        files.setdefault((shown, path), []).append((line, text))
    out = []
    for (shown, path), hits in files.items():
        out.append(shown)
        out += _lines(path, hits, context)
    where = ", ".join(searched)
    if not matches:
        return f"No matches in {where}."
    summary = (f"{len(matches)} matching line{'s' if len(matches) != 1 else ''} in {len(files)} "
               f"file{'s' if len(files) != 1 else ''} ({where})")
    if more:
        summary += (f"; only the first {MAX_MATCHES} are shown, there are more: narrow the pattern or give paths")
    return "\n".join([summary + ".", *out])


def _lines(path, hits, context):
    """A file's matching lines (`  12: text`) with `context` lines around them (`  13- text`), `  --` between
    chunks that don't touch."""
    if not context:
        return [f"{line:6}: {clip(text)}" for line, text in hits]
    try:
        lines, _ = read_lines(path, max(line for line, _ in hits) + context)
    except ValueError:
        return [f"{line:6}: {clip(text)}" for line, text in hits]
    wanted = {line for line, _ in hits}
    shown, out, last = set(), [], None
    for line, _ in hits:
        for number in range(max(1, line - context), min(len(lines), line + context) + 1):
            if number in shown:
                continue
            if last is not None and number > last + 1:
                out.append("    --")
            out.append(f"{number:6}{':' if number in wanted else '-'} {clip(lines[number - 1])}")
            shown.add(number)
            last = number
    return out
