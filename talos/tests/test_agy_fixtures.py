"""The recorded agy output (tests/fixtures/agy, adt-5828) still shows what its README says the agy engine relies on."""

import json
import unittest
from pathlib import Path

FIXTURES = Path(__file__).parent / "fixtures" / "agy"


def load(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def text(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


def events(name):
    return [json.loads(line) for line in (FIXTURES / name).read_text(encoding="utf-8").splitlines() if line.strip()]


def steps(name):
    return [e["step_update"] for e in events(name) if e["event"] == "step_update"]


class AgyFixturesTest(unittest.TestCase):
    def test_every_fixture_parses(self):
        for path in FIXTURES.rglob("*.json"):
            with self.subTest(path.name):
                json.loads(path.read_text(encoding="utf-8"))
        for path in FIXTURES.glob("*.jsonl"):
            with self.subTest(path.name):
                events(path.name)

    def test_a_schema_run_returns_the_structured_outcome(self):
        result = load("json-success-schema.json")
        self.assertEqual("SUCCESS", result["status"])
        self.assertEqual({"outcome": "done", "summary": "spike ok", "comment": "", "handoff": ""},
                         result["structured_output"])
        self.assertTrue(result["conversation_id"])
        self.assertNotIn("total_cost_usd", result)
        self.assertEqual({"input_tokens", "output_tokens", "thinking_tokens", "cache_read_tokens", "total_tokens"},
                         set(result["usage"]))

    def test_an_error_after_a_reply_keeps_both(self):
        result = events("stream-error-after-progress.jsonl")[-1]["result"]
        self.assertEqual("ERROR", result["status"])
        self.assertTrue(result["response"] and result["error"].startswith("NOT_FOUND (code 404)"))
        line = next(line for line in text("stream-error-after-progress.stderr.txt").splitlines()
                    if line.startswith("AGY_ERROR: "))
        error = json.loads(line[len("AGY_ERROR: "):])
        self.assertEqual((404, False), (error["error_code"], error["retryable"]))

    def test_errors_say_so_in_status_and_finished_reason(self):
        self.assertEqual(("ERROR", "error"), tuple(load("json-error-unknown-model.json")[k]
                                                   for k in ("status", "finished_reason")))
        timeout = load("json-print-timeout.json")
        self.assertEqual(("ERROR", "print_timeout"), (timeout["status"], timeout["finished_reason"]))
        line = next(l for l in text("json-print-timeout.stderr.txt").splitlines() if l.startswith("AGY_ERROR: "))
        self.assertEqual("print_timeout", json.loads(line[len("AGY_ERROR: "):])["reason"])

    def test_a_denied_tool_is_a_success_with_denied_actions(self):
        result = load("json-denied-action.json")
        self.assertEqual("SUCCESS", result["status"])
        self.assertEqual("", result["response"])
        self.assertEqual([{"action": "command", "display_name": "Bash"}], result["denied_actions"])
        self.assertNotIn("denied_actions", load("json-allowed-command.json"))

    def test_a_denied_tool_in_a_stream_shows_in_the_result(self):
        result = events("stream-tool-denied.jsonl")[-1]["result"]
        self.assertEqual(("SUCCESS", [{"action": "command", "display_name": "Bash"}]),
                         (result["status"], result["denied_actions"]))

    def test_mcp_tools_run_once_allowed(self):
        result = load("json-mcp-allowed.json")
        self.assertEqual("SUCCESS", result["status"])
        self.assertNotIn("denied_actions", result)
        self.assertTrue(result["response"].strip())

    def test_mode_auto_falls_back_to_the_default_mode(self):
        self.assertIn("continuing in the default mode", text("json-mode-auto-unavailable.stderr.txt"))

    def test_a_resumed_conversation_keeps_its_id(self):
        resumed = load("json-resume.json")
        self.assertEqual(load("json-success-schema.json")["conversation_id"], resumed["conversation_id"])
        self.assertEqual(2, resumed["num_turns"])

    def test_a_prompt_on_stdin_needs_an_empty_prompt_flag(self):
        result = events("stream-stdin-input.jsonl")[-1]["result"]
        self.assertEqual(("SUCCESS", "stdin ok"), (result["status"], result["response"].strip()))
        self.assertIn('-p took "--input-format" as its prompt', text("stdin-no-prompt-flag.stderr.txt"))

    def test_a_business_account_shows_no_quota_buckets(self):
        groups = load("usage.json")["command"]["data"]["groups"]
        self.assertEqual(["Gemini Models", "Third-Party Models"], [g["name"] for g in groups])
        self.assertEqual([[], []], [g["buckets"] for g in groups])

    def test_text_streams_in_pieces(self):
        response = [s for s in steps("stream-text-chunks.jsonl") if s["step_type"] == "agent_response"]
        self.assertGreater(sum(s["state"] == "ACTIVE" for s in response), 10)
        self.assertEqual("DONE", response[-1]["state"])
        text = "".join(s.get("text_delta", "") for s in response)
        result = events("stream-text-chunks.jsonl")[-1]["result"]
        self.assertEqual(result["response"].strip(), text.strip())

    def test_a_tool_step_is_announced_before_it_runs(self):
        tool = [s for s in steps("stream-tool-allowed.jsonl") if s["step_type"] == "tool"]
        self.assertEqual(["ACTIVE", "DONE"], [s["state"] for s in tool])
        self.assertEqual({tool[0]["step_index"]}, {s["step_index"] for s in tool})
        self.assertIn("sleep 8", tool[0]["tool_info"]["parameters"]["CommandLine"])
        self.assertGreater(tool[1]["duration_seconds"], 7)

    def test_a_hook_deny_fails_the_step_not_the_run(self):
        denied = [s for s in steps("stream-hook-deny.jsonl") if s["state"] == "ERROR"]
        self.assertEqual(1, len(denied))
        self.assertIn("denied by pre-tool hook", denied[0]["tool_info"]["error"]["message"])
        self.assertEqual("SUCCESS", events("stream-hook-deny.jsonl")[-1]["result"]["status"])

    def test_the_stream_starts_with_init_and_ends_with_result(self):
        for name in ("stream-text-chunks.jsonl", "stream-tool-allowed.jsonl", "stream-hook-deny.jsonl"):
            with self.subTest(name):
                stream = events(name)
                self.assertEqual("init", stream[0]["event"])
                self.assertEqual("result", stream[-1]["event"])
                self.assertEqual(stream[0]["conversation_id"], stream[-1]["result"]["conversation_id"])

    def test_the_transcript_has_token_counts_per_model_response(self):
        rows = [r for r in events("transcript-full.jsonl") if r["type"] == "PLANNER_RESPONSE"]
        self.assertTrue(rows)
        for row in rows:
            self.assertTrue({"model", "input_tokens", "cache_read_tokens", "output_tokens"} <= set(row))

    def test_the_hook_input_names_the_tool_and_transcript(self):
        payload = load("hook-pretooluse-payload.json")
        self.assertEqual("PreToolUse", payload["hookEventName"])
        self.assertEqual("write_file", payload["toolCall"]["name"])
        self.assertTrue(payload["transcriptPath"].endswith("transcript_full.jsonl"))


if __name__ == "__main__":
    unittest.main()
