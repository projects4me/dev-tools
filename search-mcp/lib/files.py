"""Reading a text file's lines as git counts them, never more of it than a reply can use.

Lines end at "\\n" only (git grep's line numbers; str.splitlines would also split at form feeds, U+2028 and the
like), with a "\\r" before it dropped. Only regular files are read (a FIFO would block). A line longer than
LINE_BYTES keeps its first LINE_BYTES and the rest is skipped unread into memory. Past the lines asked for, the file is
read on only to count its lines, at most COUNT_BYTES of it."""

BINARY_PROBE = 8192
LINE_BYTES = 16_384         # bytes of one line kept (the reply shows fewer characters, see ranges.clip)
COUNT_BYTES = 32 * 1024 * 1024
CHUNK = 1024 * 1024


def read_lines(path, upto=None):
    """(the file's lines 1..`upto`, all of them when None, without line ends; the number of lines in the file, None
    when it is too large to count). Raises ValueError for a folder, a missing, binary or unreadable file, or anything
    that isn't a regular file."""
    if path.is_dir():
        raise ValueError("is a folder")
    if not path.exists():
        raise ValueError("no such file")
    if not path.is_file():
        raise ValueError("is not a regular file")
    try:
        with open(path, "rb") as f:
            if b"\0" in f.read(BINARY_PROBE):
                raise ValueError("is a binary file")
            f.seek(0)
            lines = []
            while upto is None or len(lines) < upto:
                line = _next_line(f)
                if line is None:
                    return lines, len(lines)
                lines.append(line.decode("utf-8", "replace"))
            return lines, _count_rest(f, len(lines))
    except OSError as e:
        raise ValueError(f"can't be read ({e.strerror or e})")


def _next_line(f):
    """The next line's bytes (at most LINE_BYTES, without its end), or None at the end of the file."""
    line = f.readline(LINE_BYTES)
    if not line:
        return None
    if not line.endswith(b"\n"):
        rest = line
        while rest and not rest.endswith(b"\n"):       # skip the rest of a long line
            rest = f.readline(LINE_BYTES)
        return line.rstrip(b"\r")
    return line[:-1].rstrip(b"\r")


def _count_rest(f, counted):
    """`counted` plus the lines left in the file, or None when more than COUNT_BYTES are left."""
    read, ends, last = 0, 0, b""
    while read < COUNT_BYTES:
        chunk = f.read(CHUNK)
        if not chunk:
            return counted + ends + (1 if last and not last.endswith(b"\n") else 0)
        read, ends, last = read + len(chunk), ends + chunk.count(b"\n"), chunk
    return counted + ends + (1 if last and not last.endswith(b"\n") else 0) if not f.read(1) else None
