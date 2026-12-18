"""The agy engine (adt-5830), checked against agy's recorded output (tests/fixtures/agy, adt-5828)."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import agy_permissions, db, dispatcher as dispatcher_mod, engines, policy, registry, runner  # noqa: E402
from lib import prices  # noqa: E402
from lib.config import OUTCOME_SCHEMA, WORKSPACE, TalosError  # noqa: E402
from lib.engines import agy  # noqa: E402
from test_agy_fixtures import FIXTURES, text  # noqa: E402
from test_dispatcher import StubTracker  # noqa: E402
from test_policy import make_agent, make_issue  # noqa: E402

LIMITS = policy.RunLimits(80, 15)
NOW = datetime(2026, 12, 16, 23, 0, tzinfo=timezone.utc)


def output(name):
    """(stdout, stderr) of a recorded run: the fixture and its .stderr.txt when there is one."""
    stderr = FIXTURES / name.replace(".jsonl", ".stderr.txt").replace(".json", ".stderr.txt")
    return text(name), stderr.read_text(encoding="utf-8") if stderr.exists() else ""


def outcome_of(name, returncode=0):
    stdout, stderr = output(name)
    result = agy.normalise(agy.read_output(stdout, stderr, returncode))
    return result, policy.read_outcome(result, NOW, limit=agy.read_limit, who=agy.AntigravityEngine.label)


class CommandTest(unittest.TestCase):
    def setUp(self):
        self.engine = engines.get("agy")
        self.agent = make_agent(allowed_tools=["Read", "Edit", "Bash(dev-tools/ai/ai:*)", "Bash(git diff:*)",
                                               "mcp__gaia", "mcp__mnemosyne__facts"],
                                denied_tools=["Bash(git push:*)"])

    def test_a_new_run_reads_stream_json_on_stdin_with_the_outcome_schema(self):
        cmd = self.engine.command("/bin/agy", self.agent, "gemini-4-carbon-high", new_session_id="ignored",
                                  limits=LIMITS, mcp=Path("m.json"), guard=Path("g"))
        self.assertEqual(cmd[:6], ["/bin/agy", "-p=", "--input-format", "stream-json", "--output-format",
                                   "stream-json"])
        self.assertEqual(cmd[cmd.index("--json-schema") + 1], str(OUTCOME_SCHEMA))
        self.assertEqual(cmd[cmd.index("--model") + 1], "gemini-4-carbon-high")
        self.assertEqual(cmd[cmd.index("--print-timeout") + 1], "80m")       # the 80-turn cap, as time
        self.assertEqual(cmd[cmd.index("--mode") + 1], "accept-edits")
        settings = json.loads(cmd[cmd.index("--settings") + 1])["permissions"]
        self.assertEqual(settings["allow"][:4], ["command(dev-tools/ai/ai)", "command(git diff)", "mcp(gaia/*)",
                                                 "mcp(mnemosyne/facts)"])
        self.assertEqual(settings["allow"][4:-1], [r for r in agy_permissions.rules(
            WORKSPACE, tempfile.gettempdir(), ["dev-tools/ai/ai", "git diff"], coding=True)
            if r not in settings["allow"][:4]])                # the profile follows, without repeats
        self.assertEqual(settings["allow"][-1], "mcp(search/*)")   # the code search server every agy run gets
        self.assertEqual(settings["deny"], ["command(git push)"])
        self.assertNotIn("--conversation", cmd)
        self.assertNotIn("--max-budget-usd", cmd)

    def test_a_resumed_run_names_the_conversation(self):
        cmd = self.engine.command("agy", self.agent, "gemini-4-neon-high", "conv-1", limits=LIMITS)
        self.assertEqual(cmd[-2:], ["--conversation", "conv-1"])

    def test_a_claude_model_becomes_agys_default(self):
        self.assertEqual(self.engine.model("opus"), agy.DEFAULT_MODEL)
        self.assertEqual(self.engine.model("gemini-4-hydrogen-low"), "gemini-4-hydrogen-low")
        cmd = self.engine.command("agy", self.agent, "sonnet", limits=policy.RunLimits(0, 0))
        self.assertEqual(cmd[cmd.index("--model") + 1], agy.DEFAULT_MODEL)
        self.assertEqual(cmd[cmd.index("--print-timeout") + 1], f"{agy.NO_CAP_MINUTES}m")

    def test_no_edit_tools_leave_agys_default_mode_and_an_ideas_agent_only_reads(self):
        agent = make_agent(kind="ideas", allowed_tools=["Read"], permission_mode="dontAsk")
        cmd = self.engine.command("agy", agent, "x", limits=LIMITS)
        self.assertNotIn("--mode", cmd)
        self.assertEqual(json.loads(cmd[cmd.index("--settings") + 1]), {"permissions": {"allow": [
            f"read_file({WORKSPACE.as_posix()})", f"read_file({Path(tempfile.gettempdir()).as_posix()})",
            "mcp(search/*)"]}})

    def test_the_agents_allow_commands_add_to_the_profile(self):
        cmd = self.engine.command("agy", make_agent(kind="ideas", allow_commands=("make",)), "x", limits=LIMITS)
        self.assertIn("command(make)", json.loads(cmd[cmd.index("--settings") + 1])["permissions"]["allow"])

    def test_permission_rules_translate_claudes_tool_rules(self):
        rules, skipped = agy.permission_rules(["Bash(git status:*)", "Bash(npm test *)", "Bash(ls)", "Bash",
                                               "mcp__gaia__*", "mcp__gaia__gaia_get_issue", "WebFetch",
                                               "WebFetch(domain:github.com)", "Glob", "Write", "Frobnicate"])
        self.assertEqual(rules, ["command(git status)", "command(npm test)", "command(ls)", "command(*)",
                                 "mcp(gaia/*)", "mcp(gaia/gaia_get_issue)", "read_url(*)", "read_url(github.com)"])
        self.assertEqual(skipped, ["Frobnicate"])

    def test_the_log_says_the_budget_cap_does_not_apply(self):
        self.assertEqual(self.engine.describe_limits(LIMITS),
                         "80m print timeout in place of the 80-turn cap; the $15 budget cap does not apply to agy")
        self.assertEqual(self.engine.describe_limits(policy.RunLimits(0, 0)), f"{agy.NO_CAP_MINUTES}m print timeout")

    def test_agy_runs_issue_and_ideas_agents_on_this_machine_only(self):
        engine = engines.get("agy")
        registry.check_engine("a.json", engine, "issues", {})
        registry.check_engine("a.json", engine, "ideas", {})
        registry.check_engine("a.json", engine, "orchestrator", {})
        with self.assertRaisesRegex(TalosError, "runs issues, ideas, orchestrator agents, not events"):
            registry.check_engine("a.json", engine, "events", {})
        with self.assertRaisesRegex(TalosError, "this machine only"):
            registry.check_engine("a.json", engine, "issues", {"type": "container", "image": "x"})
        registry.check_engine("a.json", engines.get("claude"), "events", {"type": "container"})


class LaunchTest(unittest.TestCase):
    def setUp(self):
        self.agent = make_agent(role_prompt="You are the agent.", reviewer_name="Rev")
        self.seen = []
        self.launch = engines.get("agy").launch("/bin/agy", self.agent, LIMITS, on_session=self.seen.append)

    def test_the_role_prompt_leads_a_new_conversations_prompt_on_stdin(self):
        message = json.loads(self.launch.stdin("Work #1"))
        self.assertEqual(message["event"], "user")
        content = message["message"]["content"]
        self.assertTrue(content.startswith("Your reviewer is Rev"))
        self.assertIn("You are the agent.", content)
        self.assertTrue(content.endswith("Work #1"))
        resumed = engines.get("agy").launch("agy", self.agent, LIMITS, session_id="c1")
        self.assertEqual(json.loads(resumed.stdin("Continue"))["message"]["content"], "Continue")

    def test_the_init_event_gives_the_live_session(self):
        for line in text("stream-stdin-input.jsonl").splitlines(keepends=True):
            self.launch.on_line(line)
        self.assertEqual(self.seen, ["d859b90a-4d38-4160-a23c-fda830cdb1ba"])

    def test_it_runs_as_an_ssh_session_under_a_timeout(self):
        self.assertEqual(self.launch.env, {"SSH_CONNECTION": agy.SSH_CONNECTION})
        self.assertEqual(self.launch.timeout, 80 * 60 + agy.GRACE_SECONDS)

    def test_the_sign_in_is_checked_before_the_run(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append((cmd, kwargs["env"]))
            return subprocess.CompletedProcess(cmd, 1, "", "not signed in\n")
        with mock.patch.object(agy.subprocess, "run", fake_run):
            problem = self.launch.preflight({"SSH_CONNECTION": "x"})
        self.assertEqual(calls[0], (["/bin/agy", "login", "--status"], {"SSH_CONNECTION": "x"}))
        self.assertIn("agy is not signed in (agy login --status exit 1: not signed in)", problem)
        with mock.patch.object(agy.subprocess, "run", side_effect=subprocess.TimeoutExpired("agy", 30)):
            self.assertIn("did not answer", self.launch.preflight({}))
        with mock.patch.object(agy.subprocess, "run", side_effect=OSError("no such file")):
            self.assertIn("could not be started", self.launch.preflight({}))
        with mock.patch.object(agy.subprocess, "run",
                               lambda cmd, **k: subprocess.CompletedProcess(cmd, 0, "signed in", "")):
            self.assertIsNone(self.launch.preflight({}))


    def test_denied_tools_agy_cant_deny_stop_the_run_before_the_sign_in(self):
        agent = make_agent(denied_tools=["Bash(git push:*)", "Edit", "WebSearch"])
        launch = engines.get("agy").launch("/bin/agy", agent, LIMITS)
        with mock.patch.object(agy.subprocess, "run", side_effect=AssertionError("sign-in checked")):
            problem = launch.preflight({})
        self.assertIn("no permission rule for deniedTools WebSearch, Edit", problem)
        self.assertIsNone(agy.unsupported_denials(["Bash(git push:*)", "mcp__gaia__gaia_update_issue"]))


class GuardedRunTest(unittest.TestCase):
    """adt-5844: the run folder gets agy's files, and the guard hook keeps the denials agy's rules can't."""
    NESTOR_DENIED = ["Write", "NotebookEdit", "PowerShell", "Bash(git:*)", "mcp__gaia__gaia_create_issue",
                     "Read(**/*.env)", "Read(dev-tools/gaia-mcp/**)", "Read(~/.ssh/**)"]

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.runtime = Path(tempfile.mkdtemp())
        self.mcp = self.folder.parent / f"{self.folder.name}-mcp.json"
        self.mcp.write_text(json.dumps({"mcpServers": {"gaia": {"type": "stdio"}}}), encoding="utf-8")
        self.agent = make_agent(allowed_tools=["Read", "Edit(dev-tools/talos/state/nestor/map.md)"],
                                denied_tools=self.NESTOR_DENIED)

    def test_the_hook_covers_path_and_write_denials_only_when_installed(self):
        self.assertIn("Read(**/*.env)", agy.unsupported_denials(self.NESTOR_DENIED))
        self.assertIsNone(agy.unsupported_denials(self.NESTOR_DENIED, guarded=True))
        self.assertIn("WebSearch", agy.unsupported_denials(self.NESTOR_DENIED + ["WebSearch"], guarded=True))

    def test_prepare_writes_the_files_and_the_agents_rules(self):
        with mock.patch.object(agy.memory, "folder", lambda root: None):
            engines.get("agy").prepare(self.folder, self.agent, self.mcp, self.runtime)
        agents = self.folder / ".agents"
        self.assertEqual(json.loads((agents / "mcp_config.json").read_text(encoding="utf-8")),
                         {"mcpServers": {"gaia": {"type": "stdio"}}})      # Read denials: no search server
        rules = json.loads((agents / "talos-guard.json").read_text(encoding="utf-8"))
        self.assertEqual(rules["readDeny"], ["**/*.env", "dev-tools/gaia-mcp/**", "~/.ssh/**"])
        self.assertEqual(rules["writeAllow"]["Edit"], ["dev-tools/talos/state/nestor/map.md"])
        hook = json.loads((agents / "hooks.json").read_text(encoding="utf-8"))
        self.assertIn("talos-guard.json", hook["talos-guard"]["PreToolUse"][0]["hooks"][0]["command"])
        self.assertTrue((self.folder / "AGENTS.md").is_file())

    def test_the_launch_check_passes_once_the_folder_is_prepared(self):
        launch = engines.get("agy").launch("/bin/agy", self.agent, LIMITS, workspace=self.folder)
        signed_in = lambda cmd, **k: subprocess.CompletedProcess(cmd, 0, "signed in", "")  # noqa: E731
        with mock.patch.object(agy.subprocess, "run", signed_in):
            self.assertIn("no permission rule", launch.preflight({}))
            with mock.patch.object(agy.memory, "folder", lambda root: None):
                engines.get("agy").prepare(self.folder, self.agent, self.mcp, self.runtime)
            self.assertIsNone(launch.preflight({}))
        without = engines.get("agy").launch("/bin/agy", self.agent, LIMITS)
        self.assertIn("no permission rule", without.preflight({}))

    def test_a_scoped_edit_without_the_guard_is_refused(self):
        agent = make_agent(allowed_tools=["Read", "Edit(x.md)"], denied_tools=[])
        signed_in = lambda cmd, **k: subprocess.CompletedProcess(cmd, 0, "signed in", "")  # noqa: E731
        with mock.patch.object(agy.subprocess, "run", signed_in):
            self.assertIn("write anywhere", engines.get("agy").launch("/bin/agy", agent, LIMITS).preflight({}))
            with mock.patch.object(agy.memory, "folder", lambda root: None):
                engines.get("agy").prepare(self.folder, agent, self.mcp, self.runtime)
            launch = engines.get("agy").launch("/bin/agy", agent, LIMITS, workspace=self.folder)
            self.assertIsNone(launch.preflight({}))

    def test_another_agents_rules_file_does_not_count_as_guarded(self):
        with mock.patch.object(agy.memory, "folder", lambda root: None):
            engines.get("agy").prepare(self.folder, self.agent, self.mcp, self.runtime)
        self.assertTrue(agy.guarded(self.folder, self.agent))
        other = make_agent(allowed_tools=["Read"], denied_tools=["Read(**/*.pem)"])
        self.assertFalse(agy.guarded(self.folder, other))
        self.assertFalse(agy.guarded(None, self.agent))

    def test_an_agent_with_nothing_for_the_guard_gets_no_rules_file(self):
        with mock.patch.object(agy.memory, "folder", lambda root: None):
            engines.get("agy").prepare(self.folder, self.agent, self.mcp, self.runtime)
            engines.get("agy").prepare(self.folder, make_agent(allowed_tools=["Read"], denied_tools=[]), self.mcp,
                                       self.runtime)
        self.assertFalse((self.folder / ".agents" / "talos-guard.json").exists())

    def test_an_idea_turn_runs_only_in_a_guarded_folder(self):
        engine = engines.get("agy")
        with self.assertRaisesRegex(TalosError, "no permission rule"):
            engine.stream_command("/bin/agy", self.agent, "gemini-4-neon-high", "sys")
        with mock.patch.object(agy.memory, "folder", lambda root: None):
            engine.prepare(self.folder, self.agent, self.mcp, self.runtime)
        cmd = engine.stream_command("/bin/agy", self.agent, "gemini-4-neon-high", "sys", workspace=self.folder)
        self.assertIn("accept-edits", cmd)
        self.assertTrue(engine.needs_run_folder)
        self.assertFalse(engines.get("claude").needs_run_folder)

    def test_a_scoped_edit_turns_on_accept_edits(self):
        self.assertIn("accept-edits", agy.permission_args(make_agent(allowed_tools=["Edit(a.md)"],
                                                                     permission_mode="dontAsk")))
        self.assertNotIn("--mode", agy.permission_args(make_agent(allowed_tools=["Read"], permission_mode="dontAsk")))

    def test_another_agents_rules_are_removed_when_none_are_given(self):
        from lib import agy_workspace
        with mock.patch.object(agy.memory, "folder", lambda root: None):
            engines.get("agy").prepare(self.folder, self.agent, self.mcp, self.runtime)
        agy_workspace.prepare(self.folder, self.folder, self.runtime, {})
        self.assertFalse((self.folder / ".agents" / "talos-guard.json").exists())


