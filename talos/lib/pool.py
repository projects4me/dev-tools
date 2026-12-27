"""What lets runs overlap: the queue order, the concurrency caps and the test-slot leases.

Pure scheduling, no tracker or Claude: the dispatcher decides what a job is, this decides when it may start.
"""

import itertools
import json
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

PRIORITY_RANK = {"blocker": 0, "critical": 1, "high": 2, "medium": 3, "low": 4}
DEFAULT_PRIORITY = PRIORITY_RANK["medium"]


def order_key(resumption, priority):
    """Sort key of a queued issue: resumptions (feedback, pending, in_review...) before new work, then the issue's
    priority; the queue's own sequence number makes the rest first in, first out."""
    return (0 if resumption else 1, PRIORITY_RANK.get((priority or "").lower(), DEFAULT_PRIORITY))


class RunQueue:
    """A blocking priority queue. get() returns the front items first (put back after a usage limit), then the lowest
    key, ties in the order they were put. A key of None is worked out when the item is taken: get(rank) asks
    `rank(item)` for it, so a priority that changed while the item waited is respected."""

    def __init__(self):
        self._entries = []          # (front, key, seq, item)
        self._seq = itertools.count()
        self._cond = threading.Condition()

    def put(self, key, item, front=False):
        with self._cond:
            self._entries.append((0 if front else 1, key, next(self._seq), item))
            self._cond.notify()

    def get(self, rank=None, timeout=None):
        """The next item; None when `timeout` seconds pass with nothing queued."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            with self._cond:
                while not self._entries:
                    left = None if deadline is None else deadline - time.monotonic()
                    if left is not None and left <= 0:
                        return None
                    self._cond.wait(left)
                entries = list(self._entries)
            seq = self._first(entries, rank)
            with self._cond:        # another worker may have taken it while the keys were being read
                for entry in self._entries:
                    if entry[2] == seq:
                        self._entries.remove(entry)
                        return entry[3]

    @staticmethod
    def _first(entries, rank):
        """The sequence number of the entry to take. `rank` (a tracker call) runs outside the lock, and only for
        entries that wait for it: front items keep their put order."""
        def sort_key(entry):
            front, key, seq, item = entry
            if key is None:
                key = (0,) if front == 0 else (float("inf"),) if rank is None else rank(item)
            return front, key, seq
        return min(entries, key=sort_key)[2]


@dataclass(frozen=True)
class Limits:
    """An agent's scheduling limits (agent.json; live, see live_limits.py)."""
    max_parallel: int = 1                                   # runs at once, and worker threads
    by_repo: dict = field(default_factory=dict)             # repo -> runs at once
    by_model: dict = field(default_factory=dict)            # model -> runs at once
    test_slots: int = 0                                     # slots leased among the runs (0 = max_parallel)

    def slots(self):
        """The test slots to lease: none for a single worker, which keeps the shared pr4m_test (adt-4159)."""
        return (self.test_slots or self.max_parallel) if self.max_parallel > 1 else 0


@dataclass(frozen=True)
class Lease:
    """What one running job holds: its issue, repo, model and test slot."""
    issue: int
    repo: str
    model: str
    slot: int


class Gate:
    """Admission to a run: per-repo and per-model caps, and a free test slot (1..slots), leased until released.

    acquire() blocks until all three allow the run. A cap of 0 or less, or a repo/model without one, is no cap.
    Slots are only leased when `slots` > 0, and, when `slot_repos` is given, only to runs in those repos: the others
    pass the caps without one (slot 0). With `max_runs` > 0 at most that many leases are out at once.

    set_limits() changes the caps while runs are in flight: a raised cap admits the waiting runs at once, a lowered
    one only holds new runs until the leases are under it (a lease out is never taken back)."""

    def __init__(self, slots=0, by_repo=None, by_model=None, on_change=None, slot_repos=None, max_runs=0):
        self.slots = slots
        self.slot_repos = slot_repos
        self.on_change = on_change      # called with the leases after every change, under the gate's lock
        self.by_repo = by_repo or {}
        self.by_model = by_model or {}
        self.max_runs = max_runs
        self._leases = []
        self._cond = threading.Condition()

    def set_limits(self, limits):
        """Take the caps of a pool.Limits from now on."""
        with self._cond:
            self.slots, self.max_runs = limits.slots(), limits.max_parallel
            self.by_repo, self.by_model = dict(limits.by_repo), dict(limits.by_model)
            self._cond.notify_all()

    def _count(self, field, value):
        return sum(1 for lease in self._leases if getattr(lease, field) == value)

    def _free_slot(self):
        taken = {lease.slot for lease in self._leases}
        return next((k for k in range(1, self.slots + 1) if k not in taken), None)

    def _admit(self, repo, model):
        """The slot to lease (0 when slots are off), or None when something is full."""
        if 0 < self.max_runs <= len(self._leases):
            return None
        for field, value, caps in (("repo", repo, self.by_repo), ("model", model, self.by_model)):
            cap = caps.get(value)
            if cap and cap > 0 and self._count(field, value) >= cap:
                return None
        if self.slots <= 0 or (self.slot_repos is not None and repo not in self.slot_repos):
            return 0
        return self._free_slot()

    def acquire(self, issue, repo, model):
        repo = repo or ""
        with self._cond:
            while (slot := self._admit(repo, model)) is None:
                self._cond.wait()
            lease = Lease(issue, repo, model, slot)
            self._leases.append(lease)
            self._changed()
            return lease

    def held(self):
        """The leases out now."""
        with self._cond:
            return list(self._leases)

    def release(self, lease):
        with self._cond:
            if lease in self._leases:
                self._leases.remove(lease)
                self._changed()
            self._cond.notify_all()

    def _changed(self):
        if self.on_change:
            self.on_change(list(self._leases))

    def in_flight(self):
        with self._cond:
            return list(self._leases)


IDLE_CHECK_SECONDS = 30     # how often an idle worker thread checks whether it is one too many


class Workers:
    """Worker threads whose number follows a live limit: resize(n) starts threads until n run; a thread with nothing
    to do calls retire() and exits when it returns True, so a lower limit never stops a thread at work."""

    def __init__(self, name, target):
        self.name, self.target = name, target
        self._count = 0         # threads running target
        self._wanted = 0
        self._numbers = itertools.count(1)
        self._lock = threading.Lock()

    def resize(self, wanted):
        with self._lock:
            self._wanted = wanted
            new = max(0, wanted - self._count)
            self._count += new
            names = [f"{self.name}-{next(self._numbers)}" for _ in range(new)]
        for i, name in enumerate(names):
            try:
                threading.Thread(target=self.target, name=name, daemon=True).start()
            except RuntimeError:    # can't start new thread: count out the ones that never ran
                with self._lock:
                    self._count -= len(names) - i
                raise

    def retire(self):
        """True when the calling thread is one too many: it is counted out and must return."""
        with self._lock:
            if self._count > self._wanted:
                self._count -= 1
                return True
            return False

    def count(self):
        with self._lock:
            return self._count


class LeaseFile:
    """The leases in flight, written for `talos status` (another process) to read."""

    def __init__(self, path):
        self.path = Path(path)

    def write(self, leases):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        rows = [{"issue": l.issue, "repo": l.repo, "model": l.model, "slot": l.slot} for l in leases]
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(rows), encoding="utf-8")
        tmp.replace(self.path)

    def read(self):
        try:
            return {row["issue"]: row for row in json.loads(self.path.read_text(encoding="utf-8"))}
        except (OSError, ValueError, KeyError):
            return {}
