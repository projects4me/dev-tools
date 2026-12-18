"""read_ranges: several files, or several ranges of one, line-numbered in one reply. The reply is capped in lines and
characters; a cut says where it stopped, so the agent can ask for the rest. A file that can't be read gets its own
error line and the others are still read."""

from .files import read_lines
from .root import PathRefused

MAX_FILES = 20
MAX_LINES = 2000            # lines in one reply, all files together
MAX_CHARS = 120_000         # characters in one reply
MAX_LINE = 2000             # characters of one line shown


def clip(text):
    return text if len(text) <= MAX_LINE else text[:MAX_LINE] + f" [... line cut at {MAX_LINE} characters]"


def requests(files):
    """The (path, start, end) to read from the tool's `files` argument; end None = to the end of the file. Raises
    ValueError for a malformed argument."""
    if not isinstance(files, list) or not files:
        raise ValueError("files must be a non-empty list of {path, start, end}")
    if len(files) > MAX_FILES:
        raise ValueError(f"at most {MAX_FILES} files in one call, got {len(files)}")
    out = []
    for item in files:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            raise ValueError("each entry of files needs a path (a string)")
        start, end = item.get("start", 1), item.get("end")
        if not _line_number(start) or (end is not None and not _line_number(end)):
            raise ValueError(f"{item['path']}: start and end are line numbers from 1")
        if end is not None and end < start:
            raise ValueError(f"{item['path']}: end {end} is before start {start}")
        out.append((item["path"], start, end))
    return out


def _line_number(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def read_ranges(root, files):
    """The reply text for the tool's `files` argument."""
    parts, lines_left, chars_left = [], MAX_LINES, MAX_CHARS
    wanted = requests(files)
    for index, (path, start, end) in enumerate(wanted):
        try:
            shown, absolute = root.resolve(path)
        except PathRefused as e:
            parts.append(f"==> refused: {e} <==")
            continue
        upto = start + lines_left - 1 if end is None else min(end, start + lines_left - 1)
        try:
            lines, total = read_lines(absolute, upto)
        except ValueError as e:
            parts.append(f"==> {shown}: {e} <==")
            continue
        if start > len(lines):
            parts.append(f"==> {shown}: starts at line {start}, but the file has {len(lines)} lines <==")
            continue
        last = len(lines) if end is None else min(end, len(lines))
        body, cut_at = [], None
        for number in range(start, last + 1):
            line = f"{number:6}\t{clip(lines[number - 1])}"
            if lines_left == 0 or len(line) + 1 > chars_left:
                cut_at = number
                break
            body.append(line)
            lines_left, chars_left = lines_left - 1, chars_left - len(line) - 1
        if cut_at is None and lines_left == 0 and (end is None or end > last) and (total is None or total > last):
            cut_at = last + 1           # more lines were asked for than the reply could take
        shown_last = cut_at - 1 if cut_at else last
        if body:
            size = f"of {total}" if total is not None else "of a file too large to count"
            parts.append(f"==> {shown}, lines {start}-{shown_last} {size} <==")
            parts += body
        if cut_at:
            rest = [p for p, _, _ in wanted[index + 1:]]
            parts.append(f"[cut: the reply limit ({MAX_LINES} lines, {MAX_CHARS} characters) was reached at line "
                         f"{cut_at} of {shown}"
                         + (f"; not read: {', '.join(rest)}" if rest else "") + ". Ask for the rest in another call.]")
            break
    return "\n".join(parts)
