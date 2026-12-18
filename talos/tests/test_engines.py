"""Engines: ClaudeEngine wraps the existing claude -p code, and each launch site goes through the agent's engine."""

import json
import os
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import db, dispatcher as dispatcher_mod, engines, policy, record_runs, runner, workflow_steps  # noqa: E402
from lib.claude_cli import ClaudeCli  # noqa: E402
from lib.events.worker import EventWorker  # noqa: E402
from lib.ideas import stream  # noqa: E402
from test_dispatcher import StubTracker, result  # noqa: E402
from test_events import CODES, PROJECTS, PROMPT, FakeRunner, envelope  # noqa: E402
from test_policy import make_agent, make_issue  # noqa: E402
from test_workflow_steps import SPEC  # noqa: E402

RESET = datetime(2026, 12, 17, 8, 0, tzinfo=timezone.utc)


class FakeEngine(engines.Engine):
    """Records what a launch site asks of it. Its raw results are {"said": outcome}, normalised by `result`; a raw
    {"said": "limit"} is a usage-limit stop."""
    name = "fake"

    def __init__(self):
        self.calls = []
        self.agent = None       # the agent of the latest command

    def locate(self, configured=None):
        return configured or "fake-bin"

    def command(self, binary, agent, model, session_id=None, **options):
        self.calls.append(("command", binary, model, session_id, options))
        self.agent = agent
        return ["fake", "--model", model]

    def stream_command(self, binary, agent, model, system_prompt, **options):
        self.calls.append(("stream_command", binary, model, system_prompt, options))
        return ["fake-stream", model]

    def stream_events(self, raw):
        return [{"type": "text", "text": raw.get("said", "")}]

    def result(self, raw):
        self.calls.append(("result", raw))
        return None if raw is None else {**result(raw["said"], session="fake-s"), "said": raw["said"]}

    def usage(self, session_id, since):
        self.calls.append(("usage", session_id))
        return {"turns": 7, "input_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 0,
                "peak_context_tokens": 0}

    def read_limit(self, result, now):
        self.calls.append(("read_limit", result.get("said") if isinstance(result, dict) else None))
        return (True, RESET) if isinstance(result, dict) and result.get("said") == "limit" else (False, None)

    def kinds(self):
        return [c[0] for c in self.calls]


class ClaudeEngineTest(unittest.TestCase):
    def setUp(self):
        self.engine = engines.get("claude")

    def test_the_default_and_an_agents_engine_are_claude(self):
        self.assertIsInstance(engines.get(), engines.ClaudeEngine)
        self.assertIsInstance(engines.for_agent(make_agent()), engines.ClaudeEngine)
        self.assertEqual(make_agent().engine, engines.DEFAULT)

    def test_command_is_runner_build_command(self):
        agent = make_agent()
        self.assertEqual(self.engine.command("claude", agent, "opus", "abc", mcp=Path("m.json")),
                         runner.build_command("claude", agent, "opus", "abc", mcp=Path("m.json")))
        self.assertEqual(self.engine.command("claude", agent, "sonnet", new_session_id="n1"),
                         runner.build_command("claude", agent, "sonnet", new_session_id="n1"))

    def test_stream_command_and_events_are_the_ideas_streams(self):
        agent = make_agent()
        self.assertEqual(self.engine.stream_command("claude", agent, "opus", "sys", session_id="s1", bare=True),
                         stream.build_command("claude", agent, "opus", "sys", session_id="s1", bare=True))
        raw = {"type": "result", "result": "hi", "session_id": "s", "subtype": "success"}
        self.assertEqual(self.engine.stream_events(raw), stream.events(raw))

    def test_result_is_the_claude_result_as_it_is(self):
        raw = result("done")
        self.assertIs(self.engine.result(raw), raw)
        self.assertIsNone(self.engine.result(None))

    def test_usage_reads_the_sessions_transcript(self):
        since = datetime(2026, 12, 1, tzinfo=timezone.utc)
        path = Path(tempfile.mkdtemp()) / "s1.jsonl"
        path.write_text(json.dumps({"type": "assistant", "timestamp": "2026-12-02T10:00:00Z",
                                    "message": {"id": "m1", "usage": {"input_tokens": 5, "output_tokens": 3}}}),
                        encoding="utf-8")
        with mock.patch.object(runner, "transcript", lambda sid: path if sid == "s1" else None):
            stats = self.engine.usage("s1", since)
            missing = self.engine.usage("other", since)
        self.assertEqual((stats["turns"], stats["input_tokens"], stats["output_tokens"]), (1, 5, 3))
        self.assertEqual(missing, runner.usage_since(None, since))

    def test_read_limit_is_policys(self):
        now = datetime.now().astimezone()
        limit = {"is_error": True, "result": f"Claude AI usage limit reached|{int(RESET.timestamp())}"}
        self.assertEqual(self.engine.read_limit(limit, now), policy.read_limit(limit, now))
        self.assertEqual(self.engine.read_limit(result("done"), now), (False, None))

    def test_locate_finds_the_cli_as_claude_cli_does(self):
        pinned = Path(tempfile.mkdtemp()) / "claude"
        pinned.write_text("", encoding="utf-8")
        binary = self.engine.locate(str(pinned))
        self.assertIsInstance(binary, ClaudeCli)
        self.assertEqual(os.fspath(binary), str(pinned))


