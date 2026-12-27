"""Unit tests for Agamemnon's triage sessions: the decision (premise, repeats, daily cost), the session's end (resolved,
to the owner), recovery after a restart, and where the orchestrator offers incidents (handbacks, merges, conflicts).
Run: python -m unittest discover -s tests"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import db, engines, registry, sessions  # noqa: E402
from lib.config import TalosError  # noqa: E402
from lib.policy import RunLimits  # noqa: E402
from lib.usage_pause import UsagePauses  # noqa: E402
from lib.agamemnon import journal, limits, premise, triage  # noqa: E402
from lib.orchestrator import policy  # noqa: E402
from lib.orchestrator.keeper import BranchKeeper  # noqa: E402
from lib.orchestrator.merging import MergeSweeper  # noqa: E402
from lib.orchestrator.worker import Orchestrator  # noqa: E402

OWNER, WORKER_ID, MY_ID = "7", "50", "60"
NOW = "2026-10-31T10:00:00+05:00"
RETRY = registry.AUTO_RETRY_REASONS


def an_issue(number=5, **fields):
    base = {"number": number, "project": "A Gaia", "milestone": "aga-v1", "status": "feedback", "assignee": OWNER,
            "modifiedUser": WORKER_ID, "priority": "medium", "type": "story", "dependsOn": []}
    return {**base, **fields}


class FakeTracker:
    def __init__(self, issues):
        self.issues = {i["number"]: dict(i) for i in issues}
        self.comments, self.handed = [], []

    def project_ids(self):
        return {"A Gaia": "1"}

    def assigned_issue_numbers(self, project_id, user_id):
        return [n for n, i in self.issues.items() if i["assignee"] == user_id]

    def issues_in(self, project, prefix, skip_statuses=()):
        return [dict(i) for i in self.issues.values() if i.get("status") not in skip_statuses]

    def issue(self, number):
        return dict(self.issues[number])

    def statuses_of(self, numbers):
        return {n: self.issues[n]["status"] for n in numbers}

    def assign(self, number, assignee):
        self.issues[number]["assignee"] = assignee

    def hand_off(self, number, status, assignee):
        self.issues[number].update(status=status, assignee=assignee)
        self.handed.append((number, status, assignee))

    def comment(self, number, title, body):
        self.comments.append((number, title, body))


class TriageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        patcher = mock.patch.object(db, "DB_FILE", self.tmp / "talos.db")
        patcher.start()
        self.addCleanup(patcher.stop)
        for where in ("lib.agamemnon.triage.log", "lib.orchestrator.worker.log", "lib.orchestrator.merging.log",
                      "lib.orchestrator.keeper.log"):
            patcher = mock.patch(where)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.tracker = FakeTracker([an_issue(), an_issue(6, status="in_review", assignee=MY_ID)])
        self.launched = []
        self.answer = {"session_id": "s", "total_cost_usd": 0.5,
                       "structured_output": {"outcome": "resolved", "summary": "re-ran CI"}}
        self.log_file = None

    def settings(self, **changes):
        return registry.Orchestration(worker="odysseus", **{"aga_triage": True, **changes})

    def triage(self, **changes):
        agent = SimpleNamespace(name="agamemnon", display_name="Agent Agamemnon", orchestration=self.settings(**changes))
        return triage.Triage(agent, self.tracker, MY_ID, [OWNER], premise.load(), self.launch,
                             run_log=lambda n: self.log_file, in_flight=lambda: [8], now=lambda: NOW,
                             background=False)

    def launch(self, text, model, incident, issue):
        self.launched.append((text, model, incident, issue))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer, None

    # -- deciding --------------------------------------------------------------------------

    def test_an_incident_in_the_premise_runs_a_session_and_is_resolved(self):
        decision = self.triage().offer(5, triage.MERGE, None, "CI failed again after one re-run: build", pr=77)
        self.assertTrue(decision.taken)
        text, model, incident, issue = self.launched[0]
        self.assertEqual((model, issue), ("sonnet", 5))
        self.assertIn("type `ci_failed`", text)
        self.assertIn('"pr": 77', text)
        self.assertIn('"inFlight"', text)
        row = journal.incident(incident)
        self.assertEqual((row["type"], row["source"], row["model"], row["outcome"], row["cost_usd"]),
                         ("ci_failed", "merge", "sonnet", "resolved", 0.5))
        self.assertTrue(row["closed_at"])
        self.assertEqual([c[1] for c in self.tracker.comments],
                         ["Agent Agamemnon: triaging a ci_failed incident",
                          f"Agent Agamemnon: incident {incident} resolved"])
        self.assertEqual(journal.cost_on(NOW[:10]), 0.5)

    def test_a_merge_conflict_runs_on_opus(self):
        self.triage().offer(6, triage.CONFLICT, None, "merge conflict: PR gaia#77 conflicts with its base")
        self.assertEqual(self.launched[0][1], "opus")

    def test_outside_the_premise_is_declined_and_recorded(self):
        decision = self.triage().offer(5, triage.HANDBACK, "failed", "the run failed", since=NOW)
        self.assertFalse(decision.taken)
        self.assertIn("'other' is outside", decision.note)
        self.assertEqual(self.launched, [])
        [row] = journal.incidents(issue=5)
        self.assertEqual((row["type"], row["outcome"], row["model"]), ("other", "declined", None))
        # the same handback is decided once: nothing more to say on the next sweep
        self.assertIsNone(self.triage().offer(5, triage.HANDBACK, "failed", "the run failed", since=NOW).note)

    def test_the_run_log_feeds_the_classifier(self):
        self.log_file = self.tmp / "run.json"
        self.log_file.write_text(json.dumps({"session_id": "x", "result": "error: Cannot connect to the Docker "
                                                                          "daemon at unix:///var/run/docker.sock",
                                             "structured_output": {"summary": "tests could not start"}}),
                                 encoding="utf-8")
        self.triage().offer(5, triage.HANDBACK, "blocked", "", since=NOW)
        self.assertEqual(journal.incidents(issue=5)[0]["type"], "docker_down")

    def test_a_base_test_handback_is_triaged_with_its_failing_tests(self):
        detail = json.dumps({"failingTests": ["AppUi::Avatar shows initials"]})
        self.log_file = self.tmp / "run.json"
        self.log_file.write_text(json.dumps({"session_id": "x", "result": "Killed\nmerge conflict",
                                             "structured_output": {"summary": "blocked on a test outside my diff"}}),
                                 encoding="utf-8")
        decision = self.triage().offer(5, triage.HANDBACK, "base_test_failed", detail, since=NOW)
        self.assertTrue(decision.taken)
        text = self.launched[0][0]
        self.assertIn("type `base_test_failed`", text)
        self.assertIn("AppUi::Avatar shows initials", text)
        self.assertIn("test-base", text)
        self.assertEqual(journal.incidents(issue=5)[0]["type"], "base_test_failed")

    def test_replaying_the_4609_lint_handback_opens_a_lint_incident(self):
        from test_agamemnon_base_lint import HANDBACK_4609
        decision = self.triage().offer(5, triage.HANDBACK, "agent_blocked", HANDBACK_4609, since=NOW)
        self.assertTrue(decision.taken)
        text = self.launched[0][0]
        self.assertIn("type `base_lint_failed`", text)
        self.assertIn("lint-base", text)
        self.assertEqual(journal.incidents(issue=5)[0]["type"], "base_lint_failed")

    def test_the_packet_carries_docker_state_and_verdict(self):
        state = {"daemon": True, "memTotal": 100, "memUsed": 95, "containers": []}
        t = self.triage()
        t.docker = lambda: {"verdict": "pressured", "state": state}
        self.log_file = self.tmp / "run.json"
        self.log_file.write_text(json.dumps({"session_id": "x", "result": "npm run build\nKilled"}), encoding="utf-8")
        t.offer(5, triage.HANDBACK, "run_error", "", since=NOW)
        text = self.launched[0][0]
        self.assertIn("type `docker_pressure`", text)
        self.assertIn('"verdict": "pressured"', text)
        self.assertIn('"memUsed": 95', text)

    def test_a_ci_handback_puts_the_failed_jobs_and_reruns_in_the_packet(self):
        self.log_file = self.tmp / "run.json"            # an earlier run's log that mentions a conflict
        self.log_file.write_text(json.dumps({"session_id": "x", "result": "CONFLICT (content): Merge conflict"}),
                                 encoding="utf-8")
        ci = {"head": "abc1234", "failedJobs": [{"name": "Build-and-Test", "url": "u"}], "reruns": 3,
              "rerunAttempts": 3, "rerunErrors": 0, "lastRerunError": None}
        self.triage().offer(5, triage.MERGE, None, "CI failed again after 3 re-runs: Build-and-Test (u)", pr=77,
                            ci=ci)
        text = self.launched[0][0]
        self.assertIn("type `ci_failed`", text)
        self.assertIn("ci-log", text)                    # the premise's steps for the type
        self.assertIn("file-bug", text)
        data = json.loads(text.split("```json\n")[1].split("\n```")[0])
        self.assertEqual(data["ci"], ci)
        self.assertEqual(data["pr"], 77)

    def test_a_ci_failed_packet_lists_the_failing_test_found_far_above_the_tail(self):
        # what `ai ci-failures` reads from prometheus run 49181752761 (ai/tests/test_cifailures.py), whose
        # `not ok` is 5,700 lines above the end of the log
        failure = {"job": "Build-and-Test", "step": "Run Ember test", "kind": "ember",
                   "name": "Feature: Docs | History: Scenario: Versions are grouped by day with kind labels",
                   "detail": "message: the first day labels\nactual: Yesterday\nexpected: Today,Yesterday"}
        ci = {"head": "abc1234", "failedJobs": [{"name": "Build-and-Test", "url": "u"}], "reruns": 1,
              "rerunAttempts": 1, "rerunErrors": 0, "lastRerunError": None, "failures": [failure],
              "failuresTotal": 1}
        self.triage().offer(5, triage.MERGE, None, "CI failed again after 1 re-run: Build-and-Test (u); failing: "
                            + failure["name"], pr=77, ci=ci)
        text = self.launched[0][0]
        self.assertIn("type `ci_failed`", text)
        data = json.loads(text.split("```json\n")[1].split("\n```")[0])
        self.assertEqual(data["ci"]["failures"], [failure])

    def test_a_docker_read_that_fails_leaves_the_packet_without_it(self):
        t = self.triage()
        t.docker = mock.Mock(side_effect=OSError("boom"))
        t.offer(6, triage.MERGE, None, "CI failed again after one re-run: build")
        self.assertIn('"docker": null', self.launched[0][0])

    def test_the_same_type_on_the_same_issue_again_goes_to_the_owner(self):
        self.triage().offer(6, triage.MERGE, None, "CI failed again after one re-run: build")
        decision = self.triage().offer(6, triage.MERGE, None, "CI failed again after one re-run: build")
        self.assertFalse(decision.taken)
        self.assertIn("again", decision.note)
        self.assertEqual(len(self.launched), 1)

    def test_the_daily_cost_cap(self):
        self.triage().offer(6, triage.MERGE, None, "CI failed again after one re-run: build")
        decision = self.triage(aga_daily_cost_usd=0.5).offer(5, triage.MERGE, None, "CI failed again: build")
        self.assertFalse(decision.taken)
        self.assertIn("daily cap", decision.note)

    def test_an_open_incident_keeps_the_sweeps_away(self):
        incident = journal.open_incident(5, "ci_failed", NOW, triage.MERGE, "sonnet")
        decision = self.triage().offer(5, triage.MERGE, None, "CI failed again: build")
        self.assertEqual((decision.taken, decision.incident), (True, incident))
        self.assertEqual(self.launched, [])

    def test_off_and_dry_run_start_nothing(self):
        self.assertFalse(self.triage(aga_triage=False).offer(5, triage.MERGE, None, "CI failed: build").taken)
        t = self.triage()
        t.dry_run = True
        self.assertIn("dry run", t.offer(5, triage.MERGE, None, "CI failed: build").note)
        self.assertEqual((self.launched, journal.incidents()), ([], []))

    # -- ending ----------------------------------------------------------------------------

    def test_unresolved_goes_to_the_owner_with_the_comment(self):
        self.answer = {"session_id": "s", "total_cost_usd": 1.0,
                       "structured_output": {"outcome": "owner", "summary": "unclear",
                                             "comment": "<p>the job fails on a missing secret</p>"}}
        self.triage().offer(6, triage.MERGE, None, "CI failed again after one re-run: build", pr=77)
        self.assertEqual(self.tracker.handed, [(6, "in_review", OWNER)])
        self.assertIn("missing secret", self.tracker.comments[-1][2])
        self.assertEqual(journal.incidents(issue=6)[0]["outcome"], "owner")

    def test_a_handback_already_with_the_owner_only_gets_the_comment(self):
        self.answer = {"is_error": True, "subtype": "error_max_turns", "session_id": "s"}
        self.triage().offer(5, triage.HANDBACK, "ci_failed", "CI failed", since=NOW)
        self.assertEqual(self.tracker.handed, [])
        self.assertEqual(self.tracker.issues[5]["assignee"], OWNER)
        self.assertIn("without an answer", self.tracker.comments[-1][2])

    def test_a_failed_launch_goes_to_the_owner(self):
        self.answer = OSError("claude not found")
        self.triage().offer(6, triage.MERGE, None, "CI failed again: build")
        self.assertEqual(self.tracker.handed, [(6, "in_review", OWNER)])

    def test_recover_closes_sessions_a_restart_cut_off(self):
        journal.open_incident(6, "ci_failed", NOW, triage.MERGE, "sonnet")
        declined = journal.open_incident(5, "other", NOW, triage.HANDBACK)
        self.triage().recover()
        self.assertEqual(journal.incidents(open_only=True)[0]["id"], declined)
        self.assertEqual(self.tracker.handed, [(6, "in_review", OWNER)])

    def limits(self, turns=40, cost=2.0):
        return RunLimits(turns, cost)

    def single(self, engine, model="sonnet"):
        return engines.get(engine).single_command("bin", model, self.limits(), "role", triage.OUTCOME_SCHEMA, triage.AGA)

    def test_the_claude_session_command_allows_aga_only(self):
        cmd = self.single("claude")
        schema = json.loads(triage.OUTCOME_SCHEMA.read_text(encoding="utf-8"))
        self.assertEqual(cmd[:7], ["bin", "-p", "--model", "sonnet", "--output-format", "json", "--json-schema"])
        self.assertEqual(json.loads(cmd[7]), schema)
        self.assertEqual(cmd[cmd.index("--append-system-prompt") + 1], "role")
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "dontAsk")
        self.assertEqual(cmd[cmd.index("--allowedTools") + 1], "Bash(dev-tools/agamemnon/aga:*)")
        self.assertEqual(cmd[cmd.index("--tools") + 1], "Bash")
        self.assertIn("--strict-mcp-config", cmd)
        self.assertEqual((cmd[cmd.index("--max-turns") + 1], cmd[cmd.index("--max-budget-usd") + 1]), ("40", "2.0"))
        self.assertTrue(triage.OUTCOME_SCHEMA.is_file() and triage.ROLE_PROMPT.is_file())

    def test_the_agy_session_command_allows_aga_only_and_has_no_budget(self):
        cmd = self.single("agy", "sonnet")
        self.assertEqual(cmd[:6], ["bin", "-p=", "--input-format", "stream-json", "--output-format", "stream-json"])
        self.assertEqual(cmd[cmd.index("--json-schema") + 1], str(triage.OUTCOME_SCHEMA))
        self.assertEqual(cmd[cmd.index("--model") + 1], "gemini-4-neon-high")       # a Claude model name: agy's default
        self.assertEqual(cmd[cmd.index("--print-timeout") + 1], "40m")
        self.assertEqual(json.loads(cmd[cmd.index("--settings") + 1]),
                         {"permissions": {"allow": ["command(dev-tools/agamemnon/aga)"]}})
        self.assertNotIn("--max-budget-usd", cmd)
        self.assertNotIn("--append-system-prompt", cmd)

    def test_the_agy_role_prompt_leads_the_prompt(self):
        launch = engines.get("agy").single_launch("agy", "ROLE", self.limits())
        message = json.loads(launch.stdin("the packet"))
        self.assertEqual(message["message"]["content"], "ROLE\n\n---\n\nthe packet")
        self.assertIsNone(engines.get("claude").single_launch("claude", "ROLE", self.limits()))

    def test_a_triage_result_from_the_agy_fixtures(self):
        fixtures = Path(__file__).parent / "fixtures" / "agy"
        raw = json.loads((fixtures / "json-success-schema.json").read_text(encoding="utf-8"))
        raw["structured_output"] = {"outcome": "resolved", "summary": "re-ran CI", "comment": ""}
        outcome, summary, _, cost = triage.parse(engines.get("agy").result(raw))
        self.assertEqual((outcome, summary, cost), (triage.RESOLVED, "re-ran CI", 0.0))

    def test_an_agy_denial_hands_the_issue_to_the_owner_with_why(self):
        fixtures = Path(__file__).parent / "fixtures" / "agy"
        raw = json.loads((fixtures / "json-denied-action.json").read_text(encoding="utf-8"))
        outcome, summary, comment, _ = triage.parse(engines.get("agy").result(raw))
        self.assertEqual(outcome, triage.OWNER)
        self.assertIn("agy denied", summary)
        self.assertIn("no permission rule", comment)

    def launched_session(self, engine, fallback="", paused=(), settings=None, raw=None):
        """Run the real launcher against a fake runner; returns (cmd, launch kwargs, result) of its one run."""
        runs = []
        pauses = UsagePauses()
        for name in paused:
            pauses.of(name).hit(None)
        agent = SimpleNamespace(name="agamemnon", orchestration=SimpleNamespace(aga_max_turns=5, aga_max_cost_usd=1.0))
        choice = registry.EngineChoice(engine, fallback, settings or {})

        def run(cmd, env, name, issue, text, cwd=None, launch=None):
            runs.append((cmd, env, launch))
            return raw, Path("log")
        launch = triage.launcher(agent, lambda: choice, lambda e: f"/bin/{e.name}", Path("."), run, pauses)
        return launch("text", "opus", 7, 5469), runs, pauses

    def test_the_session_bash_cap_outlasts_test_base(self):
        # test-base / lint-base run `ai test` for up to limits.TEST_TIMEOUT; the session's Bash call must not be cut
        # off first (Claude's default cap is 600 s), and needs no timeout argument from the model to wait that long.
        _, runs, _ = self.launched_session("claude")
        env = runs[0][1]
        self.assertEqual(env["AGA_INCIDENT"], "7")
        for key in ("BASH_MAX_TIMEOUT_MS", "BASH_DEFAULT_TIMEOUT_MS"):
            self.assertGreater(int(env[key]), limits.TEST_TIMEOUT * 1000, key)

    def test_the_launcher_builds_the_agent_engines_command(self):
        _, runs, _ = self.launched_session("agy")
        cmd, _, launch = runs[0]
        self.assertEqual(cmd[0], "/bin/agy")
        self.assertIsNotNone(launch)
        _, runs, _ = self.launched_session("claude")
        self.assertEqual(runs[0][0][:2], ["/bin/claude", "-p"])
        self.assertEqual(runs[0][0][runs[0][0].index("--model") + 1], "opus")

    def test_an_engines_model_setting_picks_the_agy_model(self):
        _, runs, _ = self.launched_session("agy", settings={"agy": {"model_default": "gemini-x"}})
        self.assertEqual(runs[0][0][runs[0][0].index("--model") + 1], "gemini-x")

    def test_a_usage_limit_pauses_that_engine_only(self):
        raw = {"conversation_id": "c", "status": "ERROR", "error": "quota",
               "agy_error": {"status": "RESOURCE_EXHAUSTED"}}
        (result, _), _, pauses = self.launched_session("agy", fallback="claude", raw=raw)
        self.assertTrue(result["is_error"])
        self.assertTrue(pauses.of("agy").active)
        self.assertFalse(pauses.of("claude").active)

    def test_a_paused_engine_runs_the_fallback_and_without_one_fails_the_session(self):
        _, runs, _ = self.launched_session("agy", fallback="claude", paused=("agy",))
        self.assertEqual(runs[0][0][0], "/bin/claude")
        with self.assertRaises(TalosError):
            self.launched_session("agy", paused=("agy",))

    # -- where the orchestrator offers incidents -------------------------------------------

    def agent(self, **changes):
        return (SimpleNamespace(name="agamemnon", display_name="Agent Agamemnon",
                                orchestration=self.settings(max_in_flight=1, **changes)),
                SimpleNamespace(name="odysseus", display_name="Agent Odysseus", handoff_to=OWNER, max_parallel=1,
                                projects={"A Gaia": "gaia"}, dependency_done_statuses=("done", "closed"),
                                repo_for=lambda project: "gaia"))

    def test_policy(self):
        def skip(state, **fields):
            return policy.triage_skip_reason(an_issue(**fields), state, "aga-", ["A Gaia"], [OWNER], WORKER_ID,
                                             RETRY, 2)
        self.assertIsNone(skip({"handoff_reason": "failed"}))
        self.assertIsNone(skip({"handoff_reason": "turn_budget", "auto_retries": 2}))   # retries used up
        self.assertEqual(skip({"handoff_reason": "turn_budget"}), "restarted automatically")
        self.assertEqual(skip({"handoff_reason": "agent_needs_input"}), "a question for the reviewer")
        self.assertIsNone(skip({"handoff_reason": "base_test_failed"}))
        self.assertEqual(skip({"handoff_reason": "failed"}, modifiedUser=OWNER), "changed by someone since the handback")

    def test_the_sweep_offers_handbacks_and_comments_when_not_taken(self):
        sessions.update("odysseus", 5, handoff_reason="failed", handoff_at=NOW)
        sessions.update("odysseus", 7, handoff_reason="agent_needs_input", handoff_at=NOW)
        self.tracker.issues[7] = an_issue(7)
        agent, worker = self.agent()
        t = self.triage()
        o = Orchestrator(agent, worker, self.tracker, WORKER_ID, now=lambda: NOW, triage=t)
        o.sweep()
        self.assertEqual([i["issue"] for i in journal.incidents()], [5])      # the question is not an incident
        self.assertEqual(self.tracker.comments[-1][1], "Agent Agamemnon: left with the owner, no triage")
        o.sweep()
        self.assertEqual(len(self.tracker.comments), 1)                       # decided once per handback

    def test_the_merge_sweeper_lets_triage_look_first(self):
        agent, worker = self.agent(auto_merge_milestones=("aga-v1",))
        merger = mock.Mock()
        merger.find_pr.return_value = None
        sweeper = MergeSweeper(agent, worker, self.tracker, merger, MY_ID, [OWNER], now=lambda: NOW,
                               triage=mock.Mock(**{"enabled.return_value": True,
                                                   "offer.return_value": triage.Decision(True, "triage: x")}))
        self.assertEqual(sweeper._hand_back(an_issue(6, status="in_review", assignee=MY_ID), 77, "CI failed"),
                         "triage: x")
        self.assertEqual(self.tracker.handed, [])
        sweeper.triage.offer.return_value = triage.Decision(False, "outside the premise")
        sweeper._hand_back(an_issue(6, status="in_review", assignee=MY_ID), 77, "CI failed")
        self.assertEqual(self.tracker.handed, [(6, "in_review", OWNER)])
        self.assertIn("no triage: outside the premise", self.tracker.comments[-1][2])

    def test_the_keeper_lets_triage_look_at_a_conflict_first(self):
        agent, worker = self.agent()
        offered = mock.Mock(**{"enabled.return_value": True,
                               "offer.return_value": triage.Decision(True, "triage: merge_conflict incident 1")})
        keeper = BranchKeeper(agent, worker, self.tracker, None, WORKER_ID, MY_ID, [OWNER], lambda r, n: None,
                              now=lambda: NOW, triage=offered)
        pr = {"number": 77, "headRefOid": "abc", "headRefName": "claude-issue-6"}
        self.assertEqual(keeper._tell(an_issue(6, status="in_review", assignee=MY_ID), "gaia", pr, 1),
                         "conflict: triage: merge_conflict incident 1")
        self.assertEqual(self.tracker.handed, [])
        self.assertEqual(sessions.get("odysseus", 6)["conflict_noted"], "abc")

    def test_a_first_conflict_goes_to_triage_before_the_worker(self):
        agent, worker = self.agent()
        offered = mock.Mock(**{"enabled.return_value": True,
                               "offer.return_value": triage.Decision(True, "triage: merge_conflict incident 1")})
        keeper = BranchKeeper(agent, worker, self.tracker, None, WORKER_ID, MY_ID, [OWNER], lambda r, n: None,
                              now=lambda: NOW, triage=offered)
        pr = {"number": 77, "headRefOid": "abc", "headRefName": "claude-issue-6"}
        issue = an_issue(6, status="in_review", assignee=OWNER)
        self.assertEqual(keeper._conflict(issue, "gaia", pr, {}), "conflict: triage: merge_conflict incident 1")
        self.assertEqual(offered.offer.call_args.args[:2], (6, triage.CONFLICT))
        self.assertIn("merge conflict", offered.offer.call_args.args[3])
        self.assertEqual((self.tracker.issues[6]["assignee"], sessions.get("odysseus", 6)), (MY_ID, {}))
        offered.offer.return_value = triage.Decision(False, "already triaged")    # declined: the worker gets it
        self.assertIn("handed to Agent Odysseus", keeper._conflict(issue, "gaia", pr, {}))
        self.assertEqual(self.tracker.issues[6]["assignee"], WORKER_ID)
        self.assertEqual(sessions.get("odysseus", 6)["conflict_attempts"], 1)
        offered.offer.reset_mock()
        keeper._conflict(issue, "gaia", pr, {"conflict_attempts": 1, "conflict_noted": "abc"})
        offered.offer.assert_not_called()                                       # no second look before the owner


if __name__ == "__main__":
    unittest.main()