class ResultTest(unittest.TestCase):
    def test_a_schema_run_is_its_structured_outcome_without_a_cost(self):
        result, read = outcome_of("json-success-schema.json")
        self.assertEqual(read[:3], ("done", "spike ok", ""))
        self.assertEqual(result["session_id"], "0ea10dcd-3887-4c08-8a53-6dcda22fae7d")
        self.assertIsNone(result["total_cost_usd"])

    def test_the_stream_result_event_is_read(self):
        result, read = outcome_of("stream-stdin-input.jsonl")
        self.assertEqual(result["session_id"], "d859b90a-4d38-4160-a23c-fda830cdb1ba")
        self.assertEqual(result["result"], "stdin ok\n")
        self.assertEqual((read[0], read[5]), ("failed", "run_error"))     # no structured outcome

    def test_a_denied_tool_is_a_blocked_outcome(self):
        for name, denied in (("json-denied-action.json", "agy denied Bash:"),
                             ("stream-tool-denied.jsonl", "agy denied run_command: sleep 8 && echo finished-sleep:")):
            with self.subTest(name):
                result, read = outcome_of(name)
                self.assertEqual(read[0], "blocked")
                self.assertIn(denied, read[1])
                self.assertIn("engines.agy.allowCommands", read[2])
                self.assertEqual(result["denied_actions"], [{"action": "command", "display_name": "Bash"}])

    def test_a_denied_read_names_the_file(self):
        result, read = outcome_of("stream-read-denied.jsonl")
        self.assertEqual(read[0], "blocked")
        self.assertIn("read_file: /work/issue-1/.claude/skills/start-issue/SKILL.md", read[1])
        self.assertIn("<li><code>read_file: /work/issue-1/.claude/skills/start-issue/SKILL.md</code></li>", read[2])

    def test_a_denied_tool_worked_around_keeps_the_outcome(self):
        raw = json.loads(text("json-denied-action.json"))
        raw["structured_output"] = {"outcome": "done", "summary": "finished anyway"}
        read = policy.read_outcome(agy.normalise(agy.read_output(json.dumps(raw), "", 0)), NOW, limit=agy.read_limit)
        self.assertEqual(read[:2], ("done", "finished anyway"))

    def test_the_stderr_soft_deny_notice_alone_is_blocked(self):
        _, stderr = output("json-denied-action.json")
        raw = agy.read_output(json.dumps({"conversation_id": "c", "status": "SUCCESS", "response": ""}), stderr, 0)
        self.assertEqual(policy.read_outcome(agy.normalise(raw), NOW, limit=agy.read_limit)[0], "blocked")

    def test_an_error_status_is_a_failed_run(self):
        result, read = outcome_of("json-error-unknown-model.json", returncode=1)
        self.assertTrue(result["is_error"])
        self.assertEqual((read[0], read[5]), ("failed", "run_error"))
        self.assertIn("no-such-model", read[1])

    def test_an_error_after_progress_reports_the_error_not_the_progress(self):
        # adt-5843: #5735's ship run ended on a 404 after the agent had written progress notes
        result, read = outcome_of("stream-error-after-progress.jsonl", returncode=1)
        self.assertEqual(read[0], "failed")
        self.assertTrue(read[1].startswith("Antigravity (agy) run ended with error: NOT_FOUND (code 404): Requested "
                                           "entity was not found. (error id 7471be4e-24cf-461d-b2e6-69cad439c464-79)"),
                        read[1])
        self.assertIn("Last reply: Running `design-reviewer`", read[1])
        self.assertNotIn("Claude", read[1])

    def test_a_print_timeout_stops_at_the_time_budget(self):
        result, read = outcome_of("json-print-timeout.json", returncode=3)
        self.assertEqual(result["subtype"], "error_time_budget")
        self.assertEqual((read[0], read[1], read[5]), ("needs_input", "stopped at the run's time budget",
                                                       "turn_budget"))

    def test_a_resumed_conversation_keeps_its_id(self):
        result, _ = outcome_of("json-resume.json")
        self.assertEqual(result["session_id"], json.loads(text("json-resume.json"))["conversation_id"])

    def test_a_failed_process_without_a_result_is_an_error(self):
        raw = agy.read_output("", "boom\n", 2)
        self.assertEqual(policy.read_outcome(agy.normalise(raw), NOW, limit=agy.read_limit)[5], "run_error")
        self.assertIsNone(agy.read_output("", "", 0))

    def test_talos_own_error_results_pass_unchanged(self):
        own = {"is_error": True, "subtype": "not ready", "result": "agy is not signed in"}
        self.assertIs(engines.get("agy").result(own), own)
        self.assertIsNone(engines.get("agy").result(None))


