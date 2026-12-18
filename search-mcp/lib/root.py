"""The run folder the server answers for, and the paths in it a tool may read.

A Talos run folder holds the issue's repo as a git worktree next to links to other checkouts (dev-tools links to the
runtime copy), plus the agent's own files. The searchable checkouts are the folder itself when it is a git checkout
and each top-level entry that is one (a `.git` folder or file), dot-named entries left out (`.dev-tools-runtime`
repeats `dev-tools`). A path may be read when it is inside the folder or inside one of those checkouts once links are
resolved, so a top-level link Talos made works and any other link out of the folder (or a `..`) is refused.
Talos' own `.agents/` folder is not read either.
"""

import os
from pathlib import Path

TALOS_FILES = ".agents"         # Talos' files for an agy run (agy_workspace): its rules, hooks, skills, memory


class PathRefused(ValueError):
    """A path the tools won't read: outside the run folder, or Talos' own files."""


class Root:
    def __init__(self, folder):
        self.folder = Path(os.path.abspath(folder))

    def checkouts(self):
        """(name, folder) of each git checkout to search, by name; "" is the run folder itself. A checkout two
        entries link to is listed once."""
        found, seen = [], set()
        entries = [("", self.folder)] + sorted(
            (e.name, e) for e in _entries(self.folder) if not e.name.startswith("."))
        for name, path in entries:
            real = os.path.realpath(path)
            if (path / ".git").exists() and real not in seen:
                seen.add(real)
                found.append((name, path))
        return found

    def resolve(self, path):
        """(the path as shown, relative to the run folder with '/', the absolute path to open) for a path the agent
        named, relative to the run folder or absolute. Raises PathRefused for a path it may not read."""
        text = str(path or "").strip()
        if not text:
            raise PathRefused("no path given")
        named = Path(text)
        if ".." in named.parts:
            raise PathRefused(f"{text}: '..' is not allowed; name the file from the run folder ({self.folder})")
        absolute = named if named.is_absolute() else self.folder / named
        real = Path(os.path.realpath(absolute))
        shown = self.shown(absolute, real)
        if shown is None:
            raise PathRefused(f"{text} is outside the run folder ({self.folder})")
        if shown.split("/")[0] == TALOS_FILES:
            raise PathRefused(f"{text}: {TALOS_FILES}/ holds Talos' own files for the run, not code to read")
        return shown, absolute

    def shown(self, absolute, real):
        """How a path is shown (relative to the run folder), or None when it is outside the folder and its
        checkouts."""
        lexical = _inside(Path(os.path.normpath(absolute)), self.folder)
        if lexical is not None and _inside(real, Path(os.path.realpath(self.folder))) is not None:
            return lexical
        for name, checkout in self.checkouts():
            rel = _inside(real, Path(os.path.realpath(checkout)))
            if rel is not None:
                return "/".join(p for p in (name, rel) if p and p != ".") or "."
        return None


def _entries(folder):
    try:
        return [e for e in folder.iterdir() if e.is_dir()]
    except OSError:
        return []


def _inside(path, folder):
    """`path` relative to `folder` with '/', or None when it isn't inside it."""
    try:
        return path.relative_to(folder).as_posix()
    except ValueError:
        return None
