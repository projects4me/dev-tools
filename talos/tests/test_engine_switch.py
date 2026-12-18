"""The engine per agent and per run: agent.json `engine`, `fallbackEngine` and `engines` (read live), a session
resumed only by the engine that made it (a fresh one gets the hand-off note instead), a usage-limit pause per engine
and the fallback engine taking the queue while the agent's engine is paused."""

import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import db, dispatcher as dispatcher_mod, live_engines, live_limits, policy, registry  # noqa: E402
from lib import record_runs, runs as run_log, sessions, workflow_steps  # noqa: E402
from lib.config import TalosError  # noqa: E402
from lib.usage_pause import UsagePauses  # noqa: E402
from test_dispatcher import StubTracker, result  # noqa: E402
from test_engines import FakeEngine  # noqa: E402
from test_live_limits import Files  # noqa: E402
from test_policy import make_agent, make_issue  # noqa: E402
from test_workflow_steps import SPEC  # noqa: E402

AGY = {"model": {"default": "gemini-4-neon-high", "byComplexity": {"complex": "gemini-4-pro"}},
       "limitsByModel": {"gemini-4-neon-high": {"maxTurns": 120}}}
AGY_FIELDS = {"model_default": "gemini-4-neon-high", "model_escalate": "gemini-4-neon-high",
              "model_by_complexity": {"complex": "gemini-4-pro"},
              "limits_by_model": {"gemini-4-neon-high": {"maxTurns": 120}}}


class ParseEnginesTest(unittest.TestCase):
    def parse(self, **raw):
        return registry.parse_engines("agent.json", raw, "issues")

    def test_defaults_to_claude_with_no_fallback_or_engine_settings(self):
        self.assertEqual(self.parse(), registry.EngineChoice("claude", "", {}))

    def test_reads_the_engine_the_fallback_and_each_engines_model_settings(self):
        choice = self.parse(engine="claude", fallbackEngine="agy", engines={"agy": AGY})
        self.assertEqual(choice, registry.EngineChoice("claude", "agy", {"agy": AGY_FIELDS}))

    def test_refuses_what_talos_cannot_run(self):
        for raw, said in (({"fallbackEngine": "gpt"}, "fallbackEngine must be one of"),
                          ({"fallbackEngine": "claude"}, "is the agent's engine"),
                          ({"fallbackEngine": "agy", "runner": {"type": "container"}}, "on this machine only"),
                          ({"engines": {"gpt": {}}}, "no such engine"),
                          ({"engines": []}, "engines must map"),
                          ({"engines": {"agy": {"model": {"escalate": "x"}}}}, "needs a default"),
                          ({"engines": {"agy": {"model": {"default": "g", "byComplexity": []}}}}, "byComplexity"),
                          ({"engines": {"agy": {"limitsByModel": {"g": 5}}}}, "limitsByModel"),
                          ({"engines": {"agy": {"limitsByModel": {"g": {"maxTurns": "many"}}}}}, "limitsByModel"),
                          ({"engines": {"agy": {"model": {"default": "g", "escalate": 5}}}}, "escalate must be"),
                          ({"engine": "agy", "fallbackEngine": "claude", "model": {"default": "gemini-4-neon-high"}},
                           "can't run the model gemini-4-neon-high")):
            with self.subTest(raw=raw), self.assertRaisesRegex(TalosError, said):
                self.parse(**raw)

    def test_model_names_are_trimmed(self):
        choice = self.parse(engines={"agy": {"model": {"default": " gemini-4-neon-high ", "escalate": "gemini-4-pro "}}})
        self.assertEqual((choice.settings["agy"]["model_default"], choice.settings["agy"]["model_escalate"]),
                         ("gemini-4-neon-high", "gemini-4-pro"))

    def test_a_claude_fallback_with_its_own_models_is_accepted(self):
        choice = self.parse(engine="agy", fallbackEngine="claude", model={"default": "gemini-4-neon-high"},
                            engines={"claude": {"model": {"default": "sonnet"}}})
        self.assertEqual(choice.fallback, "claude")

    def test_an_engines_model_and_limits_replace_the_agents_for_its_runs_only(self):
        agent = make_agent(limits_by_model={"opus": {"maxTurns": 150}}, engine_settings={"agy": AGY_FIELDS})
        on_agy = registry.on_engine(agent, "agy")
        self.assertEqual(policy.choose_model(on_agy, make_issue(complexity="complex")), "gemini-4-pro")
        self.assertEqual(policy.choose_model(on_agy, make_issue()), "gemini-4-neon-high")
        self.assertEqual(policy.run_limits(on_agy, "gemini-4-neon-high").max_turns, 120)
        self.assertIs(registry.on_engine(agent, "claude"), agent)
        self.assertEqual(policy.choose_model(agent, make_issue(complexity="complex")), "opus")