class LimitTest(unittest.TestCase):
    def error(self, **agy_error):
        stderr = "AGY_ERROR: " + json.dumps({"short_error": "x", "retryable": True, **agy_error}) + "\n"
        out = json.dumps({"conversation_id": "c", "status": "ERROR", "error": "x", "finished_reason": "error"})
        return agy.normalise(agy.read_output(out, stderr, 1))

    def test_a_quota_or_rate_limit_error_is_a_limit_without_a_reset_time(self):
        for fields in ({"status": "RESOURCE_EXHAUSTED", "reason": "x"}, {"status": "UNAVAILABLE",
                                                                         "reason": "quota_exceeded"}):
            with self.subTest(fields):
                read = policy.read_outcome(self.error(**fields), NOW, limit=agy.read_limit)
                self.assertEqual((read[0], read[4]), (policy.LIMITED, None))

    def test_other_errors_and_successes_are_not_limits(self):
        self.assertEqual(agy.read_limit(self.error(status="INTERNAL", reason="crash"), NOW), (False, None))
        timeout, _ = outcome_of("json-print-timeout.json", returncode=3)
        self.assertEqual(agy.read_limit(timeout, NOW), (False, None))
        done, _ = outcome_of("json-success-schema.json")
        self.assertEqual(agy.read_limit(done, NOW), (False, None))


