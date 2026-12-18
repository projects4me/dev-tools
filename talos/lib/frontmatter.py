"""A Markdown file's YAML frontmatter, as Claude's rules and agents write it: the block, its top-level keys and
unquoted values."""

import re

from .config import TalosError

FRONTMATTER = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?", re.S)


def unquote(value):
    value = value.strip()
    return value[1:-1] if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'" else value


def keys(block, where):
    """The top-level keys of a frontmatter block: `key: value` (unquoted) or a `- item` block list. A folded or
    literal block scalar (`>`, `|`) is refused, `where` naming the file: it would be written as the bare `>`."""
    found_keys, listing = {}, None
    for line in block.splitlines():
        item = re.match(r"^\s*-\s*(.+?)\s*$", line)
        if listing and item:
            found_keys[listing].append(unquote(item.group(1)))
            continue
        found = re.match(r"^([A-Za-z]\w*):\s*(.*?)\s*$", line)
        listing = None
        if not found:
            continue
        key, value = found.groups()
        if value[:1] in (">", "|"):
            raise TalosError(f"{where}: `{key}` is a YAML block scalar ({value}); write it on one line")
        if value:
            found_keys[key] = unquote(value)
        else:
            found_keys[key], listing = [], key
    return found_keys
