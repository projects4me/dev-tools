"""A setting read again from its config files whenever one of them changes, so editing agent.json or agent.local.json
needs no restart of `talos run`.

A file that can't be read or holds an invalid value keeps the last good value (logged once per change), so a
half-saved edit never takes effect half-way."""

import threading

from .config import TalosError, log


def stamp(files):
    """The files' modification times and sizes (None for a missing one): any change means read again. The size
    catches two saves within one timestamp tick."""
    stamps = []
    for path in files:
        try:
            st = path.stat()
            stamps.append((st.st_mtime_ns, st.st_size))
        except OSError:
            stamps.append(None)
    return tuple(stamps)


class LiveValue:
    """live() -> the value as the config files say now.

    read() returns the value from the files or raises TalosError; changes(old, new) gives the log lines for a new
    value (one per setting that changed); unchanged(old, error) the line for a read that failed."""

    def __init__(self, name, initial, files, read, changes, unchanged, log=log):
        self.name, self.files, self.read, self.log = name, list(files), read, log
        self.changes, self.unchanged = changes, unchanged
        self._value = initial
        self._stamp = stamp(self.files)
        self._lock = threading.Lock()

    def __call__(self):
        now = stamp(self.files)
        if now == self._stamp:
            return self._value
        with self._lock:
            if now != self._stamp:
                try:
                    value = self.read()
                except TalosError as e:
                    self.log(self.unchanged(self._value, e), self.name)
                else:
                    for line in self.changes(self._value, value):
                        self.log(line, self.name)
                    self._value = value
                self._stamp = now   # after the value, so the lock-free check never sees a new stamp with an old
                                    # value; an invalid file is reported once, not on every read
            return self._value
