"""agy's permission profile (lib/agy_permissions.py) and the transcript inventory behind it
(lib/permission_inventory.py)."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from lib import agy_permissions, permission_inventory  # noqa: E402
from test_agy_fixtures import FIXTURES, text  # noqa: E402

WORKSPACE = "/home/u/Pr4M"
# Used by runs but left to Claude on purpose (adt-5842): docker beyond reading, gh (runs push and open PRs through
# the odysseus wrapper), pip (the tools are standard library only) and agy itself.
DENIED_ON_PURPOSE = {"docker build", "docker compose", "docker cp", "docker exec", "docker image", "docker network",
                     "docker rm", "docker rmi", "docker run", "docker stats", "docker top", "docker volume", "gh",
                     "pip", "agy"}


class ProfileTest(unittest.TestCase):
    def setUp(self):
        self.coding = agy_permissions.rules(WORKSPACE, "/tmp", coding=True)

    def test_every_program_runs_used_in_two_issues_is_allowed_or_denied_on_purpose(self):
        used = json.loads(text("used-commands.json"))["programs"]
        missing = sorted(p for p in used if p not in DENIED_ON_PURPOSE and not agy_permissions.allows(self.coding, p))
        self.assertEqual(missing, [])
        allowed_anyway = sorted(p for p in DENIED_ON_PURPOSE if agy_permissions.allows(self.coding, p))
        self.assertEqual(allowed_anyway, [])

    def test_project_tools_are_allowed_by_every_path_a_run_uses(self):
        for line in ("dev-tools/ai/ai test gaia", "../dev-tools/ai/ai status", "../../dev-tools/ai/ai issue 5",
                     "./dev-tools/installer/p4m runtime status", "ai/ai kb search x", "./ai time 5",
                     f"{WORKSPACE}/dev-tools/odysseus/odysseus git push", "../dev-tools/talos/talos agents"):
            with self.subTest(line=line):
                self.assertTrue(agy_permissions.allows(self.coding, line))

    def test_prefixes_match_whole_words(self):
        self.assertTrue(agy_permissions.allows(self.coding, "git diff --stat"))
        self.assertFalse(agy_permissions.allows(self.coding, "git push odysseus"))
        self.assertFalse(agy_permissions.allows(self.coding, "docker run --rm x"))
        self.assertFalse(agy_permissions.allows(self.coding, "lsof -i"))           # not `ls`
        self.assertFalse(agy_permissions.allows(["read_file(/tmp)"], "ls"))

    def test_reads_of_the_workspace_and_temp_folder_are_allowed(self):
        rules = agy_permissions.rules("C:\\Work\\Pr4M", "C:\\Temp")
        self.assertEqual(rules, ["read_file(C:/Work/Pr4M)", "read_file(C:/Temp)"])

    def test_an_agent_that_does_not_code_keeps_its_own_commands_by_any_path(self):
        rules = agy_permissions.rules(WORKSPACE, "/tmp", own=["dev-tools/ai/ai kb", "git diff"], extra=["make"])
        self.assertTrue(agy_permissions.allows(rules, "../dev-tools/ai/ai kb search x"))
        self.assertTrue(agy_permissions.allows(rules, "make test"))
        self.assertFalse(agy_permissions.allows(rules, "../dev-tools/ai/ai ship x"))
        self.assertFalse(agy_permissions.allows(rules, "rm -rf x"))
        self.assertNotIn("command(git diff)", rules)          # translated from allowedTools already

    def test_extra_programs_add_to_the_coding_profile(self):
        rules = agy_permissions.rules(WORKSPACE, "/tmp", coding=True, extra=["make", "ls"])
        self.assertTrue(agy_permissions.allows(rules, "make"))
        self.assertEqual(len(rules), len(set(rules)))


class DeniedStepsTest(unittest.TestCase):
    def test_a_denied_command_is_its_error_step(self):
        steps = agy_permissions.denied_steps(text("stream-command-denied.jsonl"))
        self.assertEqual(len(steps), 1)
        self.assertTrue(steps[0].startswith("run_command: ls -la /work/issue-1 && ls -la"))

    def test_a_denied_read_is_the_last_read_without_output(self):
        self.assertEqual(agy_permissions.denied_steps(text("stream-read-denied.jsonl")),
                         ["read_file: /work/issue-1/.claude/skills/start-issue/SKILL.md"])

    def test_the_spike_denial_names_the_command(self):
        self.assertEqual(agy_permissions.denied_steps(text("stream-tool-denied.jsonl")),
                         ["run_command: sleep 8 && echo finished-sleep"])

    def test_nothing_denied_or_not_a_stream(self):
        self.assertEqual(agy_permissions.denied_steps(text("stream-tool-allowed.jsonl")), [])
        self.assertEqual(agy_permissions.denied_steps(text("json-denied-action.json")), [])
        self.assertEqual(agy_permissions.denied_steps(None), [])


class InventoryTest(unittest.TestCase):
    def test_simple_commands_split_outside_quotes(self):
        line = "A=1 grep -n 'x;y' f | head -3 && git -C gaia diff >/dev/null 2>&1; echo $(date)\nsudo ls"
        heads = [words[0] for words in permission_inventory.simple_commands(line)]
        self.assertEqual(heads, ["grep", "head", "git", "echo", "date", "ls"])

    def test_heredoc_bodies_and_keywords_are_not_commands(self):
        line = "cat <<'EOF' > x\nrm -rf /\nEOF\nfor f in a; do timeout 5 wc $f; done"
        heads = [words[0] for words in permission_inventory.simple_commands(line)]
        self.assertEqual(heads, ["cat", "wc"])

    def test_an_open_quote_is_split_roughly(self):
        self.assertEqual([w[0] for w in permission_inventory.simple_commands("echo 'x && ls")], ["echo", "ls"])

    def test_scan_counts_programs_by_issue_and_places_outside_the_run(self):
        with tempfile.TemporaryDirectory() as projects:
            for issue, command in (("7", "git diff && ls"), ("8", "git diff | nosuchtool")):
                folder = Path(projects) / f"-w-.runs-issue-{issue}"
                folder.mkdir()
                rows = [{"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "name": "Bash", "input": {"command": command}},
                    {"type": "tool_use", "name": "Read", "input": {"file_path": f"/w/.runs/issue-{issue}/.claude/x"}},
                    {"type": "tool_use", "name": "Read", "input": {"file_path": "/w/gaia/a/b.php"}},
                    {"type": "tool_use", "name": "mcp__gaia__gaia_get_issue", "input": {}}]}},
                        {"type": "user", "message": {"content": "git push"}}]
                (folder / "t.jsonl").write_text("\n".join(map(json.dumps, rows)) + "\nnot json\n", encoding="utf-8")
            inv = permission_inventory.scan(projects, "/w", which=lambda name: name in ("git", "ls"))
        self.assertEqual(inv.transcripts, 2)
        self.assertEqual(dict(inv.programs), {"git diff": 2, "ls": 1})
        self.assertEqual(inv.issues["git diff"], {"7", "8"})
        self.assertEqual(inv.outside[("Read", "link", ".claude")], 2)
        self.assertEqual(inv.outside[("Read", "outside", "/w/gaia/a")], 2)
        self.assertEqual(inv.mcp["mcp__gaia__gaia_get_issue"], 2)
        report = permission_inventory.report(inv, lambda p: p == "ls", min_issues=1)
        self.assertTrue(any(line.startswith("  - git diff") for line in report))
        self.assertTrue(any(line.startswith("  + ls") for line in report))


if __name__ == "__main__":
    unittest.main()