class TranscriptTest(unittest.TestCase):
    def setUp(self):
        self.brain = Path(tempfile.mkdtemp())
        logs = self.brain / "conv-1" / ".system_generated" / "logs"
        logs.mkdir(parents=True)
        (logs / "transcript_full.jsonl").write_text(text("transcript-full.jsonl"), encoding="utf-8")
        patcher = mock.patch.object(agy, "BRAIN", self.brain)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.engine = engines.get("agy")

    def test_usage_sums_the_planner_responses_since_the_run_started(self):
        stats = self.engine.usage("conv-1", datetime(2026, 12, 16, tzinfo=timezone.utc))
        self.assertEqual(stats, {"turns": 2, "input_tokens": 2057 + 2230, "cache_read_tokens": 8238 + 8246,
                                 "cache_write_tokens": 0, "output_tokens": 145 + 17,
                                 "peak_context_tokens": 2230 + 8246})
        later = self.engine.usage("conv-1", datetime(2026, 12, 16, 22, 21, 20, tzinfo=timezone.utc))
        self.assertEqual(later["turns"], 1)
        self.assertEqual(self.engine.usage("missing", NOW)["turns"], 0)

    def test_status_finds_and_reads_an_agy_transcript(self):
        engine, path = engines.live_transcript("conv-1")
        self.assertIsInstance(engine, engines.AntigravityEngine)
        self.assertEqual(engine.recent_steps(path), ["22:21:13 run_command: sleep 8 ; echo finished-sleep",
                                                     "22:21:24 says: done"])
        with mock.patch.object(runner, "transcript", lambda sid: None):
            self.assertEqual(engines.live_transcript("nope"), (None, None))