class ReadOutcomeTest(unittest.TestCase):
    def test_the_engines_limit_check_decides_a_limit(self):
        engine = FakeEngine()
        limited = policy.read_outcome({"said": "limit"}, RESET, limit=engine.read_limit)
        self.assertEqual((limited[0], limited[4]), (policy.LIMITED, RESET))
        self.assertEqual(policy.read_outcome(result("done"), RESET, limit=engine.read_limit)[0], "done")
        self.assertEqual(engine.kinds(), ["read_limit", "read_limit"])


class DispatcherEngineTest(unittest.TestCase):
    """The dispatcher's issue and record runs build, read and measure the run through the agent's engine."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.engine = FakeEngine()
        for p in (mock.patch.object(db, "DB_FILE", self.tmp / "talos.db"),
                  mock.patch.object(record_runs, "RECORDS_DIR", self.tmp / "records"),
                  mock.patch.object(dispatcher_mod, "log", lambda *a, **k: None),
                  mock.patch.object(dispatcher_mod, "lease_file", lambda name: self.tmp / f"{name}-leases.json"),
                  mock.patch.object(dispatcher_mod.runner.workspaces, "ensure",
                                    lambda root, tools, number, repo: self.tmp / f"issue-{number}"),
                  mock.patch.object(dispatcher_mod.prometheus_warmup, "warm", lambda *a: None),
                  mock.patch.object(dispatcher_mod.engines, "get", lambda name=engines.DEFAULT: self.engine)):
            p.start()
            self.addCleanup(p.stop)
        self.cmds = []

    def fake_run(self, said):
        def run(cmd, env, agent, number, prompt, cwd=None):
            self.cmds.append(cmd)
            return {"said": said}, Path("log.json")
        return run

    def test_an_issue_run_goes_through_the_engine(self):
        tracker = StubTracker(make_issue())
        with mock.patch.object(dispatcher_mod.runner, "run", self.fake_run("done")):
            outcome = dispatcher_mod.Dispatcher(make_agent(), tracker, "claude").handle(42)
        self.assertEqual(outcome, "done")
        self.assertEqual(self.cmds[0][0], "fake")
        command = self.engine.calls[0]
        self.assertEqual((command[0], command[1], command[3]), ("command", "fake-bin", None))   # its own binary
        self.assertIn("new_session_id", command[4])
        self.assertEqual(self.engine.kinds(), ["command", "result", "usage", "read_limit"])
        self.assertEqual(self.engine.calls[2], ("usage", "fake-s"))       # the normalised result's session

    def test_an_issue_run_hits_the_engines_usage_limit(self):
        tracker = StubTracker(make_issue())
        with mock.patch.object(dispatcher_mod.runner, "run", self.fake_run("limit")):
            d = dispatcher_mod.Dispatcher(make_agent(), tracker, "claude")
            outcome = d.handle(42)
        self.assertEqual(outcome, policy.LIMITED)
        self.assertGreaterEqual(d._pauses.of("fake").until, RESET)

    def test_a_record_run_goes_through_the_step_agents_engine(self):
        agent = make_agent()
        step = workflow_steps.StepRun("s-1", workflow_steps.with_spec(agent, SPEC))
        record = record_runs.Record("milestone", "m-1", "A Gaia", {"name": "Claude-v1", "id": "m-1"})
        with mock.patch.object(dispatcher_mod.runner, "run", self.fake_run("done")):
            outcome = dispatcher_mod.Dispatcher(agent, StubTracker(make_issue()), "claude").run_record(
                record, "Write the retro.", False, None, step)
        self.assertEqual(outcome, "done")
        self.assertIs(self.engine.agent, step.agent)
        self.assertEqual(self.cmds[0][0], "fake")
        self.assertEqual(self.engine.kinds(), ["command", "result", "read_limit", "usage"])


class EventWorkerEngineTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(db, "DB_FILE", Path(tempfile.mkdtemp()) / "talos.db")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.agent = mock.Mock(triggers={"milestone.completed": PROMPT}, model_default="sonnet", max_turns=0,
                               limits_by_model={})
        self.agent.name = "retro"

    def test_an_event_run_goes_through_the_engine(self):
        engine, run_on = FakeEngine(), FakeRunner({"said": "done"})
        worker = EventWorker(self.agent, "claude", {}, PROJECTS, lambda: CODES, run_on=run_on, engine=engine)
        worker.on_event(envelope())
        key, env = worker._queue.get()
        self.assertEqual(worker.handle(key, env), "done")
        self.assertEqual(run_on.jobs[0].cmd, ["fake", "--model", "sonnet"])
        self.assertEqual(engine.kinds(), ["command", "result", "read_limit", "usage"])

    def test_without_an_engine_it_runs_claude(self):
        worker = EventWorker(self.agent, "claude", {}, PROJECTS, lambda: CODES, run_on=FakeRunner())
        self.assertIsInstance(worker.engine, engines.ClaudeEngine)

    def test_setup_gives_the_worker_the_agents_engine(self):
        from lib.events import setup
        made = {}
        tracker = mock.Mock(**{"child_env.return_value": {}, "project_ids.return_value": PROJECTS})
        agent = types.SimpleNamespace(name="retro", env={}, gaia_env="x.env", triggers={}, engine="claude")

        def fake_worker(*a, **k):
            made.update(k)
            return mock.Mock()
        with mock.patch.object(setup, "Tracker", lambda a: tracker), \
                mock.patch.object(setup, "EventWorker", fake_worker), \
                mock.patch.object(setup, "Listener"), \
                mock.patch.object(setup, "mcp_config", lambda *a: None), \
                mock.patch.object(setup.engines, "for_agent", lambda a: "the engine"):
            setup.start(agent, {"hermesUrl": "http://h"}, "claude")
        self.assertEqual(made["engine"], "the engine")


class LauncherEngineTest(unittest.TestCase):
    def test_a_streamed_run_is_built_and_parsed_by_the_engine(self):
        engine = FakeEngine()
        agent = make_agent()
        with mock.patch.object(stream, "Run", lambda *a, **k: a):
            cmd, prompt, env, label, parse = stream.Launcher(Path("/bin/claude"), agent, {"A": "1"}, mcp=Path("m"),
                                                             engine=engine).start("hi", "opus", "sys", session_id="s")
        self.assertEqual((cmd, prompt, env, label), (["fake-stream", "opus"], "hi", {"A": "1"}, "run"))
        self.assertEqual(engine.calls[0], ("stream_command", os.fspath(Path("/bin/claude")), "opus", "sys",
                                           {"mcp": Path("m"), "session_id": "s", "new_session_id": None,
                                            "bare": False, "workspace": None}))
        self.assertEqual(parse({"said": "x"}), [{"type": "text", "text": "x"}])

    def test_an_engine_that_reads_its_folder_gets_the_turns_own_prepared_folder(self):
        # adt-5845: an agy idea turn runs in .runs/ideas/<label>, with the engine's files written there first
        root, tools = Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp())
        (root / "dev-tools").mkdir()
        engine = FakeEngine()
        engine.needs_run_folder = True
        engine.prepare = lambda folder, agent, mcp, runtime: engine.calls.append(("prepare", folder, mcp, runtime))
        started = {}
        with mock.patch.object(stream, "WORKSPACE", root), mock.patch.object(stream, "DEV_TOOLS", tools), \
                mock.patch.object(stream, "Run", lambda *a, **k: started.update(k)):
            launcher = stream.Launcher(Path("/bin/agy"), make_agent(), {}, mcp=Path("m"), engine=engine)
            launcher.start("hi", "gemini-4-neon-high", "sys", label="nestor-idea7")
            folder = root / ".runs" / "ideas" / "nestor-idea7"
            self.assertEqual(started["cwd"], folder)
            self.assertEqual(engine.calls[0], ("prepare", folder, Path("m"), tools))
            self.assertEqual(engine.calls[1][4]["workspace"], folder)
            launcher.start("hi", "gemini-4-neon-high", "sys", label="nestor-idea7", bare=True)
            self.assertIsNone(started["cwd"])               # a bare run has no tools: the workspace root
            stream.Launcher(Path("/bin/agy"), make_agent(), {}, engine=engine,
                            folder_label="nestor-replay-x").start("hi", "m", "sys", label="nestor-idea7")
            self.assertEqual(started["cwd"], root / ".runs" / "ideas" / "nestor-replay-x")   # beside the live turn

    def test_an_agy_ideas_agent_streams_with_the_agy_binary(self):
        # adt-5851: Nestor on agy crashed with "unknown option '-='", agy's argv run by the claude binary
        from lib.ideas import setup
        made = {}
        tracker = mock.Mock(**{"child_env.return_value": {}})
        agent = types.SimpleNamespace(name="nestor", env={}, gaia_env="x.env", engine="agy", extra={},
                                      gaia_agent_id=None, display_name="Agent Nestor", reviewer_name="R")

        def fake_launcher(binary, *a, **k):
            made["binary"], made["engine"] = binary, k["engine"]
            return mock.Mock()
        patches = [mock.patch.object(setup, name, mock.Mock()) for name in
                   ("Tracker", "KbSync", "sync_as", "MemoryStore", "Consolidator", "Conversation", "Approval",
                    "IdeaWorker", "Renderer", "knowledge_map", "mcp_config")]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        setup.Tracker.return_value = tracker
        with mock.patch.object(setup, "_gaia_parts", lambda *a: (None, None, None, lambda worker: None)), \
                mock.patch.object(setup, "Launcher", fake_launcher), \
                mock.patch.object(engines.AntigravityEngine, "locate", lambda self, configured=None: "/bin/agy"):
            setup.start(agent, {}, "/bin/claude")
        self.assertEqual(made["binary"], "/bin/agy")
        self.assertIsInstance(made["engine"], engines.AntigravityEngine)

    def test_an_agy_turn_is_told_its_commands_but_a_bare_run_is_not(self):
        # adt-5853: the first message lists the commands agy lets the agent run; a bare run has no tools
        agent = make_agent(allowed_tools=["Bash(dev-tools/ai/ai kb:*)"])
        engine = engines.get("agy")
        stdins = []
        with mock.patch.object(stream, "Run", lambda cmd, stdin, *a, **k: stdins.append(stdin)), \
                mock.patch.object(stream.run_folder, "for_turn", lambda *a: None), \
                mock.patch.object(engine, "stream_command", lambda *a, **k: ["agy"]):
            launcher = stream.Launcher(Path("/bin/agy"), agent, {}, engine=engine)
            launcher.start("hi", "m", "role")
            launcher.start("hi", "m", "role", bare=True)
        self.assertIn("only these run here: `dev-tools/ai/ai kb`", stdins[0])
        self.assertNotIn("only these run here", stdins[1])

    def test_without_an_engine_it_streams_claude(self):
        launcher = stream.Launcher("claude", make_agent(), {})
        self.assertIsInstance(launcher.engine, engines.ClaudeEngine)

    def test_a_run_parses_its_lines_with_the_given_parser(self):
        lines = ['{"said": "one"}\n', 'not json\n']
        run = stream.Run.__new__(stream.Run)
        run.parse = lambda raw: [{"type": "result", "text": raw["said"]}]
        run.log_path = Path(tempfile.mkdtemp()) / "run.jsonl"
        run.proc = types.SimpleNamespace(stdout=iter(lines), wait=lambda: 0, poll=lambda: 0)
        run.stopped, run._stderr = False, []
        self.assertEqual(list(run), [{"type": "result", "text": "one"}])


if __name__ == "__main__":
    unittest.main()
