"""Queue order, concurrency caps and slot leases."""

import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import pool  # noqa: E402


class OrderTest(unittest.TestCase):
    def test_resumptions_first_then_priority_then_fifo(self):
        q = pool.RunQueue()
        q.put(pool.order_key(False, "high"), "new-high")
        q.put(pool.order_key(False, "low"), "new-low")
        q.put(pool.order_key(True, "low"), "resume-low")
        q.put(pool.order_key(False, "high"), "new-high-later")
        q.put(pool.order_key(True, "blocker"), "resume-blocker")
        q.put(pool.order_key(False, None), "new-unknown")
        self.assertEqual([q.get() for _ in range(6)],
                         ["resume-blocker", "resume-low", "new-high", "new-high-later", "new-unknown", "new-low"])

    def test_front_items_come_first_and_none_keys_are_ranked_at_get(self):
        q = pool.RunQueue()
        q.put(None, "a")
        q.put(None, "b")
        q.put(None, "limited", front=True)
        ranks = {"a": (1, 4), "b": (1, 0)}
        self.assertEqual([q.get(ranks.get) for _ in range(3)], ["limited", "b", "a"])

    def test_get_waits_for_a_put(self):
        q, got = pool.RunQueue(), []
        t = threading.Thread(target=lambda: got.append(q.get()))
        t.start()
        q.put((1, 1), "x")
        t.join(2)
        self.assertEqual(got, ["x"])


class GateTest(unittest.TestCase):
    def test_leases_distinct_slots_and_reuses_a_released_one(self):
        gate = pool.Gate(slots=2)
        a, b = gate.acquire(1, "gaia", "sonnet"), gate.acquire(2, "gaia", "sonnet")
        self.assertEqual({a.slot, b.slot}, {1, 2})
        gate.release(a)
        self.assertEqual(gate.acquire(3, "gaia", "sonnet").slot, a.slot)

    def test_slots_only_for_the_slot_repos(self):
        gate = pool.Gate(slots=1, slot_repos={"gaia"})
        self.assertEqual(gate.acquire(1, "prometheus", "sonnet").slot, 0)
        self.assertEqual(gate.acquire(2, "gaia", "sonnet").slot, 1)

    def test_no_slots_means_slot_zero(self):
        self.assertEqual(pool.Gate().acquire(1, "gaia", "sonnet").slot, 0)

    def blocked(self, gate, issue, repo, model):
        """Whether acquire waits: try it on a thread, free nothing, and see if it returned."""
        got = []
        t = threading.Thread(target=lambda: got.append(gate.acquire(issue, repo, model)), daemon=True)
        t.start()
        t.join(0.3)
        return not got, t, got

    def test_waits_for_a_free_slot(self):
        gate = pool.Gate(slots=1)
        first = gate.acquire(1, "gaia", "sonnet")
        waiting, t, got = self.blocked(gate, 2, "gaia", "sonnet")
        self.assertTrue(waiting)
        gate.release(first)
        t.join(2)
        self.assertEqual(got[0].slot, 1)

    def test_repo_cap(self):
        gate = pool.Gate(slots=3, by_repo={"gaia": 1})
        gate.acquire(1, "gaia", "sonnet")
        self.assertTrue(self.blocked(gate, 2, "gaia", "sonnet")[0])
        self.assertFalse(self.blocked(gate, 3, "prometheus", "sonnet")[0])

    def test_model_cap(self):
        gate = pool.Gate(slots=3, by_model={"opus": 1})
        first = gate.acquire(1, "gaia", "opus")
        self.assertTrue(self.blocked(gate, 2, "hermes", "opus")[0])
        self.assertFalse(self.blocked(gate, 3, "hermes", "sonnet")[0])
        gate.release(first)

    def test_three_at_once_each_in_its_own_slot(self):
        gate = pool.Gate(slots=3, by_model={"opus": 1})
        leases = [gate.acquire(n, "gaia", "sonnet") for n in (1, 2, 3)]
        self.assertEqual(sorted(l.slot for l in leases), [1, 2, 3])
        self.assertEqual(len(gate.in_flight()), 3)

    def test_changes_are_reported(self):
        seen = []
        gate = pool.Gate(slots=1, on_change=seen.append)
        lease = gate.acquire(1, "gaia", "sonnet")
        gate.release(lease)
        self.assertEqual([len(s) for s in seen], [1, 0])