class EngineNotionalCostTest(unittest.TestCase):
    STATS = {"input_tokens": 2_000_000, "cache_read_tokens": 4_000_000, "output_tokens": 500_000}
    PRICES = {"gemini-4-neon-high": {"input": 1.25, "output": 10, "cacheRead": 0.25}}

    def test_the_engine_prices_its_tokens_from_config_agy_prices(self):
        with mock.patch.object(prices, "settings", lambda: {"agyPrices": self.PRICES}):
            self.assertAlmostEqual(engines.get("agy").notional_cost("gemini-4-neon-high", self.STATS), 8.5)
        with mock.patch.object(prices, "settings", lambda: {}):
            self.assertIsNone(engines.get("agy").notional_cost("gemini-4-neon-high", self.STATS))
        self.assertIsNone(engines.get("claude").notional_cost("claude-sonnet-5-5", self.STATS))


class LocateTest(unittest.TestCase):
    def test_a_configured_binary_must_exist_else_path_is_searched(self):
        pinned = Path(tempfile.mkdtemp()) / "agy"
        pinned.write_text("", encoding="utf-8")
        self.assertEqual(engines.get("agy").locate(str(pinned)), str(pinned))
        with self.assertRaisesRegex(TalosError, "agyBin"):
            engines.get("agy").locate(str(pinned) + "-gone")
        with mock.patch.object(agy.shutil, "which", lambda name: None):
            with self.assertRaisesRegex(TalosError, "agy\\) not found"):
                engines.get("agy").locate()

    def test_binaries_finds_each_engines_once_and_names_a_missing_one_bare(self):
        with mock.patch.object(engines, "log", lambda *a: None), \
                mock.patch.object(agy.shutil, "which", lambda name: None):
            binaries = engines.Binaries({}, "/bin/claude")
            self.assertEqual(binaries(engines.get("claude")), "/bin/claude")
            self.assertEqual(binaries(engines.get("agy")), "agy")

    def test_a_streamed_turn_is_told_the_commands_it_may_run(self):
        # adt-5853: agy ends a turn on a command no rule names, so the first message lists them
        agent = make_agent(allowed_tools=["Bash(dev-tools/ai/ai kb:*)", "Read"], allow_commands=("ls",))
        engine = engines.get("agy")
        self.assertEqual(agy.allowed_commands(agent), ["dev-tools/ai/ai kb", "ls"])
        first = json.loads(engine.stream_stdin("hi", "role", False, agent=agent))["message"]["content"]
        self.assertIn("only these run here: `dev-tools/ai/ai kb`, `ls`", first)
        self.assertTrue(first.startswith("role"))
        again = json.loads(engine.stream_stdin("more", "role", True, agent=agent))["message"]["content"]
        self.assertEqual(again, "more")

    def test_a_turn_ended_on_a_refused_tool_gets_a_resume_note(self):
        agent = make_agent(allowed_tools=["Bash(dev-tools/ai/ai kb:*)"])
        engine = engines.get("agy")
        note = engine.denied_retry(agent, {"text": "", "denied": ["Bash"], "refused_steps": ["run_command: find x"]})
        self.assertIn("agy refused run_command: find x", note)
        self.assertIn("`dev-tools/ai/ai kb`", note)
        self.assertIn("its last step: Running y", engine.refused({"denied": ["Bash"], "last_step": "Running y"}))
        self.assertIn("agy refused Bash", engine.denied_retry(agent, {"text": "partly", "denied": ["Bash"]}))
        self.assertIsNone(engine.denied_retry(agent, {"text": "", "denied": []}))
        self.assertIsNone(engines.get().denied_retry(agent, {"text": "", "denied": ["Bash"]}))
        self.assertIsNone(engines.get().refused({"denied": ["Bash"]}))

    def test_an_agent_that_may_run_any_command_is_not_told_otherwise(self):
        agent = make_agent(allowed_tools=["Bash", "Read"])
        engine = engines.get("agy")
        self.assertIsNone(agy.allowed_commands(agent))
        self.assertIsNone(agy.commands_note(agent))
        first = json.loads(engine.stream_stdin("hi", "role", False, agent=agent))["message"]["content"]
        self.assertEqual(first, "role\n\n---\n\nhi")
        note = engine.denied_retry(agent, {"denied": ["read_file"]})
        self.assertNotIn("only these run here", note)

    def test_check_reports_signed_in(self):
        with mock.patch.object(agy, "login_problem", lambda binary, env: None):
            self.assertEqual(engines.get("agy").check("/bin/agy"), "/bin/agy, signed in")
        with mock.patch.object(agy, "login_problem", lambda binary, env: "not signed in"):
            with self.assertRaisesRegex(TalosError, "not signed in"):
                engines.get("agy").check("/bin/agy")