class LiveEnginesTest(unittest.TestCase):
    def test_an_edit_to_agent_local_json_takes_effect_without_a_restart(self):
        files = Files(base={"name": "odysseus", "engine": "claude"})
        files.start(self)
        logged = []
        live = live_engines.LiveEngines(make_agent(), log=lambda text, name: logged.append(text))
        self.assertEqual(live(), registry.EngineChoice("claude", "", {}))
        files.write(files.local, {"engine": "agy", "fallbackEngine": "claude", "engines": {"agy": AGY}})
        self.assertEqual(live(), registry.EngineChoice("agy", "claude", {"agy": AGY_FIELDS}))
        self.assertEqual(logged, ["engine claude -> agy", "fallbackEngine none -> claude", "engines.agy changed"])

    def test_an_invalid_edit_keeps_the_settings_in_force(self):
        files = Files(base={"name": "odysseus"})
        files.start(self)
        logged = []
        live = live_engines.LiveEngines(make_agent(), log=lambda text, name: logged.append(text))
        files.write(files.local, {"fallbackEngine": "gpt"})
        self.assertEqual(live().engine, "claude")
        self.assertIn("engine settings unchanged", logged[0])

    def test_an_edit_is_checked_against_the_runner_the_process_started_with(self):
        files = Files(base={"name": "odysseus", "runner": {"type": "container", "image": "x"}})
        files.start(self)
        logged = []
        live = live_engines.LiveEngines(make_agent(runner={"type": "container", "image": "x"}),
                                        log=lambda text, name: logged.append(text))
        files.write(files.local, {"engine": "agy", "runner": {"type": "local"}})   # runner takes a restart
        self.assertEqual(live().engine, "claude")
        self.assertIn("on this machine only", logged[0])

    def test_a_gaia_declared_agent_reads_the_gaia_runtime_template(self):
        files = Files("gaia-runtime", base={"projects": {}}, file="template.json")
        files.start(self)
        live = live_engines.LiveEngines(make_agent(name="gaia-x", gaia_agent_id="a1"), log=lambda *a: None)
        files.write(files.json, {"projects": {}, "engine": "agy", "engines": {"agy": AGY}})
        self.assertEqual(live(), registry.EngineChoice("agy", "", {"agy": AGY_FIELDS}))

    def test_engine_settings_are_not_reported_as_needing_a_restart(self):
        files = Files()
        files.start(self)
        logged = []
        live = live_limits.LiveLimits(make_agent(max_parallel=2, max_parallel_by_repo={"prometheus": 1},
                                                 max_parallel_by_model={"opus": 1}, test_slots=2),
                                      available=lambda: 4, log=lambda text, name: logged.append(text))
        files.write(files.local, {"engine": "agy", "fallbackEngine": "claude", "engines": {"agy": AGY}})
        live()
        self.assertEqual(logged, [])


class UsagePausesTest(unittest.TestCase):
    def setUp(self):
        self.now = dispatcher_mod._now()
        self.pauses = UsagePauses(now=lambda: self.now)

    def test_a_limit_pauses_only_its_engine(self):
        self.pauses.of("claude").hit(self.now + timedelta(hours=2))
        self.assertTrue(self.pauses.of("claude").active)
        self.assertFalse(self.pauses.of("agy").active)

    def test_the_fallback_takes_over_while_only_the_agents_engine_is_paused(self):
        self.assertEqual(self.pauses.pick("claude", "agy"), "claude")
        self.pauses.of("claude").hit(self.now + timedelta(hours=2))
        self.assertEqual(self.pauses.pick("claude", "agy"), "agy")
        self.assertEqual(self.pauses.pick("claude"), "claude")      # no fallback: wait for it
        self.assertFalse(self.pauses.wait("claude", "agy"))          # the fallback is free: nothing to wait for
        self.pauses.of("agy").hit(None)                               # both paused: the agent's own
        self.assertEqual(self.pauses.pick("claude", "agy"), "claude")

    def test_with_both_paused_the_wait_ends_with_the_earlier_pause(self):
        self.pauses.of("claude").hit(self.now + timedelta(hours=2))
        self.pauses.of("agy").hit(None)                               # a 5-minute backoff
        later = self.now + timedelta(minutes=10)
        with mock.patch.object(self.pauses.of("agy"), "wait", return_value=True) as agy_wait:
            self.assertTrue(self.pauses.wait("claude", "agy"))
        agy_wait.assert_called_once_with()
        self.now = later
        self.assertEqual(self.pauses.pick("claude", "agy"), "agy")

    def test_stop_releases_every_engines_wait(self):
        self.pauses.of("claude").hit(self.now + timedelta(hours=2))
        self.pauses.stop()
        self.assertFalse(self.pauses.wait("claude"))
        self.assertTrue(self.pauses.stopped)
        self.assertTrue(self.pauses.of("agy").stopped)


