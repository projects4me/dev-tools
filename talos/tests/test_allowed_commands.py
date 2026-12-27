"""An agent's allowedCommands (Gaia agentspec config) join the session's permissions.allow (AR-007)."""

import json
import sys
import unittest
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import agent_spec, runner  # noqa: E402
from test_policy import make_agent  # noqa: E402


def settings_of(cmd):
    return json.loads(cmd[cmd.index("--settings") + 1]) if "--settings" in cmd else {}


class MergeTest(unittest.TestCase):
    def test_commands_follow_the_repo_settings_allow_list_without_duplicates(self):
        merged = runner.with_allowed_commands({"permissions": {"allow": ["Bash(ls:*)"], "deny": ["x"]}, "env": {"A": "1"}},
                                              ["Bash(git status:*)", "Bash(ls:*)"])
        self.assertEqual(merged["permissions"], {"allow": ["Bash(ls:*)", "Bash(git status:*)"], "deny": ["x"]})
        self.assertEqual(merged["env"], {"A": "1"})

    def test_no_commands_leaves_the_settings_alone(self):
        original = {"env": {"A": "1"}}
        self.assertIs(runner.with_allowed_commands(original, []), original)

    def test_the_repo_settings_are_not_changed(self):
        original = {"permissions": {"allow": ["a"]}}
        runner.with_allowed_commands(original, ["b"])
        self.assertEqual(original, {"permissions": {"allow": ["a"]}})

    def test_build_command_puts_them_in_the_session_settings(self):
        agent = replace(make_agent(), allowed_commands=["Bash(docker ps:*)"])
        cmd = runner.build_command("claude", agent, "m", extra_settings={"permissions": {"allow": ["Bash(ls:*)"]}})
        self.assertEqual(settings_of(cmd)["permissions"]["allow"], ["Bash(ls:*)", "Bash(docker ps:*)"])

    def test_an_agent_without_commands_adds_no_settings(self):
        self.assertNotIn("--settings", runner.build_command("claude", make_agent(), "m"))


class SpecTest(unittest.TestCase):
    def test_reads_rules_from_the_spec_config(self):
        self.assertEqual(agent_spec.allowed_commands({"allowedCommands": [" Bash(ls:*) ", "", 3, "Bash(ls:*)", "Read"]}),
                         ["Bash(ls:*)", "Read"])

    def test_a_missing_or_wrong_value_adds_nothing(self):
        for config in ({}, {"allowedCommands": None}, {"allowedCommands": "Bash"}):
            self.assertEqual(agent_spec.allowed_commands(config), [])


if __name__ == "__main__":
    unittest.main()


class ReviewFixesTest(unittest.TestCase):
    def test_secret_straddling_the_cut_is_masked(self):
        from lib import block_reports
        command = "curl " + "x" * 190 + " -H 'Authorization: Bearer abcdefghijklmnop1234'"
        out = block_reports.refused_commands(
            {"permission_denials": [{"tool_name": "Bash", "tool_input": {"command": command}}]})
        self.assertNotIn("abcdefghij", out[0])

    def test_non_list_allow_is_replaced_not_split(self):
        from lib import runner
        out = runner.with_allowed_commands({"permissions": {"allow": "Bash(ls)"}}, ["Bash(git push)"])
        self.assertEqual(out["permissions"]["allow"], ["Bash(git push)"])

    def test_with_spec_adds_the_spec_allowed_commands(self):
        import dataclasses
        from lib import workflow_steps, registry
        fields = {f.name: None for f in dataclasses.fields(registry.Agent)}
        fields.update(allowed_tools=[], allowed_commands=["Bash(ls)"], max_turns=5, max_iterations=2)
        agent = registry.Agent(**fields)
        out = workflow_steps.with_spec(agent, {"config": {"allowedCommands": ["Bash(ls)", "Bash(git push)"]}})
        self.assertEqual(out.allowed_commands, ["Bash(ls)", "Bash(git push)"])
