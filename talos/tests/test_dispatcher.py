"""Dispatcher with a stub tracker and runner: iteration limit, model choice, escalation, hand-offs."""

import io
import subprocess
import sys
import json
import tempfile
import threading
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib.config import TalosError  # noqa: E402
from lib import db, dispatcher as dispatcher_mod, policy, runs as run_log, sessions  # noqa: E402
from lib.registry import Action  # noqa: E402
from test_policy import AGENT_ID, make_agent, make_issue  # noqa: E402


REAL_WARM = dispatcher_mod.prometheus_warmup.warm      # setUp fakes it; one test runs it on fake ready/prepare
REVIEW_ACTIONS = {"new": Action("Work #{issue}"), "in_review": Action("Address the review of #{issue}")}


class StubTracker:
    def __init__(self, issue):
        self._issue = issue
        self.comments, self.handoffs, self.statuses = [], [], []
        self.dependencies = {}   # dependency issue number -> status

    def user_id(self):
        return AGENT_ID

    def issue(self, number):
        return dict(self._issue)

    def comment(self, number, title, body):
        self.comments.append(title)

    def set_status(self, number, status):
        self.statuses.append(status)
        self._issue["status"] = status

    def hand_off(self, number, status, assignee):
        self.handoffs.append((status, assignee))
        self._issue["assignee"] = assignee

    def child_env(self):
        return {}

    def statuses_of(self, numbers):
        if getattr(self, "unreadable", False):
            raise TalosError("Gaia is down")
        self.read = list(getattr(self, "read", [])) + list(numbers)
        return {n: self.dependencies.get(n) for n in numbers}


def result(outcome, session="s1", handoff=""):
    return {"subtype": "success", "session_id": session,
            "structured_output": {"outcome": outcome, "summary": outcome, "comment": "<p>why</p>",
                                  "handoff": handoff}}


