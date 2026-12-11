"""Live scheduling limits (live_limits.py, pool.Gate, Dispatcher.apply_limits): editing agent.local.json changes the
caps of a running Talos without a restart and without touching the runs in flight."""

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import dispatcher as dispatcher_mod, live_limits, pool, registry  # noqa: E402
from lib.config import TalosError  # noqa: E402
from test_dispatcher import StubTracker  # noqa: E402
from test_policy import make_agent, make_issue  # noqa: E402

BASE = {"name": "odysseus", "projects": {"A Gaia": "gaia"}, "maxParallel": 2, "maxParallelByRepo": {"prometheus": 1},
        "maxParallelByModel": {"opus": 1}, "testSlots": 2}


class Files:
    """agent.json and agent.local.json in a temp folder, each write moving the modification time forward."""

    def __init__(self, name="odysseus", base=None, local=None, file="agent.json"):
        root = Path(tempfile.mkdtemp())
        self.agents, self.local_dir = root / "agents", root / "local"
        self.json = self.agents / name / file
        self.local = self.local_dir / "talos" / "agents" / name / "agent.local.json"
        self.tick = 1_700_000_000
        self.write(self.json, base or BASE)
        self.write(self.local, local or {})

    def write(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
        self.tick += 10
        os.utime(path, (self.tick, self.tick))

    def start(self, test):
        for p in (mock.patch.object(registry, "AGENTS_DIR", self.agents),
                  mock.patch.object(registry, "LOCAL_DIR", self.local_dir),
                  mock.patch.object(registry, "GAIA_TEMPLATE", self.agents / "gaia-runtime" / "template.json")):
            p.start()
            test.addCleanup(p.stop)


def agent(**overrides):
    fields = dict(max_parallel=2, max_parallel_by_repo={"prometheus": 1}, max_parallel_by_model={"opus": 1},
                  test_slots=2)
    fields.update(overrides)
    return make_agent(**fields)


class LiveLimitsTest(unittest.TestCase):
    def setUp(self):
        self.files = Files()
        self.files.start(self)
        self.logged, self.counted = [], []

        def available():
            self.counted.append(1)
            return 4
        self.live = live_limits.LiveLimits(agent(), available=available,
                                           log=lambda text, name: self.logged.append(text))

    def edit(self, **local):
        self.files.write(self.files.local, local)
        return self.live()

    def test_starts_from_the_loaded_limits_and_does_not_reread_unchanged_files(self):
        with mock.patch.object(registry, "read_settings", side_effect=AssertionError("read")):
            self.assertEqual(self.live(), pool.Limits(2, {"prometheus": 1}, {"opus": 1}, 2))

    def test_each_raised_cap_takes_effect_and_is_logged(self):
        limits = self.edit(maxParallel=3, maxParallelByRepo={"prometheus": 2}, maxParallelByModel={"opus": 2},
                           testSlots=3)
        self.assertEqual(limits, pool.Limits(3, {"prometheus": 2}, {"opus": 2}, 3))
        self.assertEqual(self.logged, ["maxParallel 2 -> 3", "maxParallelByRepo.prometheus 1 -> 2",
                                       "maxParallelByModel.opus 1 -> 2", "testSlots 2 -> 3"])

    def test_each_lowered_or_removed_cap_takes_effect(self):
        limits = self.edit(maxParallel=1, maxParallelByRepo={}, maxParallelByModel={"opus": 1, "sonnet": 1},
                           testSlots=1)
        self.assertEqual(limits, pool.Limits(1, {}, {"opus": 1, "sonnet": 1}, 1))
        self.assertIn("maxParallelByRepo.prometheus 1 -> none", self.logged)
        self.assertIn("maxParallelByModel.sonnet none -> 1", self.logged)

    def test_a_half_saved_file_keeps_the_limits_and_says_so_once(self):
        self.files.write(self.files.local, '{"maxParallel": 3,')
        self.assertEqual((self.live().max_parallel, self.live().max_parallel), (2, 2))
        self.assertEqual(len(self.logged), 1)
        self.assertIn("scheduling limits unchanged", self.logged[0])
        self.assertEqual(self.edit(maxParallel=3).max_parallel, 3)     # saved in full: picked up

    def test_an_invalid_value_keeps_the_limits_and_says_why(self):
        self.assertEqual(self.edit(maxParallel="two").max_parallel, 2)
        self.assertIn("must be numbers", self.logged[0])
        self.assertEqual(self.edit(maxParallelByRepo=["prometheus"]).by_repo, {"prometheus": 1})

    def test_test_slots_above_test_slots_at_start_keep_the_old_value(self):
        self.assertEqual(self.edit(testSlots=5).test_slots, 2)
        self.assertIn("testSlots is 5 but TEST_SLOTS in p4m.env is 4", self.logged[0])
        self.assertEqual(self.edit(testSlots=4).test_slots, 4)
        self.assertEqual(len(self.counted), 1)          # p4m.env as at start: not read again

    def test_a_start_only_setting_is_logged_once_as_needing_a_restart(self):
        self.edit(projects={"A Gaia": "gaia", "A Hermes": "hermes"})
        self.edit(projects={"A Gaia": "gaia", "A Hermes": "hermes"}, maxParallel=3)
        self.assertEqual(self.logged, ["projects changed: needs a restart (talos restart --when-idle)",
                                       "maxParallel 2 -> 3"])

    def test_a_gaia_declared_agent_follows_the_template(self):
        files = Files("gaia-runtime", file="template.json")
        files.start(self)
        logged = []
        live = live_limits.LiveLimits(agent(name="cerberus", gaia_agent_id="7"), available=lambda: 4,
                                      log=lambda text, name: logged.append(text))
        files.write(files.local, {"maxParallel": 3})
        self.assertEqual(live().max_parallel, 3)
        self.assertEqual(logged, ["maxParallel 2 -> 3"])

    def test_registry_loads_invalid_limits_as_a_clear_error(self):
        with self.assertRaises(TalosError):
            registry.parse_limits(Path("agent.json"), {"maxParallelByModel": {"opus": "x"}}, lambda: 4)

    def test_registry_refuses_booleans_and_infinite_limits(self):
        for raw in ({"maxParallel": True}, {"testSlots": float("inf")}, {"maxParallelByRepo": {"gaia": 1e999}}):
            with self.subTest(raw=raw), self.assertRaises(TalosError):
                registry.parse_limits(Path("agent.json"), raw, lambda: 4)


class DispatcherLimitsTest(unittest.TestCase):
    """A running dispatcher: new limits change its gate and its worker threads, never a run in flight."""

    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        for p in (mock.patch.object(dispatcher_mod, "log", lambda *a, **k: None),
                  mock.patch.object(dispatcher_mod, "lease_file", lambda name: tmp / f"{name}-leases.json")):
            p.start()
            self.addCleanup(p.stop)
        self.d = dispatcher_mod.Dispatcher(agent(), StubTracker(make_issue()), "claude")
        self.limits = pool.Limits(2, {"prometheus": 1}, {"opus": 1}, 2)
        self.d._live = lambda: self.limits
        self.addCleanup(self.d.stop)

    def workers(self, count):
        deadline = time.monotonic() + 3
        while self.d._workers.count() != count and time.monotonic() < deadline:
            time.sleep(0.01)
        return self.d._workers.count()

    def test_a_raised_cap_admits_a_held_run_and_leaves_the_running_one(self):
        running = self.d._gate.acquire(1, "prometheus", "sonnet")
        got = []
        t = threading.Thread(target=lambda: got.append(self.d._gate.acquire(2, "prometheus", "sonnet")), daemon=True)
        t.start()
        t.join(0.2)
        self.assertEqual(got, [])
        self.limits = pool.Limits(2, {"prometheus": 2}, {"opus": 1}, 2)
        self.d.apply_limits()
        t.join(2)
        self.assertEqual([l.issue for l in got], [2])
        self.assertIn(running, self.d._gate.in_flight())

    def test_threads_grow_with_max_parallel_and_idle_ones_retire(self):
        self.d.IDLE_CHECK_SECONDS = 0.05
        self.d._workers.resize(2)
        self.limits = pool.Limits(4, {}, {"opus": 1}, 0)
        self.d.apply_limits()
        self.assertEqual(self.workers(4), 4)
        self.limits = pool.Limits(1, {}, {"opus": 1}, 0)
        self.d.apply_limits()
        self.assertEqual(self.workers(1), 1)
        self.assertEqual(self.d._gate.max_runs, 1)

    def test_watchers_hear_new_limits_once(self):
        heard = []
        self.d.watch_limits(heard.append)
        self.d.apply_limits()           # unchanged
        self.limits = pool.Limits(3, {}, {}, 0)
        self.d.apply_limits()
        self.d.apply_limits()
        self.assertEqual(heard, [self.limits])


if __name__ == "__main__":
    unittest.main()