class LiveGateTest(unittest.TestCase):
    """Caps changed by set_limits while runs are in flight (live_limits.py)."""
    blocked = GateTest.blocked

    def test_a_raised_repo_cap_admits_the_waiting_run_at_once(self):
        gate = pool.Gate(slots=3, by_repo={"prometheus": 1})
        gate.acquire(1, "prometheus", "sonnet")
        waiting, t, got = self.blocked(gate, 2, "prometheus", "sonnet")
        self.assertTrue(waiting)
        gate.set_limits(pool.Limits(3, {"prometheus": 2}, {}, 3))
        t.join(2)
        self.assertEqual([l.issue for l in got], [2])

    def test_a_lowered_cap_keeps_the_runs_in_flight_and_holds_new_ones(self):
        gate = pool.Gate(slots=3, by_model={"opus": 2})
        first, second = gate.acquire(1, "gaia", "opus"), gate.acquire(2, "hermes", "opus")
        gate.set_limits(pool.Limits(3, {}, {"opus": 1}, 3))
        self.assertEqual([l.issue for l in gate.in_flight()], [1, 2])
        waiting, t, got = self.blocked(gate, 3, "hermes", "opus")
        self.assertTrue(waiting)
        gate.release(first)             # still at the cap of 1
        t.join(0.3)
        self.assertEqual(got, [])
        gate.release(second)            # under it: the held run starts
        t.join(2)
        self.assertEqual([l.issue for l in got], [3])

    def test_max_parallel_caps_the_runs_at_once(self):
        gate = pool.Gate()
        gate.set_limits(pool.Limits(2, {}, {}, 0))
        gate.acquire(1, "hermes", "sonnet"), gate.acquire(2, "hermes", "sonnet")
        waiting, t, got = self.blocked(gate, 3, "hermes", "sonnet")
        self.assertTrue(waiting)
        gate.set_limits(pool.Limits(3, {}, {}, 0))
        t.join(2)
        self.assertEqual([l.issue for l in got], [3])

    def test_lowered_test_slots_lease_only_the_remaining_ones(self):
        gate = pool.Gate()
        gate.set_limits(pool.Limits(3, {}, {}, 3))
        leases = [gate.acquire(n, "gaia", "sonnet") for n in (1, 2, 3)]
        gate.set_limits(pool.Limits(3, {}, {}, 2))
        gate.release(leases[0])         # slot 1 free; slot 3 (now beyond the cap) stays with its run
        self.assertEqual(gate.acquire(4, "gaia", "sonnet").slot, 1)

    def test_one_worker_leases_no_slot(self):
        self.assertEqual(pool.Limits(1, {}, {}, 4).slots(), 0)
        self.assertEqual(pool.Limits(3, {}, {}, 0).slots(), 3)
        self.assertEqual(pool.Limits(3, {}, {}, 2).slots(), 2)


class RunQueueTimeoutTest(unittest.TestCase):
    def test_get_returns_none_when_nothing_comes_in_time(self):
        self.assertIsNone(pool.RunQueue().get(timeout=0.05))

    def test_get_with_a_timeout_still_returns_a_queued_item(self):
        q = pool.RunQueue()
        q.put((1,), "job")
        self.assertEqual(q.get(timeout=0.05), "job")


class WorkersTest(unittest.TestCase):
    def setUp(self):
        self.stop = threading.Event()
        self.busy = threading.Event()       # set: the threads keep working; clear: they are idle and may retire
        self.busy.set()
        self.prefix = self._testMethodName       # threads a previous test left stopping don't count
        self.workers = pool.Workers(self.prefix, self.loop)
        self.addCleanup(self.stop.set)

    def loop(self):
        while not self.stop.is_set():
            if not self.busy.is_set() and self.workers.retire():
                return
            time.sleep(0.01)

    def alive(self):
        return sorted(t.name for t in threading.enumerate() if t.name.startswith(self.prefix + "-"))

    def wait_for(self, names):
        deadline = time.monotonic() + 2
        while self.alive() != names and time.monotonic() < deadline:
            time.sleep(0.01)
        return self.alive()

    def wait_for_count(self, count):
        deadline = time.monotonic() + 2
        while self.workers.count() != count and time.monotonic() < deadline:
            time.sleep(0.01)
        time.sleep(0.05)                # and no more retire after that
        return self.workers.count()

    def test_resize_starts_the_extra_threads(self):
        self.workers.resize(1)
        self.workers.resize(3)
        names = [f"{self.prefix}-{n}" for n in (1, 2, 3)]
        self.assertEqual(self.wait_for(names), names)
        self.assertEqual(self.workers.count(), 3)

    def test_threads_that_could_not_start_are_not_counted(self):
        started = []

        def start(thread):
            if len(started) == 1:
                raise RuntimeError("can't start new thread")
            started.append(thread.name)

        with mock.patch.object(threading.Thread, "start", start):
            with self.assertRaises(RuntimeError):
                self.workers.resize(3)
        self.assertEqual(self.workers.count(), 1)

    def test_a_lower_count_waits_for_busy_threads_then_retires_idle_ones(self):
        self.workers.resize(3)
        self.workers.resize(1)
        time.sleep(0.1)
        self.assertEqual(self.workers.count(), 3)       # all at work: none stopped
        self.busy.clear()
        self.assertEqual(self.wait_for_count(1), 1)
        deadline = time.monotonic() + 2
        while len(self.alive()) > 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(len(self.alive()), 1)

    def test_raising_again_before_threads_retire_starts_none(self):
        self.workers.resize(3)
        self.workers.resize(1)
        self.workers.resize(2)
        self.assertEqual(self.workers.count(), 3)
        self.busy.clear()
        self.assertEqual(self.wait_for_count(2), 2)


class LeaseFileTest(unittest.TestCase):
    def test_round_trip_and_missing_file(self):
        f = pool.LeaseFile(Path(tempfile.mkdtemp()) / "a" / "leases.json")
        self.assertEqual(f.read(), {})
        f.write([pool.Lease(5, "gaia", "opus", 2)])
        self.assertEqual(f.read(), {5: {"issue": 5, "repo": "gaia", "model": "opus", "slot": 2}})


if __name__ == "__main__":
    unittest.main()