class DispatcherTest(unittest.TestCase):
    def setUp(self):
        tmp = self.tmp = Path(tempfile.mkdtemp())
        self.patches = [mock.patch.object(db, "DB_FILE", tmp / "talos.db"),
                        mock.patch.object(dispatcher_mod, "log", lambda *a, **k: None),  # keep talos.log real
                        mock.patch.object(dispatcher_mod, "lease_file", lambda name: tmp / f"{name}-leases.json"),
                        mock.patch.object(dispatcher_mod.runner.workspaces, "ensure",
                                          lambda root, tools, number, repo: tmp / f"issue-{number}"),
                        mock.patch.object(dispatcher_mod.prometheus_warmup, "warm",       # never a real docker check
                                          lambda number, checkout, say: self.warmed.append((number, checkout)))]
        self.warmed = []
        for p in self.patches:
            p.start()
        self.models = []
        self.calls = []
        self.envs = []
        self.cwds = []
        self.memories = []
        self.extras = []

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def dispatch(self, issue, outcomes, holder=None, reporter=None, **agent_overrides):
        tracker = StubTracker(issue)
        replies = iter(outcomes)

        def fake_run(cmd, env, agent, number, prompt, cwd=None):
            self.calls[-1]["prompt"] = prompt
            self.cwds.append(cwd)
            self.models.append(cmd[cmd.index("--model") + 1])
            self.envs.append(env)
            return next(replies), Path("log.json")

        def fake_build(claude, agent, model, sid=None, new_session_id=None, limits=None, mcp=None, memory=None,
                       guard=None, extra_settings=None):
            self.calls.append({"resume": sid, "limits": limits})
            self.extras.append(extra_settings)
            self.memories.append(memory)
            return ["claude", "--model", model]

        with mock.patch.object(dispatcher_mod.runner, "run", fake_run), \
                mock.patch.object(dispatcher_mod.runner, "build_command", fake_build):
            d = dispatcher_mod.Dispatcher(make_agent(**agent_overrides), tracker, "claude", reporter=reporter)
            if holder is not None:
                holder["d"] = d
            return d.handle(42), tracker

    def test_failed_handback_is_recorded_and_retried_until_it_succeeds(self):
        tracker = StubTracker(make_issue())
        failures = [TalosError("gaia-mcp memory error"), TalosError("still down")]
        real = tracker.hand_off

        def flaky(number, status, assignee):
            if failures:
                raise failures.pop(0)
            real(number, status, assignee)

        tracker.hand_off = flaky
        d = dispatcher_mod.Dispatcher(make_agent(), tracker, "claude")
        d._hand_off(42, "failed", "title", "<p>x</p>", reason="interrupted")
        entry = sessions.get("odysseus", 42)
        self.assertEqual((entry["handoff_reason"], entry["pending_status"]), ("handoff_failed", d.agent.statuses["failed"]))
        self.assertEqual(d.retry_handoffs("test"), 0)           # fails again, stays pending
        self.assertEqual(sessions.get("odysseus", 42)["pending_tries"], 1)
        self.assertEqual(d.retry_handoffs("test"), 1)
        entry = sessions.get("odysseus", 42)
        self.assertIsNone(entry["pending_status"])
        self.assertEqual(entry["handoff_reason"], "interrupted")
        self.assertEqual(tracker.handoffs, [(d.agent.statuses["failed"], d.agent.handoff_to)])
        self.assertEqual(sessions.pending_handoffs("odysseus"), {})

    def test_run_shares_the_workspaces_memory(self):
        with mock.patch.dict(dispatcher_mod.memory.os.environ, {"CLAUDE_CONFIG_DIR": "cfg"}),                 mock.patch.object(dispatcher_mod, "WORKSPACE", Path("/srv/Pr4M")):
            self.dispatch(make_issue(), [result("needs_input")])
        self.assertEqual(self.memories[0], Path("cfg") / "projects" / "-srv-Pr4M" / "memory")

    def runtime_dispatch(self, after_entries, outcome="done"):
        """A run from a runtime copy whose `git status` reads after_entries once the run ends."""
        check = dispatcher_mod.runtime_check
        before = check.Snapshot("a" * 40, "", frozenset())
        after = check.Snapshot("a" * 40, "", frozenset(after_entries))
        snapshots = iter([before, after])
        log_file = Path(tempfile.mkdtemp()) / "run.json"
        log_file.write_text("{}", encoding="utf-8")

        def fake_run(cmd, env, agent, number, prompt, cwd=None):
            self.calls[-1]["prompt"] = prompt
            return result(outcome), log_file

        def fake_build(*args, **kwargs):
            self.calls.append(kwargs)
            return ["claude", "--model", args[2]]

        tracker = StubTracker(make_issue())
        with mock.patch.object(dispatcher_mod, "_runtime_copy", lambda: Path("rt")), \
                mock.patch.object(check, "snapshot", lambda copy: next(snapshots)), \
                mock.patch.object(check, "report", lambda copy, b, found: "the diff\n"), \
                mock.patch.object(check, "restore", mock.Mock(return_value=[])) as restore, \
                mock.patch.object(dispatcher_mod.runner, "run", fake_run), \
                mock.patch.object(dispatcher_mod.runner, "build_command", fake_build):
            outcome = dispatcher_mod.Dispatcher(make_agent(), tracker, "claude").handle(42)
        return outcome, tracker, restore, log_file.read_text(encoding="utf-8")

    def test_run_that_changed_the_runtime_copy_is_restored_and_blocked(self):
        outcome, tracker, restore, log_text = self.runtime_dispatch({(" M", "ai/lib/tests.py")})
        self.assertEqual(outcome, "blocked")
        self.assertEqual(tracker.comments, ["Agent Odysseus: changed the tooling in place"])
        self.assertEqual(tracker.handoffs[0][0], make_agent().statuses["blocked"])
        self.assertTrue(restore.called)
        self.assertIn("the diff", log_text)
        self.assertEqual(self.calls[0]["guard"], Path("rt"))     # the hook guards the same copy

    def test_run_that_left_the_runtime_copy_alone_ends_as_reported(self):
        outcome, tracker, restore, _ = self.runtime_dispatch(set(), outcome="needs_input")
        self.assertEqual(outcome, "needs_input")
        self.assertFalse(restore.called)

    def test_run_leases_a_slot_for_its_environment_and_releases_it(self):
        outcome, _ = self.dispatch(make_issue(), [result("needs_input")], max_parallel=2, test_slots=2)
        self.assertEqual(self.envs[0]["P4M_TEST_SLOT"], "1")
        self.assertEqual(outcome, "needs_input")

    def test_run_outside_gaia_leases_no_slot(self):
        self.dispatch(make_issue(project="A Prometheus"), [result("needs_input")],
                      projects={"A Gaia": "gaia", "A Prometheus": "prometheus"}, max_parallel=2, test_slots=2)
        self.assertNotIn("P4M_TEST_SLOT", self.envs[0])

    def test_prometheus_run_warms_its_checkouts_test_deps_first(self):
        self.dispatch(make_issue(project="A Prometheus"), [result("needs_input")],
                      projects={"A Gaia": "gaia", "A Prometheus": "prometheus"})
        self.assertEqual(self.warmed, [(42, self.tmp / "issue-42" / "prometheus")])    # under the prepared folder
        self.assertEqual(len(self.models), 1)

    def test_other_repos_are_not_warmed(self):
        self.dispatch(make_issue(project="A Gaia"), [result("needs_input")])
        self.assertEqual((self.warmed, len(self.models)), ([], 1))

    def test_a_failed_warm_up_still_starts_the_run(self):
        lines = []
        with mock.patch.object(dispatcher_mod.prometheus_warmup, "warm", REAL_WARM), \
                mock.patch.object(dispatcher_mod.prometheus_warmup, "check", return_value=(3, "")), \
                mock.patch.object(dispatcher_mod.prometheus_warmup, "prepare", return_value=(False, "npm failed")), \
                mock.patch.object(dispatcher_mod, "log", lambda text, agent=None: lines.append(text)):
            outcome, _ = self.dispatch(make_issue(project="A Prometheus"), [result("needs_input")],
                                       projects={"A Gaia": "gaia", "A Prometheus": "prometheus"})
        self.assertIn("preparing Prometheus test deps for #42", lines)
        self.assertTrue(any("npm failed" in l and "the run starts anyway" in l for l in lines))
        self.assertEqual((outcome, len(self.models)), ("needs_input", 1))

    def test_a_warm_up_that_raises_is_logged_and_the_run_still_starts(self):
        lines = []
        with mock.patch.object(dispatcher_mod.prometheus_warmup, "warm", REAL_WARM), \
                mock.patch.object(dispatcher_mod.prometheus_warmup, "check",
                                  side_effect=RuntimeError("docker hung")), \
                mock.patch.object(dispatcher_mod, "log", lambda text, agent=None: lines.append(text)):
            outcome, _ = self.dispatch(make_issue(project="A Prometheus"), [result("needs_input")],
                                       projects={"A Gaia": "gaia", "A Prometheus": "prometheus"})
        self.assertTrue(any("docker hung" in l and "the run starts anyway" in l for l in lines))
        self.assertEqual((outcome, len(self.models)), ("needs_input", 1))

    def test_repo_settings_reach_the_build_command_of_that_repo_only(self):
        repo_settings = {"prometheus": {"env": {"BASH_MAX_TIMEOUT_MS": "1000000"}}}
        projects = {"A Gaia": "gaia", "A Prometheus": "prometheus"}
        orig = dispatcher_mod.Dispatcher.__init__

        def init(self, *a, **k):
            orig(self, *a, repo_settings=repo_settings, **k)

        with mock.patch.object(dispatcher_mod.Dispatcher, "__init__", init):
            self.dispatch(make_issue(project="A Prometheus"), [result("needs_input")], projects=projects)
            self.dispatch(make_issue(project="A Gaia"), [result("needs_input")], projects=projects)
        self.assertEqual(self.extras[0], repo_settings["prometheus"])
        self.assertIsNone(self.extras[1])

    def test_single_worker_leases_no_slot(self):
        self.dispatch(make_issue(), [result("needs_input")], max_parallel=1, test_slots=2)
        self.assertNotIn("P4M_TEST_SLOT", self.envs[0])

    def feedback_agent(self):
        return dict(actions={"feedback": make_agent().actions["feedback"]})

    def test_usage_limit_pauses_and_requeues_without_counting_an_iteration(self):
        reset = dispatcher_mod._now() + timedelta(hours=3)
        limit = {"is_error": True, "subtype": "success", "session_id": "s1",
                 "result": f"Claude AI usage limit reached|{int(reset.timestamp())}"}
        d_holder = {}
        outcome, tracker = self.dispatch(make_issue(), [limit], holder=d_holder)
        self.assertEqual(outcome, policy.LIMITED)
        self.assertEqual(tracker.handoffs, [])
        self.assertEqual(tracker._issue["assignee"], AGENT_ID)
        self.assertEqual(sessions.get("odysseus", 42)["runs"], 0)
        self.assertEqual(run_log.recent(1)[0]["outcome"], policy.LIMITED)
        self.assertGreater(d_holder["d"]._pauses.of("claude").until, reset)
        self.assertEqual(len(tracker.comments), 1)   # 3h pause is longer than the 1h default

    def new_dispatcher(self, **agent_overrides):
        return dispatcher_mod.Dispatcher(make_agent(**agent_overrides), StubTracker(make_issue()), "claude")

    def test_idle_sweep_runs_at_most_every_interval_and_survives_errors(self):
        calls = []

        def sweep():
            calls.append(1)
            raise OSError("docker down")
        d = dispatcher_mod.Dispatcher(make_agent(), StubTracker(make_issue()), "claude", idle_free=sweep)
        d.free_idle(now=1000)
        d.free_idle(now=1000 + d.IDLE_SWEEP_SECONDS - 1)
        d.free_idle(now=1000 + d.IDLE_SWEEP_SECONDS)
        self.assertEqual(len(calls), 2)

    def test_workers_hitting_a_limit_together_make_one_pause_and_one_comment(self):
        reset = dispatcher_mod._now() + timedelta(hours=3)
        limit = {"is_error": True, "subtype": "success", "session_id": "s1",
                 "result": f"Claude AI usage limit reached|{int(reset.timestamp())}"}
        d = self.new_dispatcher()
        outcomes = []
        with mock.patch.object(dispatcher_mod.runner, "run", lambda *a, **k: (limit, Path("log.json"))),                 mock.patch.object(dispatcher_mod.runner, "build_command", lambda *a, **k: ["claude", "--model", "m"]):
            threads = [threading.Thread(target=lambda n=n: outcomes.append(d.handle(n))) for n in (41, 42, 43)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
        self.assertEqual(outcomes, [policy.LIMITED] * 3)
        self.assertEqual(len(d.tracker.comments), 1)
        self.assertEqual(d._pauses.of("claude")._streak, 1)

    def test_a_limited_issue_goes_back_to_the_front(self):
        d = self.new_dispatcher()
        d.submit(1, "a")
        d.submit(2, "b")
        first = d._queue.get(d._rank)
        d._queue.put(None, first, front=True)
        d.submit(3, "c")
        self.assertEqual([d._queue.get(d._rank)[0] for _ in range(3)], [first[0], 2, 3])

    def test_queue_order_uses_the_priority_at_pop_time(self):
        d = self.new_dispatcher()
        calls = []
        d.tracker.issue = lambda n: calls.append(n) or make_issue(priority="low" if n == 1 else "medium")
        d.submit(1, "a")
        d.submit(2, "b")
        self.assertEqual(calls, [])                      # nothing is read when queueing
        d.tracker.issue = lambda n: make_issue(priority="blocker" if n == 1 else "low")
        self.assertEqual(d._queue.get(d._rank)[0], 1)    # raised while it waited

    def test_warm_session_is_resumed_and_run_cost_is_incremental(self):
        recent = dispatcher_mod._iso(dispatcher_mod._now() - timedelta(minutes=10))
        sessions.update("odysseus", 42, session_id="s1", session_cost_usd=1.46, last_ended_at=recent)
        reply = result("needs_input", session="s1")
        reply["total_cost_usd"] = 1.67
        self.dispatch(make_issue(status="feedback"), [reply], **self.feedback_agent())
        self.assertEqual(self.calls[0]["resume"], "s1")
        run = run_log.recent(1)[0]
        self.assertAlmostEqual(run["cost_usd"], 0.21)
        self.assertAlmostEqual(run["session_cost_usd"], 1.67)
        self.assertEqual(run["resumed"], 1)
        self.assertEqual(sessions.get("odysseus", 42)["session_cost_usd"], 1.67)

    def test_cold_session_starts_fresh_with_catch_up(self):
        old = dispatcher_mod._iso(dispatcher_mod._now() - timedelta(hours=3))
        sessions.update("odysseus", 42, session_id="s1", session_cost_usd=1.46, last_ended_at=old)
        reply = result("needs_input", session="s2")
        reply["total_cost_usd"] = 0.30
        self.dispatch(make_issue(status="feedback"), [reply], **self.feedback_agent())
        self.assertIsNone(self.calls[0]["resume"])
        self.assertIn("not resumed", self.calls[0]["prompt"])
        self.assertAlmostEqual(run_log.recent(1)[0]["cost_usd"], 0.30)
        self.assertEqual(sessions.get("odysseus", 42)["session_id"], "s2")

    def test_runner_without_sessions_starts_warm_issues_cold_with_catch_up(self):
        recent = dispatcher_mod._iso(dispatcher_mod._now() - timedelta(minutes=10))
        sessions.update("odysseus", 42, session_id="s1", session_cost_usd=1.46, last_ended_at=recent)
        cold = dispatcher_mod.runner.LocalRunner()
        cold.resumable = False
        with mock.patch.object(dispatcher_mod.runner, "for_agent", lambda agent: cold):
            self.dispatch(make_issue(status="feedback"), [result("needs_input", session="s2")],
                          **self.feedback_agent())
        self.assertIsNone(self.calls[0]["resume"])
        self.assertIn("not resumed", self.calls[0]["prompt"])

    def test_an_orchestrators_action_runs_once_instead_of_the_status_action(self):
        sessions.update("odysseus", 42, next_action="merge_conflict")
        actions = {"new": Action("Work #{issue}"), "merge_conflict": Action("Resolve the conflict on #{issue}")}
        self.dispatch(make_issue(status="new"), [result("needs_input")], actions=actions)
        self.assertEqual(self.calls[0]["prompt"], "Resolve the conflict on #42")
        self.assertEqual(sessions.get("odysseus", 42)["next_action"], "")     # used by this run only

    def test_an_orchestrators_action_is_dropped_when_the_issue_is_not_run(self):
        sessions.update("odysseus", 42, next_action="merge_conflict")
        actions = {"new": Action("Work #{issue}"), "merge_conflict": Action("Resolve #{issue}")}
        self.dispatch(make_issue(status="new", assignee="someone-else"), [], actions=actions)
        self.assertEqual((self.calls, sessions.get("odysseus", 42)["next_action"]), ([], ""))

    def test_new_status_never_gets_catch_up_text(self):
        self.dispatch(make_issue(status="new"), [result("needs_input")])
        self.assertNotIn("not resumed", self.calls[0]["prompt"])

    def test_run_is_recorded_and_closed(self):
        self.dispatch(make_issue(), [result("needs_input")])
        run = run_log.recent(1)[0]
        self.assertEqual((run["issue"], run["iteration"], run["model"], run["outcome"]),
                         (42, 1, "sonnet", "needs_input"))
        self.assertIsNotNone(run["ended_at"])
        self.assertEqual(sessions.get("odysseus", 42)["running"], 0)

    def test_run_works_in_the_issue_workspace(self):
        self.dispatch(make_issue(), [result("needs_input")])
        self.assertEqual(self.cwds[0].name, "issue-42")
        self.assertEqual(self.envs[0]["P4M_WORKSPACE"], str(self.cwds[0]))

    def test_workspace_failure_becomes_failed_run(self):
        tracker = StubTracker(make_issue())

        def refuse(*a):
            raise dispatcher_mod.runner.workspaces.WorkspaceError("branch is checked out elsewhere")

        with mock.patch.object(dispatcher_mod.runner.workspaces, "ensure", refuse):
            outcome = dispatcher_mod.Dispatcher(make_agent(), tracker, "claude").handle(42)
        self.assertEqual(outcome, "failed")
        self.assertEqual(tracker.handoffs, [("pending", "1")])
        self.assertEqual(self.reason(), "talos_error")

    def test_branch_checked_out_elsewhere_hands_back_without_a_run(self):
        tracker = StubTracker(make_issue())

        def refuse(*a):
            raise dispatcher_mod.runner.workspaces.BranchCheckedOut("claude-issue-42", "D:/ws/gaia")

        with mock.patch.object(dispatcher_mod.runner.workspaces, "ensure", refuse):
            outcome = dispatcher_mod.Dispatcher(make_agent(), tracker, "claude").handle(42)
        self.assertEqual(outcome, "needs_input")
        self.assertEqual(tracker.handoffs, [("feedback", "1")])
        self.assertIn("checked out elsewhere", tracker.comments[0])
        state = sessions.get("odysseus", 42)
        self.assertEqual((state["runs"], state["handoff_reason"]), (0, "branch_checked_out"))   # no run, no iteration
        self.assertEqual(json.loads(state["handoff_detail"])["branch"], "claude-issue-42")
        self.assertEqual(json.loads(state["handoff_detail"])["repo"], "gaia")

    def test_context_pack_is_built_for_the_issues_repo_in_its_workspace(self):
        seen = {}

        def fake_run(cmd, **kw):
            seen.update(cmd=cmd, cwd=kw["cwd"], env=kw["env"])
            return mock.Mock(returncode=0, stdout="PACK")

        with mock.patch.object(dispatcher_mod.runner.subprocess, "run", fake_run):
            self.assertEqual(dispatcher_mod.runner.context_pack(42, "prometheus", Path("ws/issue-42")), "PACK")
        self.assertEqual(seen["cmd"][-4:], ["context", "42", "--repo", "prometheus"])
        self.assertEqual(seen["cwd"], Path("ws/issue-42"))
        self.assertEqual(seen["env"]["P4M_WORKSPACE"], str(Path("ws/issue-42")))

    def test_a_failed_context_pack_is_logged_and_empty(self):
        with mock.patch.object(dispatcher_mod.runner.subprocess, "run",
                               return_value=mock.Mock(returncode=1, stdout="")), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertEqual(dispatcher_mod.runner.context_pack(42, "hermes", Path("ws/issue-42")), "")
        self.assertIn("no hermes context pack for #42: ai context exit 1", err.getvalue())

    def context_pack_failure(self, error):
        with mock.patch.object(dispatcher_mod.runner.subprocess, "run", side_effect=error), \
                mock.patch.object(dispatcher_mod.runner.time, "monotonic", side_effect=[100.0, 412.4]), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertEqual(dispatcher_mod.runner.context_pack(42, "ares", Path("ws/issue-42")), "")
        return err.getvalue().strip()

    def test_a_context_pack_that_times_out_is_logged_with_its_time_and_limit(self):
        self.assertEqual(self.context_pack_failure(subprocess.TimeoutExpired(["ai"], 300)),
                         "talos: no ares context pack for #42: ai context still running after 312s (limit 300s)")

    def test_a_context_pack_that_cannot_start_is_logged_with_the_error(self):
        self.assertEqual(self.context_pack_failure(OSError("no python")),
                         "talos: no ares context pack for #42: no python")

    def test_the_whole_context_pack_output_is_returned(self):
        out = "\n".join(["x"] * 1000)
        with mock.patch.object(dispatcher_mod.runner.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=out)):
            self.assertEqual(dispatcher_mod.runner.context_pack(42, "prometheus", Path("ws/issue-42")), out)

    def packs_built(self, issue, outcomes, **agent):
        packs = []
        with mock.patch.object(dispatcher_mod.runner, "context_pack", lambda *a: packs.append(a) or "PACK"):
            self.dispatch(issue, outcomes, **agent)
        return packs

    def test_a_resumed_session_gets_no_context_pack(self):
        recent = dispatcher_mod._iso(dispatcher_mod._now() - timedelta(minutes=10))
        sessions.update("odysseus", 42, session_id="s1", session_cost_usd=1.46, last_ended_at=recent)
        packs = self.packs_built(make_issue(status="feedback"), [result("needs_input", session="s1")],
                                 **self.feedback_agent())
        self.assertEqual((self.calls[0]["resume"], packs), ("s1", []))
        self.assertNotIn("PACK", self.calls[0]["prompt"])

    def test_a_run_without_a_workspace_folder_gets_no_context_pack(self):
        with mock.patch.object(dispatcher_mod.runner.LocalRunner, "prepare", lambda self, number, repo: None):
            packs = self.packs_built(make_issue(), [result("needs_input")])
        self.assertEqual((packs, len(self.models)), ([], 1))

    def test_every_repos_fresh_run_gets_its_context_pack(self):
        packs = []

        def fake_pack(number, repo, folder):
            packs.append((number, repo, folder))
            return f"== {repo} pack"

        projects = {"A Gaia": "gaia", "A Prometheus": "prometheus"}
        with mock.patch.object(dispatcher_mod.runner, "context_pack", fake_pack):
            self.dispatch(make_issue(project="A Prometheus"), [result("needs_input")], projects=projects)
            self.dispatch(make_issue(project="A Gaia"), [result("needs_input")], projects=projects)
        self.assertEqual(packs, [(42, "prometheus", self.tmp / "issue-42"), (42, "gaia", self.tmp / "issue-42")])
        self.assertTrue(self.calls[0]["prompt"].endswith("== prometheus pack"))
        self.assertTrue(self.calls[1]["prompt"].endswith("== gaia pack"))

    def test_runner_exception_becomes_failed_run(self):
        tracker = StubTracker(make_issue())

        def boom(*a, **k):
            raise OSError("claude.exe missing")

        with mock.patch.object(dispatcher_mod.runner, "run", boom):
            outcome = dispatcher_mod.Dispatcher(make_agent(), tracker, "claude").handle(42)
        self.assertEqual(outcome, "failed")
        self.assertEqual(run_log.recent(1)[0]["outcome"], "failed")
        self.assertEqual(tracker.handoffs, [("pending", "1")])

    def test_pickup_moves_new_issue_to_in_progress_before_claude(self):
        _, tracker = self.dispatch(make_issue(status="new"), [result("needs_input")], pickup_status="in_progress")
        self.assertEqual(tracker.statuses, ["in_progress"])

    def test_pickup_leaves_in_progress_alone(self):
        _, tracker = self.dispatch(make_issue(status="in_progress"), [result("needs_input")],
                                   pickup_status="in_progress",
                                   actions={"in_progress": make_agent().actions["new"]})
        self.assertEqual(tracker.statuses, [])

    def test_no_pickup_status_configured(self):
        _, tracker = self.dispatch(make_issue(status="new"), [result("needs_input")])
        self.assertEqual(tracker.statuses, [])

    def test_limit_does_not_mark_in_progress(self):
        sessions.update("odysseus", 42, runs=10)
        _, tracker = self.dispatch(make_issue(status="new"), [], pickup_status="in_progress")
        self.assertEqual(tracker.statuses, [])

    def test_complex_issue_runs_on_opus(self):
        self.dispatch(make_issue(complexity="complex"), [result("needs_input")])
        self.assertEqual(self.models, ["opus"])

    def reason(self):
        return sessions.get("odysseus", 42)["handoff_reason"]

    def test_agent_outcomes_record_their_reason(self):
        self.dispatch(make_issue(), [result("needs_input")])
        self.assertEqual(self.reason(), "agent_needs_input")
        self.assertTrue(sessions.get("odysseus", 42)["handoff_at"])
        self.dispatch(make_issue(), [result("blocked")])
        self.assertEqual(self.reason(), "agent_blocked")

    def test_escalation_at_the_top_model_is_agent_needs_input(self):
        self.dispatch(make_issue(complexity="complex"), [result("escalate")])
        self.assertEqual(self.reason(), "agent_needs_input")

    def test_budget_stops_record_their_reason(self):
        self.dispatch(make_issue(), [{"is_error": True, "subtype": "error_max_turns", "num_turns": 5}])
        self.assertEqual(self.reason(), "turn_budget")
        self.dispatch(make_issue(), [{"is_error": True, "subtype": "error_max_budget_usd"}])
        self.assertEqual(self.reason(), "cost_budget")

    def test_claude_error_and_missing_outcome_are_run_error(self):
        self.dispatch(make_issue(), [{"is_error": True, "subtype": "exit 1", "result": "boom"}])
        self.assertEqual(self.reason(), "run_error")
        self.dispatch(make_issue(), [{"subtype": "success", "result": "hi"}])
        self.assertEqual(self.reason(), "run_error")

    def test_exception_around_the_runner_is_talos_error(self):
        tracker = StubTracker(make_issue())

        def boom(*a, **k):
            raise RuntimeError("no claude")

        with mock.patch.object(dispatcher_mod.runner, "run", boom):
            dispatcher_mod.Dispatcher(make_agent(), tracker, "claude").handle(42)
        self.assertEqual(self.reason(), "talos_error")

    def test_iteration_limit_records_its_reason(self):
        sessions.update("odysseus", 42, runs=10)
        self.dispatch(make_issue(), [])
        self.assertEqual(self.reason(), "iteration_limit")

    def test_done_still_assigned_is_not_handed_back(self):
        self.dispatch(make_issue(), [result("done")])
        self.assertEqual(self.reason(), "not_handed_back")

    def test_review_run_still_with_the_agent_is_handed_back_by_talos(self):
        called = []
        tracker_holder = {}

        def handoff(env, issue, to=None):
            called.append(issue)
            tracker_holder["t"]._issue["assignee"] = "1"
            tracker_holder["t"]._issue["status"] = "in_review"

        orig = StubTracker.__init__

        def init(t, issue):
            orig(t, issue)
            tracker_holder["t"] = t

        with mock.patch.object(StubTracker, "__init__", init), \
                mock.patch.object(dispatcher_mod.pr_handoff, "ai_handoff", handoff):
            self.dispatch(make_issue(status="in_review"), [result("done")], pickup_status="in_progress", actions=REVIEW_ACTIONS)
        self.assertEqual(called, [42])
        self.assertNotEqual(self.reason(), "not_handed_back")

    def test_review_run_that_cannot_be_handed_back_is_flagged(self):
        with mock.patch.object(dispatcher_mod.pr_handoff, "ai_handoff", side_effect=TalosError("down")):
            self.dispatch(make_issue(status="in_review"), [result("done")], pickup_status="in_progress",
                          actions=REVIEW_ACTIONS)
        self.assertEqual(self.reason(), "not_handed_back")

    def test_done_left_in_the_pickup_status_is_not_handed_back(self):
        tracker = StubTracker(make_issue(status="in_progress", assignee="1"))
        d = dispatcher_mod.Dispatcher(make_agent(pickup_status="in_progress"), tracker, "claude")
        d._check_handed_back(42, "log.json")
        self.assertEqual(self.reason(), "not_handed_back")

    def test_pickup_remembers_the_status_before(self):
        issue = make_issue(status="in_review")
        d = dispatcher_mod.Dispatcher(make_agent(pickup_status="in_progress"), StubTracker(issue), "claude")
        d._mark_picked_up(issue)
        self.assertEqual((issue["status"], issue["status_before_pickup"]), ("in_progress", "in_review"))

    def test_interrupted_run_records_its_reason(self):
        sessions.update("odysseus", 42, running=True)
        tracker = StubTracker(make_issue())
        dispatcher_mod.Dispatcher(make_agent(), tracker, "claude").recover_interrupted()
        self.assertEqual(self.reason(), "interrupted")

    def test_needs_input_hands_off_as_feedback(self):
        outcome, tracker = self.dispatch(make_issue(), [result("needs_input")])
        self.assertEqual(outcome, "needs_input")
        self.assertEqual(tracker.handoffs, [("feedback", "1")])

    def test_escalation_reruns_on_opus_and_counts_both_runs(self):
        self.dispatch(make_issue(complexity="simple"), [result("escalate"), result("needs_input")])
        self.assertEqual(self.models, ["sonnet", "opus"])
        self.assertEqual(sessions.get("odysseus", 42)["runs"], 2)
        self.assertTrue(sessions.get("odysseus", 42)["escalated"])

    def test_limit_stops_before_running_claude(self):
        sessions.update("odysseus", 42, runs=10)
        outcome, tracker = self.dispatch(make_issue(), [])
        self.assertEqual(outcome, "limit")
        self.assertEqual(self.models, [])
        self.assertEqual(tracker.handoffs, [("pending", "1")])
        self.assertIn("needs manual intervention", tracker.comments[0])

    def test_tenth_run_is_allowed_eleventh_is_not(self):
        sessions.update("odysseus", 42, runs=9)
        self.dispatch(make_issue(), [result("needs_input")])
        self.assertEqual(len(self.models), 1)
        outcome, _ = self.dispatch(make_issue(), [])
        self.assertEqual(outcome, "limit")

    def test_crash_hands_off_as_failed(self):
        outcome, tracker = self.dispatch(make_issue(), [{"is_error": True, "subtype": "exit 1", "result": "boom"}])
        self.assertEqual(outcome, "failed")
        self.assertEqual(tracker.handoffs, [("pending", "1")])

    def ship_agent(self):
        return dict(ship_prompt="Ship #{issue} in {repo}. Note: {handoff}")

    def test_ready_to_ship_starts_a_fresh_ship_session(self):
        outcome, _ = self.dispatch(make_issue(), [result("ready_to_ship", handoff="files a, b"),
                                                  result("needs_input", session="s2")], **self.ship_agent())
        self.assertEqual(outcome, "needs_input")
        self.assertEqual(self.calls[1], {"prompt": "Ship #42 in gaia. Note: files a, b", "resume": None,
                                         "limits": (0, 0.0)})
        self.assertEqual(self.models, ["sonnet", "sonnet"])
        state = sessions.get("odysseus", 42)
        self.assertEqual((state["runs"], state["session_id"]), (2, "s2"))

    def test_ship_session_uses_the_engine_ship_prompt(self):
        settings = {"claude": {"ship_prompt": "Engine ship #{issue}: {handoff}"}}
        self.dispatch(make_issue(), [result("ready_to_ship", handoff="notes"), result("needs_input", session="s2")],
                      ship_prompt="Top ship #{issue}: {handoff}", engine_settings=settings)
        self.assertEqual(self.calls[1]["prompt"], "Engine ship #42: notes")

    def test_engine_ship_prompt_alone_is_enough_to_ship(self):
        settings = {"claude": {"ship_prompt": "Engine ship #{issue}: {handoff}"}}
        outcome, _ = self.dispatch(make_issue(), [result("ready_to_ship", handoff="notes"),
                                                  result("needs_input", session="s2")], engine_settings=settings)
        self.assertEqual(outcome, "needs_input")
        self.assertEqual(self.calls[1]["prompt"], "Engine ship #42: notes")

    def test_ship_session_may_not_ask_to_ship_again(self):
        outcome, tracker = self.dispatch(make_issue(), [result("ready_to_ship"), result("ready_to_ship")],
                                         **self.ship_agent())
        self.assertEqual(outcome, "failed")
        self.assertEqual(len(self.models), 2)
        self.assertEqual(tracker.handoffs, [("pending", "1")])

    def test_ready_to_ship_without_ship_prompt_is_failed(self):
        outcome, _ = self.dispatch(make_issue(), [result("ready_to_ship")])
        self.assertEqual(outcome, "failed")
        self.assertEqual(len(self.models), 1)

    def test_limits_follow_the_model(self):
        self.dispatch(make_issue(complexity="complex"), [result("needs_input")], max_turns=80,
                      limits_by_model={"opus": {"maxTurns": 150, "maxBudgetUsd": 15}})
        self.assertEqual(self.calls[0]["limits"], (150, 15.0))

    def test_agent_env_reaches_claude(self):
        self.dispatch(make_issue(), [result("needs_input")], env={"CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1"})
        self.assertEqual(self.envs[0]["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"], "1")

    def test_done_still_assigned_is_flagged(self):
        outcome, tracker = self.dispatch(make_issue(), [result("done")])
        self.assertEqual(tracker.handoffs, [("pending", "1")])


    def held_dispatcher(self, tracker, **agent):
        queued = []
        with mock.patch.object(dispatcher_mod.runner, "context_pack", lambda n, repo, folder: ""):
            d = dispatcher_mod.Dispatcher(make_agent(**agent), tracker, "claude")
        d.submit = lambda number, source, reconcile=False: queued.append(number)
        return d, queued

    def test_issue_waits_on_an_unfinished_dependency_then_is_released(self):
        tracker = StubTracker(make_issue(dependsOn=[7]))
        tracker.dependencies = {7: "in_review"}
        d, queued = self.held_dispatcher(tracker)
        self.assertEqual(d.handle(42), "held")
        self.assertEqual(d.handle(42), "held")
        self.assertEqual(len(tracker.comments), 1)          # "waiting on #7" is not repeated
        self.assertIn("#7", tracker.comments[0])
        self.assertEqual(sessions.get("odysseus", 42), {})   # no run, no iteration
        d.release_held("status changed", 7)
        self.assertEqual(queued, [])                         # still in review: stays held
        tracker.dependencies = {7: "done"}
        d.release_held("status changed", 7)
        self.assertEqual(queued, [42])

    def test_status_event_is_handed_to_the_release_worker(self):
        d, queued = self.held_dispatcher(StubTracker(make_issue(dependsOn=[7])))
        d.on_event({"eventName": "issue.status.changed", "meta": {"issueNumber": 7}})
        self.assertTrue(d._releases.empty())                 # nothing is held: no re-check is queued
        d.handle(42)                                         # held; queues a re-check of its dependency
        d._releases.get_nowait()
        d.on_event({"eventName": "issue.status.changed", "meta": {"issueNumber": 7}})
        self.assertEqual(d._releases.get_nowait(), 7)        # nothing read from Gaia on the listener thread

    def test_unreadable_dependency_is_held_without_a_comment(self):
        tracker = StubTracker(make_issue(dependsOn=[7]))
        tracker.unreadable = True
        d, queued = self.held_dispatcher(tracker)
        self.assertEqual(d.handle(42), "held")
        self.assertEqual(tracker.comments, [])
        self.assertTrue(d._deps.is_held(42))
        tracker.unreadable = False
        tracker.dependencies = {7: "done"}
        d.release_held("status changed", 99)                 # any status change retries an unreadable one
        self.assertEqual(queued, [42])

    def test_release_rechecks_only_issues_that_depend_on_the_changed_one(self):
        tracker = StubTracker(make_issue(dependsOn=[7]))
        tracker.dependencies = {7: "in_review"}
        d, queued = self.held_dispatcher(tracker)
        d.handle(42)
        tracker.dependencies = {7: "done"}
        tracker.read = []
        d.release_held("status changed", 99)
        self.assertEqual((queued, tracker.read), ([], []))   # #99 is not one of #42's dependencies
        d.release_held("reconnect")
        self.assertEqual(queued, [42])

    def test_dependency_done_statuses_come_from_config(self):
        tracker = StubTracker(make_issue(dependsOn=[7]))
        tracker.dependencies = {7: "Merged"}
        d, queued = self.held_dispatcher(tracker, dependency_done_statuses=("merged",))
        self.assertEqual(d._deps.unmet([7], {7: "Merged"}), [])
        self.assertEqual(d._deps.unmet([7], {7: "done"}), [7])   # the default list is replaced

    def test_held_issue_that_is_no_longer_actionable_is_logged_and_dropped(self):
        tracker = StubTracker(make_issue(dependsOn=[7]))
        tracker.dependencies = {7: "in_review"}
        d, queued = self.held_dispatcher(tracker)
        d.handle(42)
        tracker._issue["assignee"] = "someone-else"
        tracker.dependencies = {7: "done"}
        with mock.patch.object(dispatcher_mod, "log") as log:
            self.assertIsNone(d.handle(42))
        self.assertFalse(d._deps.is_held(42))
        self.assertIn("left the held set", log.call_args[0][0])

    def test_issue_held_by_the_worker_stays_held_on_reconcile_and_is_released(self):
        tracker = StubTracker(make_issue(dependsOn=[7]))
        tracker.dependencies = {7: "in_review"}
        d, queued = self.held_dispatcher(tracker)
        d.handle(42)
        tracker._issue["modifiedUser"] = AGENT_ID           # the "waiting on" comment made the agent the modifier
        self.assertEqual(d.handle(42, reconcile=True), "held")
        self.assertTrue(d._deps.is_held(42))
        tracker.dependencies = {7: "done"}
        d.release_held("reconnect")
        self.assertEqual(queued, [42])

    def test_held_set_survives_a_new_dispatcher(self):
        tracker = StubTracker(make_issue(dependsOn=[7]))
        tracker.dependencies = {7: "in_review"}
        d, _ = self.held_dispatcher(tracker)
        d.handle(42)
        tracker._issue["modifiedUser"] = AGENT_ID
        d2, queued = self.held_dispatcher(tracker)
        self.assertTrue(d2._deps.is_held(42))
        self.assertEqual(d2.handle(42, reconcile=True), "held")
        self.assertEqual(len(tracker.comments), 1)          # the waiting set is not commented again
        tracker.dependencies = {7: "done"}
        d2.release_held("reconnect")
        self.assertEqual(queued, [42])

    def test_released_issue_leaves_the_saved_held_set(self):
        tracker = StubTracker(make_issue(dependsOn=[7]))
        tracker.dependencies = {7: "in_review"}
        d, _ = self.held_dispatcher(tracker)
        d.handle(42)
        tracker._issue["assignee"] = "someone-else"
        d.handle(42)
        d2, _ = self.held_dispatcher(tracker)
        self.assertFalse(d2._deps.is_held(42))

    def test_unknown_issue_last_changed_by_a_stranger_is_still_skipped_on_reconcile(self):
        tracker = StubTracker(make_issue(dependsOn=[7], modifiedUser="stranger"))
        tracker.dependencies = {7: "in_review"}
        d, _ = self.held_dispatcher(tracker)
        self.assertIsNone(d.handle(42, reconcile=True))
        self.assertFalse(d._deps.is_held(42))

    def test_dependency_done_at_start_runs_normally(self):
        tracker_issue = make_issue(dependsOn=[7])
        outcome, tracker = self.dispatch_with_dependencies(tracker_issue, {7: "done"})
        self.assertEqual(outcome, "needs_input")

    def dispatch_with_dependencies(self, issue, dependencies):
        original = StubTracker.__init__

        def init(tracker, i):
            original(tracker, i)
            tracker.dependencies = dependencies

        with mock.patch.object(StubTracker, "__init__", init):
            return self.dispatch(issue, [result("needs_input")])


if __name__ == "__main__":
    unittest.main()