class Engine(FakeEngine):
    """A fake engine called `name`, owning the models that start with `prefix`."""

    def __init__(self, name, prefix):
        super().__init__()
        self.name, self.label, self.prefix = name, name.title(), prefix

    def owns_model(self, name):
        return str(name or "").startswith(self.prefix)


class DispatcherEngineSwitchTest(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        self.engines = {"claude": Engine("claude", "claude-"), "agy": Engine("agy", "gemini")}
        self.prompts, self.said = [], []
        for p in (mock.patch.object(db, "DB_FILE", tmp / "talos.db"),
                  mock.patch.object(record_runs, "RECORDS_DIR", tmp / "records"),
                  mock.patch.object(dispatcher_mod, "log", lambda *a, **k: None),
                  mock.patch.object(dispatcher_mod, "lease_file", lambda name: tmp / f"{name}-leases.json"),
                  mock.patch.object(dispatcher_mod.runner.workspaces, "ensure",
                                    lambda root, tools, number, repo: tmp / f"issue-{number}"),
                  mock.patch.object(dispatcher_mod.prometheus_warmup, "warm", lambda *a: None),
                  mock.patch.object(dispatcher_mod.engines, "get", lambda name="claude": self.engines[name]),
                  mock.patch.object(dispatcher_mod.engines, "owner",
                                    lambda model: next((n for n, e in self.engines.items() if e.owns_model(model)),
                                                       "claude")),
                  mock.patch.object(dispatcher_mod.runner, "run", self.fake_run)):
            p.start()
            self.addCleanup(p.stop)

    def fake_run(self, cmd, env, agent, number, prompt, cwd=None):
        self.prompts.append(prompt)
        self.during = sessions.get("odysseus", 42)
        return {"said": self.said.pop(0)}, Path("log.json")

    def dispatcher(self, issue, engine="claude", fallback="", **overrides):
        agent = make_agent(engine=engine, fallback_engine=fallback, engine_settings={"agy": AGY_FIELDS}, **overrides)
        d = dispatcher_mod.Dispatcher(agent, StubTracker(issue), "claude")
        d._engines = lambda: registry.EngineChoice(engine, fallback, {"agy": AGY_FIELDS})
        return d

    def worked_on_claude(self, number=42):
        """A finished Claude run whose session would be resumed (warm), ended `needs_input`."""
        ended = dispatcher_mod._iso(dispatcher_mod._now() - timedelta(minutes=5))
        run_id = run_log.start("odysseus", number, 1, "claude-sonnet", "s0", False, "new", ended, engine="claude")
        run_log.finish(run_id, ended, 60, "needs_input", "asked which table to use", None, None, {}, None)
        sessions.update("odysseus", number, session_id="s0", last_model="claude-sonnet", engine="claude", runs=1,
                        last_ended_at=ended)

    def test_a_run_goes_to_the_agents_engine_with_that_engines_models(self):
        self.said = ["done"]
        d = self.dispatcher(make_issue(), engine="agy")
        d.handle(42)
        command = self.engines["agy"].calls[0]
        self.assertEqual((command[0], command[2]), ("command", "gemini-4-neon-high"))
        self.assertEqual(command[4]["limits"].max_turns, 120)
        self.assertEqual(self.engines["claude"].calls, [])
        self.assertEqual(sessions.get("odysseus", 42)["engine"], "agy")
        self.assertEqual(run_log.recent(1)[0]["engine"], "agy")

    def test_the_run_row_keeps_the_session_the_engine_reported(self):
        # agy names its own sessions: the id Talos made up at the start is not the transcript's
        self.said = ["done"]
        self.dispatcher(make_issue(), engine="agy").handle(42)
        self.assertEqual(run_log.recent(1)[0]["session_id"], "fake-s")
        self.assertEqual(sessions.get("odysseus", 42)["session_id"], "fake-s")

    def test_the_same_engine_resumes_its_session(self):
        self.worked_on_claude()
        self.said = ["done"]
        self.dispatcher(make_issue(status="feedback")).handle(42)
        self.assertEqual(self.engines["claude"].calls[0][3], "s0")
        self.assertNotIn("A previous", self.prompts[0])

    def test_another_engine_starts_a_fresh_session_with_the_hand_off_note(self):
        self.worked_on_claude()
        self.said = ["done"]
        self.dispatcher(make_issue(status="feedback"), engine="agy").handle(42)
        command = self.engines["agy"].calls[0]
        self.assertIsNone(command[3])                       # not resumed
        prompt = self.prompts[0]
        self.assertIn("A previous claude session worked on this, but this run is on agy", prompt)
        self.assertIn("ended needs_input: asked which table to use", prompt)
        self.assertIn("dev-tools/ai/ai issue 42", prompt)  # then the catch-up
        self.assertEqual(sessions.get("odysseus", 42)["engine"], "agy")
        # while it runs, claude's session is no longer stored under the agy label (a crash can't leave it resumable)
        self.assertEqual((self.during["engine"], self.during.get("session_id")), ("agy", ""))

    def test_one_run_uses_one_snapshot_of_the_engine_settings(self):
        self.said = ["done"]
        d = self.dispatcher(make_issue(), engine="agy")
        reads = iter([registry.EngineChoice("agy", "", {"agy": AGY_FIELDS}), registry.EngineChoice("claude", "", {})])
        d._engines = lambda: next(reads)
        d.handle(42)
        self.assertEqual(self.engines["agy"].calls[0][2], "gemini-4-neon-high")
        self.assertEqual(self.engines["claude"].calls, [])

    def test_a_record_session_is_resumed_only_by_the_engine_that_made_it(self):
        agent = make_agent(engine_settings={"agy": AGY_FIELDS})
        step = workflow_steps.StepRun("s-1", workflow_steps.with_spec(agent, SPEC))
        record = record_runs.Record("milestone", "m-1")
        ended = dispatcher_mod._iso(dispatcher_mod._now() - timedelta(minutes=5))
        record_runs.save_session("odysseus", record, "r0", None, ended, "claude")
        self.said = ["done"]
        self.dispatcher(make_issue(), engine="agy").run_record(record, "Write the retro.", True, None, step)
        self.assertIsNone(self.engines["agy"].calls[0][3])
        self.assertIn("A previous claude session worked on this, but this run is on agy", self.prompts[0])
        self.assertEqual(record_runs.session("odysseus", record)["engine"], "agy")
        self.assertEqual(run_log.recent(1)[0]["session_id"], "fake-s")

    def test_talos_dispatch_engine_switches_one_run(self):
        self.worked_on_claude()
        self.said = ["done"]
        d = self.dispatcher(make_issue(status="feedback"))
        d.engine_name = "agy"
        d.handle(42)
        self.assertIsNone(self.engines["agy"].calls[0][3])
        self.assertEqual(self.engines["claude"].calls, [])

    def test_a_claude_limit_sends_the_issue_to_the_fallback_engine(self):
        self.said = ["limit", "done"]
        d = self.dispatcher(make_issue(), fallback="agy")
        with mock.patch.object(self.engines["claude"], "read_limit",
                                  lambda r, now: (True, now + timedelta(hours=3)) if r.get("said") == "limit"
                                  else (False, None)):
            self.assertEqual(d.handle(42), policy.LIMITED)
            self.assertEqual(d.tracker.comments, [])         # not paused: the fallback takes the issue at once
            self.assertTrue(d._pauses.of("claude").active)
            self.assertEqual(d.handle(42), "done")
        self.assertEqual(self.engines["agy"].calls[0][2], "gemini-4-neon-high")
        self.assertEqual([r["engine"] for r in reversed(run_log.recent(2))], ["claude", "agy"])
        self.assertEqual(sessions.get("odysseus", 42)["runs"], 1)    # the limited run is not an iteration

    def test_without_a_fallback_a_long_limit_pauses_and_comments(self):
        self.said = ["limit"]
        d = self.dispatcher(make_issue())
        with mock.patch.object(self.engines["claude"], "read_limit",
                               lambda r, now: (True, now + timedelta(hours=3))):
            self.assertEqual(d.handle(42), policy.LIMITED)
        self.assertEqual(d.tracker.comments, ["Agent Odysseus: paused on Claude usage limit"])
        self.assertEqual(d._pick_engine(42)[0], "claude")


if __name__ == "__main__":
    unittest.main()
