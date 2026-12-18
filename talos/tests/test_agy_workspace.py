"""The files an agy run finds in its workspace: AGENTS.md, MCP config, guard hook, skills and translated rules."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import agy_hook, agy_workspace, config, workspaces  # noqa: E402

SERVERS = {"gaia": {"type": "stdio", "command": "python3", "args": ["/rt/gaia-mcp/server.py"]}}


class TranslateRuleTest(unittest.TestCase):
    def test_a_path_list_becomes_a_glob_trigger(self):
        text = '---\npaths:\n  - "gaia/core/**"\n  - gaia/app/**\n---\n\n# Rule\nbody\n'
        self.assertEqual(agy_workspace.translate_rule(text),
                         '---\ntrigger: glob\nglobs: "gaia/core/**,gaia/app/**"\n---\n\n# Rule\nbody\n')

    def test_inline_and_scalar_paths(self):
        self.assertEqual(agy_workspace.frontmatter_paths("paths: [a/**, 'b/*.php']"), ["a/**", "b/*.php"])
        self.assertEqual(agy_workspace.frontmatter_paths('paths: "a/**"'), ["a/**"])

    def test_an_unindented_block_list(self):
        self.assertEqual(agy_workspace.frontmatter_paths('paths:\n- "a/**"\n- b/**'), ["a/**", "b/**"])

    def test_other_keys_are_not_paths(self):
        self.assertEqual(agy_workspace.frontmatter_paths("description: x\nitems:\n  - y"), [])

    def test_a_rule_without_paths_is_always_on(self):
        self.assertEqual(agy_workspace.translate_rule("# Rule\nbody\n"), "---\ntrigger: always_on\n---\n# Rule\nbody\n")
        self.assertEqual(agy_workspace.translate_rule("---\ndescription: x\n---\nbody\n"),
                         "---\ntrigger: always_on\n---\nbody\n")


class PrepareTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name) / "ws"
        self.folder = self.root / ".runs" / "issue-1"
        self.folder.mkdir(parents=True)
        skill = self.root / ".claude" / "skills" / "run-tests"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("skill", encoding="utf-8")
        rules = self.root / ".claude" / "rules"
        rules.mkdir()
        (rules / "php.md").write_text('---\npaths:\n  - "gaia/**"\n---\nphp\n', encoding="utf-8")
        self.tools = self.root / ".dev-tools-runtime"
        self.prepare()

    def prepare(self):
        agy_workspace.prepare(self.root, self.folder, self.tools, SERVERS)

    def read(self, name):
        return (self.folder / name).read_text(encoding="utf-8")

    def test_agents_md_points_at_claude_md(self):
        self.assertIn("CLAUDE.md", self.read("AGENTS.md"))

    def test_mcp_config_holds_the_servers(self):
        self.assertEqual(json.loads(self.read(".agents/mcp_config.json")), {"mcpServers": SERVERS})

    def test_hooks_run_the_guard_on_every_tool(self):
        group = json.loads(self.read(".agents/hooks.json"))["talos-guard"]["PreToolUse"][0]
        self.assertEqual(group["matcher"], "*")
        hook = group["hooks"][0]
        self.assertEqual(hook["type"], "command")
        self.assertEqual(hook["command"], agy_hook.command(self.tools))
        self.assertIn(Path(self.tools).as_posix(), hook["command"])

    def test_skills_are_copied_not_linked(self):
        skills = self.folder / ".agents" / "skills"
        self.assertFalse(skills.is_symlink())
        self.assertEqual((skills / "run-tests" / "SKILL.md").read_text(encoding="utf-8"), "skill")

    def test_rules_are_translated(self):
        self.assertEqual(self.read(".agents/rules/php.md"), '---\ntrigger: glob\nglobs: "gaia/**"\n---\nphp\n')

    def test_a_second_run_replaces_removed_skills_and_rules(self):
        (self.root / ".claude" / "rules" / "php.md").unlink()
        (self.root / ".claude" / "skills" / "run-tests" / "SKILL.md").unlink()
        self.prepare()
        self.assertFalse((self.folder / ".agents" / "rules" / "php.md").exists())
        self.assertFalse((self.folder / ".agents" / "skills" / "run-tests" / "SKILL.md").exists())

    def test_a_rules_dev_tools_names_what_the_folders_dev_tools_is(self):
        rules = {"readDeny": ["**/*.env"], "writeAllow": {}}
        agy_workspace.prepare(self.root, self.folder, self.tools, SERVERS, guard_rules=rules)
        self.assertEqual(json.loads(self.read(".agents/talos-guard.json"))["aliases"], {"dev-tools": str(self.tools)})
        checkout = self.root / "dev-tools"           # an idea turn: dev-tools links to the workspace's checkout
        checkout.mkdir()
        workspaces.link(checkout, self.folder / "dev-tools")
        agy_workspace.prepare(self.root, self.folder, self.tools, SERVERS, guard_rules=rules)
        self.assertEqual(json.loads(self.read(".agents/talos-guard.json"))["aliases"],
                         {"dev-tools": os.path.realpath(checkout)})

    def test_a_workspace_without_skills_or_rules(self):
        other = Path(self.dir.name) / "bare"
        other.mkdir()
        agy_workspace.prepare(other, other, self.tools, SERVERS)
        self.assertTrue((other / ".agents" / "mcp_config.json").exists())
        self.assertFalse((other / ".agents" / "skills").exists())


class MemoryTest(unittest.TestCase):
    """The workspace's auto-memory reaches an agy run as an always-on rule (the index) and the memory files."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        base = Path(self.dir.name)
        self.folder = base / "run"
        self.folder.mkdir()
        self.memory = base / "memory"
        self.memory.mkdir()
        (self.memory / "MEMORY.md").write_text("- [Merge, don't rebase](merge-dev.md) — ancestry check\n",
                                               encoding="utf-8")
        (self.memory / "merge-dev.md").write_text("---\nname: merge-dev\n---\nMerge origin/dev.\n", encoding="utf-8")

    def prepare(self, memory_dir=None):
        agy_workspace.prepare(self.folder, self.folder, self.folder / "rt", SERVERS,
                              memory_dir=self.memory if memory_dir is None else memory_dir)

    def rule(self):
        return (self.folder / ".agents" / "rules" / agy_workspace.MEMORY_RULE).read_text(encoding="utf-8")

    def test_the_index_is_an_always_on_rule_that_names_the_folder(self):
        self.prepare()
        rule = self.rule()
        self.assertTrue(rule.startswith("---\ntrigger: always_on\n---\n"))
        self.assertIn(".agents/memory/", rule)
        self.assertIn("- [Merge, don't rebase](merge-dev.md) — ancestry check", rule)

    def test_the_memory_files_are_copied(self):
        self.prepare()
        copied = self.folder / ".agents" / "memory"
        self.assertEqual(sorted(p.name for p in copied.iterdir()), ["merge-dev.md"])
        self.assertIn("Merge origin/dev.", (copied / "merge-dev.md").read_text(encoding="utf-8"))

    def test_a_second_run_drops_a_removed_memory(self):
        self.prepare()
        (self.memory / "merge-dev.md").unlink()
        self.prepare()
        self.assertFalse((self.folder / ".agents" / "memory" / "merge-dev.md").exists())

    def test_no_memory_folder_writes_no_rule(self):
        self.prepare(memory_dir=self.folder / "missing")
        self.assertFalse((self.folder / ".agents" / "rules" / agy_workspace.MEMORY_RULE).exists())
        self.assertFalse((self.folder / ".agents" / "memory").exists())

    def test_a_long_index_is_cut_at_a_line_within_agys_rule_limit(self):
        line = "- [x](x.md) — " + "y" * 200 + "\n"
        (self.memory / "MEMORY.md").write_text(line * 200, encoding="utf-8")
        self.prepare()
        rule = self.rule()
        self.assertLessEqual(len(rule.encode("utf-8")), agy_workspace.RULE_LIMIT)
        self.assertIn("cut", rule.splitlines()[-1])
        self.assertTrue(all(l == line.rstrip("\n") for l in rule.splitlines() if l.startswith("- [x]")))


