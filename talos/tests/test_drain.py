"""Restart when idle: the job gate, the drain state machine `talos run` steps, and the status line."""

import sys
import tempfile
import threading
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import drain  # noqa: E402


class GateTest(unittest.TestCase):
    def test_counts_the_jobs_inside(self):
        gate = drain.Gate()
        with gate.job():
            with gate.job():
                self.assertEqual(gate.active, 2)
            self.assertEqual(gate.active, 1)
        self.assertEqual(gate.active, 0)

    def test_a_job_that_fails_still_leaves(self):
        gate = drain.Gate()
        with self.assertRaises(RuntimeError), gate.job():
            raise RuntimeError("boom")
        self.assertEqual(gate.active, 0)

    def test_a_drain_holds_new_jobs_until_resumed(self):
        gate, started = drain.Gate(), threading.Event()
        gate.drain()

        def work():
            with gate.job():
                started.set()
        t = threading.Thread(target=work, daemon=True)
        t.start()
        self.assertFalse(started.wait(0.2))
        self.assertEqual(gate.active, 0)
        gate.resume()
        self.assertTrue(started.wait(5))
        t.join(5)

    def test_a_running_job_finishes_during_a_drain(self):
        gate = drain.Gate()
        with gate.job():
            gate.drain()
            self.assertEqual(gate.active, 1)
        self.assertEqual(gate.active, 0)


class DrainerTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="talos-drain-"))
        self.gate, self.lines = drain.Gate(), []
        self.drainer = drain.Drainer(self.dir, self.gate, now=lambda: "2026-12-11T22:00:00+01:00",
                                     log=lambda text, agent=None: self.lines.append(text))

    def test_runs_until_asked(self):
        self.assertEqual(self.drainer.step(), drain.RUNNING)
        self.assertFalse(self.gate.draining)

    def test_drains_while_a_job_runs_then_restarts(self):
        drain.request(self.dir, update_runtime=True)
        with self.gate.job():
            self.assertEqual(self.drainer.step(), drain.DRAINING)
            self.assertTrue(self.gate.draining)
            self.assertEqual(drain.read_state(self.dir), {"since": "2026-12-11T22:00:00+01:00", "running": 1,
                                                          "update_runtime": True})
        self.assertEqual(self.drainer.step(), drain.RESTART)
        self.assertTrue(self.drainer.request["update_runtime"])
        self.assertTrue(self.gate.draining)         # nothing new starts while Talos shuts down
        self.assertIsNone(drain.read_request(self.dir))     # the next start doesn't drain again
        self.assertIsNone(drain.read_state(self.dir))

    def test_idle_restarts_at_once(self):
        drain.request(self.dir)
        self.assertEqual(self.drainer.step(), drain.RESTART)
        self.assertFalse(self.drainer.request["update_runtime"])

    def test_cancel_ends_the_drain(self):
        drain.request(self.dir)
        with self.gate.job():
            self.assertEqual(self.drainer.step(), drain.DRAINING)
            self.assertTrue(drain.cancel(self.dir))
            self.assertEqual(self.drainer.step(), drain.RUNNING)
        self.assertFalse(self.gate.draining)
        self.assertIsNone(drain.read_state(self.dir))
        self.assertIn("restart cancelled: dispatching resumes", self.lines)
        self.assertEqual(self.drainer.step(), drain.RUNNING)

    def test_a_gate_already_closed_still_starts_the_drain(self):
        drain.request(self.dir)
        self.gate.drain()
        with self.gate._cond:
            self.gate._active = 1
        self.assertEqual(self.drainer.step(), drain.DRAINING)
        self.assertEqual(drain.read_state(self.dir)["since"], "2026-12-11T22:00:00+01:00")

    def test_poll_keeps_running_when_the_request_is_unreadable(self):
        with mock.patch.object(self.drainer, "step", side_effect=ValueError("bad json")):
            self.assertEqual(self.drainer.poll(), drain.RUNNING)
        self.assertTrue(any("restart request check failed" in line for line in self.lines))

    def test_cancel_without_a_request(self):
        self.assertFalse(drain.cancel(self.dir))

    def test_a_request_from_before_the_start_is_dropped(self):
        drain.request(self.dir)
        (self.dir / drain.STATE_FILE).write_text("{}", encoding="utf-8")
        self.drainer.clear_stale()
        self.assertIsNone(drain.read_request(self.dir))
        self.assertIsNone(drain.read_state(self.dir))
        self.assertEqual(self.drainer.step(), drain.RUNNING)


class StatusLineTest(unittest.TestCase):
    def test_nothing_requested(self):
        self.assertIsNone(drain.status_line(None, None, True))

    def test_draining(self):
        line = drain.status_line({"update_runtime": True}, {"since": "22:00", "running": 2}, True)
        self.assertTrue(line.startswith("DRAINING (2 running)"))
        self.assertIn("after a runtime update", line)

    def test_requested_not_yet_seen(self):
        self.assertTrue(drain.status_line({"requested_at": "22:00"}, None, True).startswith("RESTART REQUESTED"))

    def test_requested_but_talos_not_running(self):
        self.assertIn("isn't running", drain.status_line({}, None, False))


class RestartCommandTest(unittest.TestCase):
    """`talos restart` and what `talos run` does once drained."""

    def setUp(self):
        import talos
        from unittest import mock
        self.talos, self.mock = talos, mock
        self.dir = Path(tempfile.mkdtemp(prefix="talos-restart-"))
        patch = mock.patch.object(talos, "STATE_DIR", self.dir)
        patch.start()
        self.addCleanup(patch.stop)

    def args(self, *argv):
        return self.talos.build_parser().parse_args(["restart", *argv])

    def test_refused_when_talos_is_not_running(self):
        from lib.config import TalosError
        with self.assertRaises(TalosError):
            self.talos.cmd_restart(self.args("--when-idle"))
        self.assertIsNone(drain.read_request(self.dir))

    def test_requests_while_talos_runs(self):
        import filelock
        with filelock.held(self.dir / self.talos.RUN_LOCK, wait_seconds=0), \
                self.mock.patch("builtins.print"):
            self.assertEqual(self.talos.cmd_restart(self.args("--when-idle", "--update-runtime")), 0)
        self.assertTrue(drain.read_request(self.dir)["update_runtime"])

    def test_update_runtime_needs_when_idle(self):
        from lib.config import TalosError
        with self.assertRaises(TalosError):
            self.talos.cmd_restart(self.args("--cancel", "--update-runtime"))

    def test_cancel(self):
        drain.request(self.dir)
        with self.mock.patch("builtins.print"):
            self.talos.cmd_restart(self.args("--cancel"))
        self.assertIsNone(drain.read_request(self.dir))

    def test_drained_updates_the_runtime_when_asked_and_exits_for_a_restart(self):
        update, logged = self.mock.Mock(), []
        self.assertEqual(drain.restart({"update_runtime": False}, update, log=logged.append), drain.RESTART_EXIT)
        update.assert_not_called()
        self.assertEqual(drain.restart({"update_runtime": True}, update, log=logged.append), drain.RESTART_EXIT)
        update.assert_called_once()
        update.side_effect = OSError("not a fast-forward")
        self.assertEqual(drain.restart({"update_runtime": True}, update, log=logged.append), drain.RESTART_EXIT)
        self.assertTrue(any("runtime update failed" in line for line in logged))

    def test_the_runtime_update_runs_the_installers_update(self):
        with self.mock.patch.object(self.talos.runtime_copy, "update") as update:
            self.talos._update_runtime()
        update.assert_called_once()

if __name__ == "__main__":
    unittest.main()
