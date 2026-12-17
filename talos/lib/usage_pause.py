"""The usage-limit pauses shared by an agent's worker threads: one per engine (a Claude limit says nothing about
agy's), and one pause however many workers hit the same limit."""

import threading
from datetime import datetime, timedelta

from . import policy

CHECK_SECONDS = 30      # how often a waiting worker looks at the clock again


def _now():
    return datetime.now().astimezone()


class UsagePause:
    """Owns the limit streak, the pause deadline and the backoff, behind one lock.

    Workers that hit the limit together get one pause (the first to report it); the others see it already running.
    The wait is interruptible: stop() releases every waiting worker at once."""

    def __init__(self, now=_now):
        self._now = now
        self._lock = threading.Lock()
        self._stopped = threading.Event()
        self._until = None      # datetime: no dispatching until then
        self._streak = 0        # consecutive limits without a successful run in between

    @property
    def until(self):
        with self._lock:
            return self._until

    @property
    def active(self):
        """True while the pause holds (its deadline is still ahead)."""
        with self._lock:
            return self._until is not None and self._until > self._now()

    @property
    def stopped(self):
        return self._stopped.is_set()

    def hit(self, reset_at):
        """A run hit the limit. The new deadline (a datetime) when this call started the pause, None when one is
        already running (another worker reported the same limit)."""
        with self._lock:
            now = self._now()
            if self._until is not None and self._until > now:
                later = now + timedelta(seconds=policy.limit_pause_seconds(reset_at, self._streak, now))
                self._until = max(self._until, later)       # a later reset extends the pause, still one comment
                return None
            self._streak += 1
            self._until = now + timedelta(seconds=policy.limit_pause_seconds(reset_at, self._streak, now))
            return self._until

    def succeeded(self):
        """A run finished without hitting the limit: the backoff starts over."""
        with self._lock:
            self._streak = 0

    def wait(self):
        """Block while paused. True when this call saw the pause end (one waiter gets it), False when there was
        nothing to wait for or stop() interrupted it."""
        while not self._stopped.is_set():
            with self._lock:
                if self._until is None:
                    return False
                remaining = (self._until - self._now()).total_seconds()
                if remaining <= 0:
                    self._until = None
                    return True
            self._stopped.wait(min(remaining, CHECK_SECONDS))
        return False

    def stop(self):
        self._stopped.set()


class UsagePauses:
    """An agent's usage-limit pause per engine, and which engine the next run goes to: its own, or while that one is
    paused its fallback engine when that one isn't."""

    def __init__(self, now=_now):
        self._now = now
        self._pauses = {}
        self._stopped = False
        self._lock = threading.Lock()

    def of(self, engine):
        """The engine's pause (made the first time it is asked for)."""
        with self._lock:
            if engine not in self._pauses:
                self._pauses[engine] = UsagePause(self._now)
                if self._stopped:
                    self._pauses[engine].stop()
            return self._pauses[engine]

    def pick(self, engine, fallback=""):
        """The engine to dispatch on: `engine`, or `fallback` while only `engine` is paused."""
        if fallback and self.of(engine).active and not self.of(fallback).active:
            return fallback
        return engine

    def wait(self, engine, fallback=""):
        """Block until an engine the next run can use is free: `engine`, or `fallback` when there is one (whichever
        pause ends first). True when this call saw a pause end, False when there was none or stop() interrupted."""
        names = [n for n in (engine, fallback) if n]
        paused = [self.of(n) for n in names if self.of(n).active]
        if len(paused) < len(names):
            return False
        ends = [(p.until, i) for i, p in enumerate(paused) if p.until is not None]
        return paused[min(ends)[1]].wait() if ends else False

    def stop(self):
        with self._lock:
            self._stopped = True
            for pause in self._pauses.values():
                pause.stop()

    @property
    def stopped(self):
        return self._stopped