class ReadingRuleTest(unittest.TestCase):
    """agy's reading habits (whole large files, no search first) are steered by an always-on rule of its own."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.folder = Path(self.dir.name)

    def prepare(self):
        agy_workspace.prepare(self.folder, self.folder, self.folder / "rt", SERVERS)

    def rule(self):
        return (self.folder / ".agents" / "rules" / agy_workspace.READING_RULE).read_text(encoding="utf-8")

    def test_the_shipped_rule_is_written_always_on(self):
        self.prepare()
        rule = self.rule()
        self.assertTrue(rule.startswith("---\ntrigger: always_on\n---\n"))
        self.assertTrue(rule.endswith(config.AGY_READING_RULE.read_text(encoding="utf-8")))

    def test_it_says_search_first_and_read_ranges(self):
        self.prepare()
        rule = self.rule()
        for words in ("git grep -n", "StartLine", "EndLine", "translations/*.json"):
            self.assertIn(words, rule)

    def test_it_fits_agys_rule_limit(self):
        self.prepare()
        self.assertLessEqual(len(self.rule().encode("utf-8")), agy_workspace.RULE_LIMIT)

    def test_it_survives_the_rules_folder_being_replaced(self):
        rules = self.folder / ".claude" / "rules"
        rules.mkdir(parents=True)
        (rules / "php.md").write_text("php\n", encoding="utf-8")
        self.prepare()
        self.prepare()
        names = sorted(p.name for p in (self.folder / ".agents" / "rules").iterdir())
        self.assertEqual(names, sorted(["php.md", agy_workspace.READING_RULE]))


class GuardHookTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.runtime = Path(self.dir.name) / "runtime"
        (self.runtime / "talos").mkdir(parents=True)
        self.cwd = Path(self.dir.name)

    def verdict(self, name, **args):
        return agy_hook.verdict({"name": name, "args": args}, str(self.cwd), str(self.runtime))

    def test_denies_a_file_write_into_the_runtime_copy(self):
        self.assertIn("runtime copy", self.verdict("write_file", Path=str(self.runtime / "talos" / "x.py")))
        self.assertTrue(self.verdict("replace_file_content", TargetFile=str(self.runtime / "a.py")))

    def test_denies_a_git_write_in_the_runtime_copy(self):
        self.assertTrue(self.verdict("run_command", CommandLine=f"git -C {self.runtime} checkout main"))

    def test_a_command_runs_in_its_own_cwd(self):
        self.assertTrue(self.verdict("run_command", CommandLine="git checkout main", Cwd=str(self.runtime)))

    def test_a_malformed_call_is_denied(self):
        self.assertTrue(agy_hook.verdict("nope", str(self.cwd), str(self.runtime)))
        self.assertTrue(agy_hook.verdict({"name": "x", "args": ["x"]}, str(self.cwd), str(self.runtime)))

    def test_allows_other_calls(self):
        self.assertIsNone(self.verdict("write_file", Path=str(self.cwd / "x.txt"), Content=str(self.runtime)))
        self.assertIsNone(self.verdict("run_command", CommandLine="ls"))
        self.assertIsNone(self.verdict("finish"))

    def run_hook(self, payload):
        cp = subprocess.run([sys.executable, str(Path(agy_hook.__file__)), str(self.runtime)],
                            input=json.dumps(payload), capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(cp.returncode, 0, cp.stderr)
        return json.loads(cp.stdout)

    def test_the_script_prints_a_deny_decision_and_exits_zero(self):
        denied = self.run_hook({"cwd": str(self.cwd), "toolCall": {
            "name": "write_file", "args": {"Path": str(self.runtime / "a.py")}}})
        self.assertEqual(denied["decision"], "deny")
        self.assertTrue(denied["reason"])
        self.assertEqual(self.run_hook({"cwd": str(self.cwd), "toolCall": {"name": "finish", "args": {}}}), {})

    def test_unreadable_input_is_denied(self):
        cp = subprocess.run([sys.executable, str(Path(agy_hook.__file__)), str(self.runtime)],
                            input="not json", capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(json.loads(cp.stdout)["decision"], "deny")


if __name__ == "__main__":
    unittest.main()
