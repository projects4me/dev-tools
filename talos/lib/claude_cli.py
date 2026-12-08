"""The Claude Code CLI a long-running Talos launches, found again once the binary found at startup is gone.

Talos finds the CLI when it starts (config.claude_bin: claudeBin, PATH, the newest VS Code extension binary). A VS Code
extension update removes the folder of the binary found there, and every launch would then fail until a restart.
Launch sites name the binary with `os.fspath(claude)`, so a plain path string works the same in tests and one-offs.
"""

import os
import threading

from .config import TalosError, claude_bin, log


class ClaudeCli:
    """`os.fspath()` gives the binary to launch now. A configured claudeBin is pinned (never replaced); a found one
    that is gone is found again, remembered and logged once. When nothing is found the gone path is kept, so the
    launch fails and the run is closed as for any vanished binary."""

    def __init__(self, configured=None, find=claude_bin):
        self._find = find
        self._path = find(configured)
        self._pinned = bool(configured)
        self._lock = threading.Lock()

    def __fspath__(self):
        path = self._path
        if self._pinned or os.path.exists(path):
            return path
        with self._lock:
            if self._path != path or os.path.exists(self._path):   # another launch found it meanwhile
                return self._path
            try:
                found = self._find()
            except TalosError:
                return path
            self._path = found
        log(f"claude binary {path} is gone: using {found}")
        return found

    def __repr__(self):
        return f"ClaudeCli({self._path!r})"
