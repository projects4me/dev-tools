"""`ai design-review --engine agy`: the one-shot read-only agy reviewer (adt-5850). Run: python -m unittest
discover -s tests"""

import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import agyreview  # noqa: E402
from lib.common import AiError  # noqa: E402


def result_line(**result):
    return json.dumps({"event": "result", "result": {"conversation_id": "c1", **result}})


class AgentTest(unittest.TestCase):
    def test_the_agent_is_a_read_only_main_agent(self):
        text = agyreview.agent_text("You review a change.")
        head, body = text.split("---\n")[1], text.split("---\n", 2)[2]
        self.assertIn(f"name: {agyreview.AGENT}\n", head)
        self.assertIn("mainAgent: true\nsubagent: false\ntools: [read_file, run_command]\n", head)
        self.assertTrue(body.lstrip().startswith("You review a change."))
        for command in agyreview.READ_COMMANDS:
            self.assertIn(f"`{command}`", body)

    def test_the_settings_allow_only_reading(self):
        allow = json.loads(agyreview.settings("/ws"))["permissions"]["allow"]
        self.assertEqual(allow, [f"command({c})" for c in agyreview.READ_COMMANDS] + ["read_file(/ws)"])
        self.assertFalse({"git", "rm", "touch", "sed", "find"} & set(agyreview.READ_COMMANDS))

    def test_the_arguments_read_the_prompt_from_stdin(self):
        args = agyreview.arguments("/ws", 20)
        self.assertEqual(args[:5], ["-p=", "--input-format", "stream-json", "--output-format", "stream-json"])
        for flag, value in (("--agent", agyreview.AGENT), ("--add-dir", "/ws"), ("--print-timeout", "20m")):
            self.assertEqual(args[args.index(flag) + 1], value)
        self.assertNotIn("--mode", args)               # no accept-edits: and the agent has no edit tool


class AnswerTest(unittest.TestCase):
    def test_the_response_of_a_successful_run(self):
        out = '{"event":"init"}\n' + result_line(status="SUCCESS", response="No findings\n")
        self.assertEqual(agyreview.answer(out, "", 0), "No findings")

    def test_a_denial_with_no_report_is_an_error(self):
        out = result_line(status="SUCCESS", response="", denied_actions=[{"action": "command"}])
        with self.assertRaisesRegex(AiError, "denied command .*no report"):
            agyreview.answer(out, "", 0)

    def test_a_denial_keeps_a_report_and_notes_it(self):
        out = result_line(status="SUCCESS", response="No findings", denied_actions=[{"display_name": "Bash"}])
        with mock.patch.object(agyreview, "say") as say:
            self.assertEqual(agyreview.answer(out, "", 0), "No findings")
        self.assertIn("denied Bash", say.call_args[0][0])


class AskTest(unittest.TestCase):
    def run_ask(self, side_effect):
        seen = {}

        def run(args, cwd, prompt, timeout):
            seen.update(args=args, cwd=cwd, prompt=prompt, timeout=timeout,
                        agent=(Path(cwd) / ".agents" / "agents" / f"{agyreview.AGENT}.md").read_text(encoding="utf-8"))
            return side_effect()

        with mock.patch.object(agyreview.agycli, "run", side_effect=run):
            try:
                return agyreview.ask("the diff", "Review.", "/ws", 600), seen
            except subprocess.TimeoutExpired:
                return None, seen

    def test_it_runs_in_a_scratch_folder_holding_the_agent(self):
        report, seen = self.run_ask(lambda: (result_line(status="SUCCESS", response="No findings"), "", 0))
        self.assertEqual(report, "No findings")
        self.assertIn("Review.", seen["agent"])
        self.assertEqual((seen["prompt"], seen["timeout"]), ("the diff", 600))
        self.assertEqual(seen["args"][seen["args"].index("--print-timeout") + 1], "10m")
        self.assertFalse(Path(seen["cwd"]).exists())          # removed afterwards

    def test_the_scratch_folder_is_gone_after_a_timeout(self):
        def timeout():
            raise subprocess.TimeoutExpired("agy", 1)
        report, seen = self.run_ask(timeout)
        self.assertIsNone(report)
        self.assertFalse(Path(seen["cwd"]).exists())


if __name__ == "__main__":
    unittest.main()
