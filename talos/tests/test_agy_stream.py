"""The agy stream parser (ideas/stream.AgyEvents) and the agy engine's streamed argv, replaying the adt-5828 fixtures."""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import engines  # noqa: E402
from lib.config import TalosError  # noqa: E402
from lib.engines import agy as engines_agy  # noqa: E402
from lib.engines.agy_events import AgyEvents, agy_tool  # noqa: E402
from lib.ideas.steps import describe  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "agy"


def replay(name):
    parse, out = AgyEvents().events, []
    for line in (FIXTURES / name).read_text(encoding="utf-8").splitlines():
        out += parse(json.loads(line))
    return out


class Agent:
    allowed_tools, denied_tools, permission_mode = ["Bash(git diff:*)"], [], "dontAsk"
    kind, allow_commands = "ideas", ()


class AgyStreamTest(unittest.TestCase):
    def test_text_chunks_stream_then_one_said_and_a_result(self):
        events = replay("stream-text-chunks.jsonl")
        self.assertEqual(events[0], {"type": "turn"})
        text = "".join(e["text"] for e in events if e["type"] == "text")
        said = [e for e in events if e["type"] == "said"]
        result = events[-1]
        self.assertEqual(len(said), 1)
        self.assertEqual(said[0]["text"], text)
        self.assertRegex(said[0]["message"], r"^87a7b8ba-aa04-4d28-8bdb-484db7990781:1$")
        self.assertEqual(result["type"], "result")
        self.assertEqual(result["text"], text)
        self.assertEqual(result["session_id"], "87a7b8ba-aa04-4d28-8bdb-484db7990781")
        self.assertIsNone(result["cost"])
        self.assertFalse(result["is_error"])

    def test_a_tool_step_is_announced_once_when_it_starts(self):
        events = replay("stream-tool-allowed.jsonl")
        steps = [e for e in events if e["type"] == "step"]
        self.assertEqual(len(steps), 1)
        self.assertRegex(steps[0]["text"], r"^Running sleep 8 .* echo finished-sleep$")
        self.assertLess(events.index(steps[0]), len(events) - 1)
        self.assertEqual(events[-1]["type"], "result")

    def test_an_errored_tool_step_is_announced_and_the_run_goes_on(self):
        events = replay("stream-hook-deny.jsonl")
        self.assertEqual(sum(e["type"] == "step" for e in events), 2)
        self.assertEqual(events[-1]["type"], "result")

    def test_a_reply_after_a_tool_step_is_a_new_turn(self):
        parse = AgyEvents().events
        base = {"event": "step_update"}
        out = []
        for u in ({"step_index": 1, "state": "DONE", "step_type": "agent_response", "text_delta": "Looking."},
                  {"step_index": 2, "state": "ACTIVE", "step_type": "tool", "tool_name": "view_file",
                   "tool_info": {"parameters": {"AbsolutePath": "/x/y"}}},
                  {"step_index": 3, "state": "DONE", "step_type": "agent_response", "text_delta": "Done."}):
            out += parse({**base, "step_update": {"conversation_id": "c", **u}})
        self.assertEqual([e["type"] for e in out], ["turn", "text", "said", "step", "turn", "text", "said"])
        self.assertEqual(out[2]["message"], "c:1")

    def test_a_result_names_what_agy_refused(self):
        # adt-5853: agy cancels a command no rule names and ends the turn SUCCESS; a subagent's step counts too
        parse = AgyEvents().events
        parse({"event": "step_update", "step_update": {"step_index": 6, "state": "ACTIVE", "step_type": "tool",
                                                       "tool_name": "view_file",
                                                       "tool_info": {"parameters": {"AbsolutePath": "/w/a.md"}}}})
        parse({"event": "step_update", "step_update": {
            "step_index": 2, "state": "ERROR", "step_type": "tool", "tool_name": "run_command",
            "subagent_info": {"id": "s"}, "tool_info": {"parameters": {"CommandLine": "ls -la x"},
                                                        "error": {"message": "permission denied"}}}})
        (event,) = parse({"event": "result", "result": {"conversation_id": "c", "status": "SUCCESS", "response": "",
                                                        "denied_actions": [{"action": "command",
                                                                            "display_name": "Bash"}]}})
        self.assertEqual((event["text"], event["denied"]), ("", ["Bash"]))
        self.assertEqual(event["refused_steps"], ["run_command: ls -la x"])
        self.assertIn("a.md", event["last_step"])
        self.assertEqual(engines.get("agy").refused(event),
                         "agy refused run_command: ls -la x, which no permission rule allows, and stopped the turn.")

    def test_subagent_events_are_skipped(self):
        raw = {"event": "step_update", "step_update": {"step_index": 4, "state": "DONE", "step_type": "tool",
                                                       "tool_name": "run_command", "subagent_info": {"id": "s"}}}
        self.assertEqual(AgyEvents().events(raw), [])

    def test_an_error_result_is_flagged(self):
        raw = json.loads((FIXTURES / "json-error-unknown-model.json").read_text(encoding="utf-8"))
        (event,) = AgyEvents().events({"event": "result", "result": raw})
        self.assertTrue(event["is_error"])
        self.assertEqual(event["subtype"], "error")
        self.assertTrue(event["text"])

    def test_tool_names_map_to_the_step_wording(self):
        self.assertEqual(describe(*agy_tool("run_command", {"CommandLine": "ls"})), "Running ls")
        self.assertEqual(describe(*agy_tool("grep_search", {"Query": "foo"})), 'Searching for "foo"')
        self.assertEqual(describe(*agy_tool("call_mcp_tool", {"ServerName": "gaia", "ToolName": "gaia_get_issue",
                                                              "Arguments": {"issue_number": 5}})),
                         "Gaia: get issue 5")
        self.assertEqual(describe(*agy_tool("mystery", {})), "mystery")


class AgyEngineStreamTest(unittest.TestCase):
    engine = engines.get("agy")

    def test_the_role_prompt_leads_only_a_new_conversation(self):
        first = json.loads(self.engine.stream_stdin("hi", "ROLE", False))
        again = json.loads(self.engine.stream_stdin("hi", "ROLE", True))
        self.assertEqual(first["message"]["content"], "ROLE\n\n---\n\nhi")
        self.assertEqual(again["message"]["content"], "hi")

    def test_argv_resumes_with_conversation_and_bare_has_no_rules(self):
        cmd = self.engine.stream_command("/bin/agy", Agent(), "gemini-4-neon-high", "ROLE", session_id="abc")
        self.assertEqual(cmd[-2:], ["--conversation", "abc"])
        self.assertIn("--settings", cmd)
        self.assertNotIn("--json-schema", cmd)
        bare = self.engine.stream_command("/bin/agy", Agent(), "gemini-4-neon-high", "ROLE", bare=True)
        self.assertNotIn("--settings", bare)

    def test_each_run_gets_its_own_parser(self):
        update = {"event": "step_update", "step_update": {"step_index": 1, "state": "DONE", "conversation_id": "c",
                                                           "step_type": "agent_response", "text_delta": "Hi"}}
        first, second = self.engine.stream_parser(), self.engine.stream_parser()
        self.assertEqual(first(update), second(update))

    def test_a_denial_agy_cannot_enforce_is_refused(self):
        agent = Agent()
        agent.denied_tools = ["WebSearch"]
        if engines_agy.unsupported_denials(agent.denied_tools):
            with self.assertRaises(TalosError):
                self.engine.stream_command("/bin/agy", agent, "gemini-4-neon-high", "ROLE")


if __name__ == "__main__":
    unittest.main()