SCRIPT = """import json, sys, time
message = json.loads(sys.stdin.readline())
print(json.dumps({"event": "init", "conversation_id": "c-live"}), flush=True)
if message["message"]["content"] == "sleep":
    time.sleep(60)
print(json.dumps({"event": "result", "result": {"conversation_id": "c-live", "status": "SUCCESS",
                  "response": message["message"]["content"]}}))
"""


class RunnerLaunchTest(unittest.TestCase):
    """runner.run with an engine's Launch: a Python stand-in for agy (no shell, so it runs on any OS)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.script = self.tmp / "fake_agy.py"
        self.script.write_text(SCRIPT, encoding="utf-8")
        patcher = mock.patch.object(runner, "LOG_DIR", self.tmp / "logs")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.seen = []

    def launch(self, **overrides):
        fields = dict(stdin=agy.stdin_message, env={"EXTRA": "1"}, read=agy.read_output,
                      on_line=lambda line: self.seen.append(agy.session_from_line(line)), timeout=30)
        fields.update(overrides)
        return runner.Launch(**fields)

    def test_the_prompt_goes_in_as_a_message_and_lines_are_seen_as_they_come(self):
        raw, log_path = runner.run([sys.executable, str(self.script)], dict(os.environ), "a", 1, "hello",
                                   cwd=self.tmp, launch=self.launch())
        self.assertEqual((raw["status"], raw["response"], raw["exit_code"]), ("SUCCESS", "hello", 0))
        self.assertEqual(self.seen[0], "c-live")
        self.assertIn("c-live", log_path.read_text(encoding="utf-8"))

    def test_a_run_past_its_timeout_is_killed_and_reported(self):
        result, log_path = runner.run([sys.executable, str(self.script)], dict(os.environ), "a", 1, "sleep",
                                      cwd=self.tmp, launch=self.launch(timeout=1))
        self.assertEqual(result["subtype"], "timeout")
        self.assertIn("killed after 1s", log_path.read_text(encoding="utf-8"))

    def test_a_failed_preflight_never_starts_the_cli(self):
        result, log_path = runner.run(["no-such-binary"], {}, "a", 1, "hi",
                                      launch=self.launch(preflight=lambda env: f"no sign-in {env['EXTRA']}"))
        self.assertEqual(result, {"is_error": True, "subtype": "not ready", "result": "no sign-in 1"})
        self.assertIn("not started", log_path.read_text(encoding="utf-8"))


    def test_kill_tree_falls_back_to_the_process_when_taskkill_is_missing(self):
        proc = mock.Mock(pid=7)
        proc.poll.return_value = None
        with mock.patch.object(runner.os, "name", "nt"), \
                mock.patch.object(runner.subprocess, "run", side_effect=FileNotFoundError("taskkill")):
            runner._kill_tree(proc)
        proc.kill.assert_called_once_with()


class SessionOwnerTest(unittest.TestCase):
    """A session is resumed only by the engine that made it (`talos dispatch --engine` switches one run)."""

    def test_the_engine_owning_a_runs_model_made_its_session(self):
        self.assertEqual(engines.owner(agy.DEFAULT_MODEL), "agy")
        self.assertEqual(engines.owner("opus"), "claude")
        self.assertEqual(engines.owner(None), "claude")

    def test_a_session_made_by_the_other_engine_is_not_resumed(self):
        agent = make_agent()
        for engine, last_model, kept in (("agy", "opus", None), ("agy", agy.DEFAULT_MODEL, "s1"),
                                         (None, agy.DEFAULT_MODEL, None), (None, "opus", "s1")):
            with self.subTest(engine=engine, last_model=last_model):
                d = dispatcher_mod.Dispatcher(agent, StubTracker(make_issue()), "claude", dry_run=True,
                                              binaries=lambda e: e.name, engine=engine)
                session_id, why = d._resumable(engines.get(engine or "claude"), {"last_model": last_model}, "s1",
                                               "resume s1")
                self.assertEqual(session_id, kept)
                if not kept:
                    self.assertIn("new session (the previous one is", why)


class DispatchDryRunTest(unittest.TestCase):
    """`talos dispatch <agent> N --dry-run --engine agy` builds and prints the agy command."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.lines = []
        for p in (mock.patch.object(db, "DB_FILE", self.tmp / "talos.db"),
                  mock.patch.object(dispatcher_mod, "log", lambda text, *a: self.lines.append(text)),
                  mock.patch.object(dispatcher_mod, "lease_file", lambda name: self.tmp / f"{name}-leases.json"),
                  mock.patch.object(dispatcher_mod.runner, "context_pack", lambda *a: "")):
            p.start()
            self.addCleanup(p.stop)

    def test_the_dry_run_prints_the_agy_command(self):
        d = dispatcher_mod.Dispatcher(make_agent(limits_by_model={"opus": {"maxBudgetUsd": 15}}),
                                      StubTracker(make_issue(complexity="complex")), "claude", dry_run=True,
                                      binaries=lambda engine: f"/bin/{engine.name}", engine="agy")
        self.assertEqual(d.handle(42), "dry_run")
        command = next(line for line in self.lines if "dry run, not starting agy" in line)
        self.assertIn("/bin/agy -p= --input-format stream-json", command)
        self.assertIn(f"--model {agy.DEFAULT_MODEL}", command)
        iteration = next(line for line in self.lines if "iteration" in line)
        self.assertIn(f"on {agy.DEFAULT_MODEL}", iteration)


if __name__ == "__main__":
    unittest.main()
