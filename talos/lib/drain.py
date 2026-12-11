"""Restart when idle: `talos restart --when-idle` asks the running `talos run` to drain, then restart.

The request is a file in the state folder (the CLI is a separate process). `talos run` checks it every POLL_SECONDS:
once it sees one, every worker (issues, workflow steps, idea turns, events, orchestrator sweeps) starts no new job,
the jobs already running finish (an issue run includes its ship session and PR hand-off), and when none is left
Talos exits with RESTART_EXIT for the service manager to start it again with the new code and settings. Removing
the request (`talos restart --cancel`) before that ends the drain and the held jobs start.

Jobs held by a drain are not lost: each worker picks its work up again on start (assigned issues, pending steps,
unanswered ideas, queued events)."""

import json
import threading
from contextlib import contextmanager
from datetime import datetime

from .config import log as _log

RESTART_EXIT = 75       # EX_TEMPFAIL: non-zero, so systemd's Restart=on-failure starts Talos again
POLL_SECONDS = 5        # how often `talos run` looks for a request
REQUEST_FILE = "restart-request.json"   # written by `talos restart --when-idle`, removed by --cancel
STATE_FILE = "drain.json"               # written by `talos run` while it drains, for `talos status`

RUNNING, DRAINING, RESTART = "running", "draining", "restart"


def _now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


class Gate:
    """Every worker runs a job inside job(): while draining a new job waits there (the worker keeps it), and the
    count of jobs inside tells when Talos is idle."""

    def __init__(self):
        self._cond = threading.Condition()
        self._draining = False
        self._active = 0

    @contextmanager
    def job(self):
        with self._cond:
            while self._draining:
                self._cond.wait()
            self._active += 1
        try:
            yield
        finally:
            with self._cond:
                self._active -= 1
                self._cond.notify_all()

    def drain(self):
        with self._cond:
            self._draining = True

    def resume(self):
        with self._cond:
            self._draining = False
            self._cond.notify_all()

    @property
    def draining(self):
        with self._cond:
            return self._draining

    @property
    def active(self):
        with self._cond:
            return self._active


GATE = Gate()       # the one gate of this process; every worker runs its jobs through it


def _read(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else {}


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    tmp.replace(path)


def request(state_dir, update_runtime=False, now=_now):
    """Ask the running Talos to drain and restart (after `p4m runtime update` when update_runtime)."""
    _write(state_dir / REQUEST_FILE, {"requested_at": now(), "update_runtime": bool(update_runtime)})


def cancel(state_dir):
    """Withdraw the request; False when there was none."""
    try:
        (state_dir / REQUEST_FILE).unlink()
    except FileNotFoundError:
        return False
    return True


def read_request(state_dir):
    """The pending request (requested_at, update_runtime), or None."""
    return _read(state_dir / REQUEST_FILE)


def read_state(state_dir):
    """What the draining Talos last wrote (since, running), or None when it isn't draining."""
    return _read(state_dir / STATE_FILE)


class Drainer:
    """The drain state machine that `talos run`'s main loop steps: RUNNING -> DRAINING when a request appears,
    DRAINING -> RUNNING when it is withdrawn, DRAINING -> RESTART when no job is left."""

    def __init__(self, state_dir, gate=GATE, now=_now, log=_log):
        self.state_dir, self.gate, self.now, self.log = state_dir, gate, now, log
        self.request = None         # the request being acted on (while draining and at RESTART)
        self._since = None          # when the drain started

    def clear_stale(self):
        """At start: a request left from before (Talos stopped while draining, or asked while it wasn't running)
        is not for this run."""
        if cancel(self.state_dir):
            self.log("restart request from before this start dropped")
        (self.state_dir / STATE_FILE).unlink(missing_ok=True)

    def poll(self):
        """step() for the main loop: an unreadable request never stops Talos."""
        try:
            return self.step()
        except Exception as e:          # noqa: BLE001
            self.log(f"restart request check failed: {e}")
            return RUNNING

    def step(self):
        """Look at the request and the running jobs once; returns RUNNING, DRAINING or RESTART. At RESTART the
        request is withdrawn on purpose: the restart follows at once, and a request left over would only be dropped
        by clear_stale() at the next start."""
        req = read_request(self.state_dir)
        if req is None:
            if self.request is not None:
                self.gate.resume()
                (self.state_dir / STATE_FILE).unlink(missing_ok=True)
                self.request = None
                self.log("restart cancelled: dispatching resumes")
            return RUNNING
        if self.request is None:       # this drain starts (keyed on the request, not the gate's state)
            self.gate.drain()
            self.request = req
            self._since = self.now()
            self.log(f"restart when idle requested: draining, {self.gate.active} job(s) running; no new ones start")
        active = self.gate.active
        if active == 0:     # the gate stays closed: nothing new starts while Talos shuts down
            cancel(self.state_dir)
            (self.state_dir / STATE_FILE).unlink(missing_ok=True)
            self.log("drained: no job running")
            return RESTART
        _write(self.state_dir / STATE_FILE, {"since": self._since, "running": active,
                                              "update_runtime": bool(self.request.get("update_runtime"))})
        return DRAINING


def restart(request, update_runtime, log=_log):
    """Drained: run update_runtime() (`p4m runtime update`) when the request asked for it, then the exit code that
    has the service manager start Talos again. A failed update is logged and Talos restarts on the current copy."""
    if request.get("update_runtime"):
        try:
            update_runtime()
        except Exception as e:          # noqa: BLE001  (a failed update never blocks the restart)
            log(f"runtime update failed, restarting on the current copy: {e}")
    log(f"restarting: exit {RESTART_EXIT} (a service with Restart=on-failure starts Talos again; "
        f"started by hand, run `talos run` again)")
    return RESTART_EXIT


def status_line(req, state, running):
    """`talos status`'s drain line, or None. running: whether a `talos run` holds its lock."""
    if req is None:
        return None
    after = " after a runtime update" if req.get("update_runtime") else ""
    if not running:
        return "RESTART REQUESTED  but talos run isn't running (dropped when it starts)"
    if state is None:
        return f"RESTART REQUESTED{after}  at {req.get('requested_at') or '?'}: talos run picks it up within " \
               f"{POLL_SECONDS}s"
    return f"DRAINING ({state.get('running')} running)  since {state.get('since') or '?'}: restarts{after} when idle"
