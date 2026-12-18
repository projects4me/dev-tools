"""The agent's path and write rules the agy guard hook keeps (adt-5844)."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import agy_guard, agy_hook  # noqa: E402

NESTOR = Path(__file__).resolve().parent.parent / "agents" / "nestor" / "agent.json"


def nestor_tools():
    raw = json.loads(NESTOR.read_text(encoding="utf-8"))
    return raw["allowedTools"], raw["deniedTools"]


class RulesTest(unittest.TestCase):
    def test_read_denials_and_scoped_writes_become_rules(self):
        allowed, denied = nestor_tools()
        rules = agy_guard.rules(allowed, denied)
        self.assertIn("**/*.env", rules["readDeny"])
        self.assertIn("~/.ssh/**", rules["readDeny"])
        self.assertEqual(rules["writeAllow"], {"Write": [], "Edit": ["dev-tools/talos/state/nestor/map.md"],
                                               "NotebookEdit": []})

    def test_a_plain_allow_leaves_the_write_tool_unrestricted(self):
        rules = agy_guard.rules(["Edit", "Write"], ["Read(**/*.env)"])
        self.assertEqual(rules, {"readDeny": ["**/*.env"], "writeAllow": {}})
        self.assertEqual(agy_guard.rules(["Edit"], ["MultiEdit"])["writeAllow"], {"Edit": []})

    def test_a_scoped_allow_restricts_every_write_tool_not_allowed_outright(self):
        rules = agy_guard.rules(["Read", "Edit(notes.md)"], [])
        self.assertEqual(rules["writeAllow"], {"Write": [], "Edit": ["notes.md"], "NotebookEdit": []})
        self.assertEqual(agy_guard.rules(["Write", "Edit(notes.md)"], [])["writeAllow"],
                         {"Edit": ["notes.md"], "NotebookEdit": []})

    def test_covered_names_what_the_guard_keeps(self):
        _, denied = nestor_tools()
        kept = agy_guard.covered(denied)
        self.assertIn("PowerShell", kept)
        self.assertIn("Write", kept)
        self.assertIn("Read(**/.env*)", kept)
        self.assertNotIn("Bash(git:*)", kept)
        self.assertNotIn("mcp__gaia__gaia_create_issue", kept)

    def test_scoped_writes(self):
        self.assertTrue(agy_guard.scoped_writes(["Read", "Edit(a/b.md)"]))
        self.assertFalse(agy_guard.scoped_writes(["Read", "Edit"]))


class VerdictTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())             # the workspace
        self.run = self.root / ".runs" / "issue-1"       # the run folder, with a dev-tools link into it
        (self.root / "dev-tools" / "gaia-mcp").mkdir(parents=True)
        self.run.mkdir(parents=True)
        os.symlink(self.root / "dev-tools", self.run / "dev-tools")
        allowed, denied = nestor_tools()
        self.rules = {**agy_guard.rules(allowed, denied), "bases": [str(self.run), str(self.root)]}

    def verdict(self, name, **args):
        return agy_guard.verdict({"name": name, "args": args}, str(self.run), self.rules)

    def test_denied_paths_are_blocked_in_every_form(self):
        for path in ("dev-tools/gaia-mcp/gaia-mcp.env", str(self.run / "dev-tools" / "gaia-mcp" / "x.py"),
                     str(self.root / "dev-tools" / "gaia-mcp" / "server.py"), "gaia/.env",
                     "dev-tools/talos/config.local.json", "~/.ssh/id_ed25519", "~/.git-credentials"):
            with self.subTest(path):
                self.assertIn("denied to this agent", self.verdict("view_file", AbsolutePath=path) or "")

    def test_a_folder_glob_covers_the_folder_itself(self):
        self.assertIsNotNone(self.verdict("grep_search", Query="PASSWORD", SearchPath="dev-tools/gaia-mcp"))
        self.assertIsNotNone(self.verdict("list_dir", DirectoryPath=str(self.root / "dev-tools" / "gaia-mcp")))

    def test_other_paths_and_text_arguments_pass(self):
        self.assertIsNone(self.verdict("view_file", AbsolutePath="gaia/app/Model.php"))
        self.assertIsNone(self.verdict("grep_search", Query="**/*.env", SearchPath="gaia"))
        self.assertIsNone(self.verdict("find_by_name", Pattern="*.env", SearchDirectory="gaia"))
        self.assertIsNone(self.verdict("run_command", CommandLine="cat dev-tools/gaia-mcp/gaia-mcp.env"))

    def test_writes_are_kept_to_the_allowed_paths(self):
        self.assertIsNone(self.verdict("replace_file_content", TargetFile="dev-tools/talos/state/nestor/map.md",
                                       ReplacementContent="x"))
        self.assertIn("only dev-tools/talos/state/nestor/map.md",
                      self.verdict("replace_file_content", TargetFile="gaia/app/x.php") or "")
        self.assertIn("Write of", self.verdict("write_to_file", TargetFile="dev-tools/talos/state/nestor/map.md",
                                               CodeContent="x") or "")
        self.assertIsNotNone(self.verdict("notebook_edit", AbsolutePath="n.ipynb"))

    def test_a_restricted_write_without_a_path_it_can_check_is_denied(self):
        self.assertIn("names no path", self.verdict("replace_file_content", Target="map.md") or "")
        self.assertIsNotNone(self.verdict("generate_image", Prompt="a cat"))
        self.assertIsNotNone(self.verdict("notebook_execution", Cell="1"))

    def test_list_valued_paths_and_file_urls_are_checked(self):
        self.assertIsNotNone(self.verdict("view_file", AbsolutePath=["gaia/.env"]))
        self.assertIsNotNone(self.verdict("sed_file", Files=["gaia/app/x.php"], Script="s/a/b/"))
        self.assertIsNotNone(self.verdict("read_url_content", Url=f"file://{self.root}/gaia/.env"))
        self.assertIsNone(self.verdict("read_url_content", Url="https://example.com/.env"))

    def test_a_write_is_checked_against_the_file_the_os_opens(self):
        deep = self.root / "deep" / "er"
        deep.mkdir(parents=True)
        os.symlink(deep, self.run / "hop")      # run/hop/.. is root/deep to the OS, run/ to normpath
        sneaky = str(self.run / "hop" / ".." / "dev-tools" / "talos" / "state" / "nestor" / "map.md")
        self.assertIsNotNone(self.verdict("replace_file_content", TargetFile=sneaky))
        real = str(self.root / "dev-tools" / "talos" / "state" / "nestor" / "map.md")
        self.assertIsNone(self.verdict("replace_file_content", TargetFile=real))

    def test_reads_through_the_runtime_copy_count_as_dev_tools(self):
        runtime = self.root / ".dev-tools-runtime"
        (runtime / "odysseus").mkdir(parents=True)
        rules = {**self.rules, "aliases": {"dev-tools": str(runtime)}}
        call = {"name": "view_file", "args": {"AbsolutePath": str(runtime / "odysseus" / "odysseus")}}
        self.assertIsNotNone(agy_guard.verdict(call, str(self.run), rules))
        self.assertIsNone(agy_guard.verdict(call, str(self.run), self.rules))

    def test_without_write_rules_writes_pass(self):
        rules = {"readDeny": [], "writeAllow": {}, "bases": [str(self.run)]}
        self.assertIsNone(agy_guard.verdict({"name": "write_to_file", "args": {"TargetFile": "a.txt"}},
                                            str(self.run), rules))


class HookTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.runtime = self.folder / "runtime"
        self.runtime.mkdir()
        self.rules = self.folder / agy_guard.RULES_FILE
        agy_guard.write_rules(self.rules, {"readDeny": ["**/*.env"], "writeAllow": {}}, [self.folder])

    def hook(self, call, rules=None):
        script = Path(agy_hook.__file__)
        argv = [sys.executable, str(script), str(self.runtime)] + ([str(rules)] if rules else [])
        out = subprocess.run(argv, input=json.dumps({"toolCall": call, "cwd": str(self.folder)}),
                             capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_the_hook_denies_a_read_the_rules_deny(self):
        decision = self.hook({"name": "view_file", "args": {"AbsolutePath": "gaia/.env"}}, self.rules)
        self.assertEqual(decision["decision"], "deny")
        self.assertEqual(self.hook({"name": "view_file", "args": {"AbsolutePath": "gaia/a.php"}}, self.rules), {})

    def test_the_runtime_guard_still_applies_with_rules(self):
        decision = self.hook({"name": "write_file", "args": {"Path": str(self.runtime / "x.py")}}, self.rules)
        self.assertEqual(decision["decision"], "deny")

    def test_a_rules_file_that_is_not_whole_denies(self):
        for text in ("{}", "null", '{"readDeny": []}'):
            with self.subTest(text):
                self.rules.write_text(text, encoding="utf-8")
                decision = self.hook({"name": "view_file", "args": {"AbsolutePath": "a.php"}}, self.rules)
                self.assertEqual(decision["decision"], "deny")
        self.assertIsNone(agy_hook.verdict({"name": "view_file", "args": {}}, str(self.folder), str(self.runtime)))

    def test_an_unreadable_rules_file_denies(self):
        decision = self.hook({"name": "view_file", "args": {"AbsolutePath": "a.php"}}, self.folder / "missing.json")
        self.assertEqual(decision["decision"], "deny")

    def test_the_command_names_the_rules_file(self):
        self.assertTrue(agy_hook.command(self.runtime, rules=self.rules).endswith(self.rules.as_posix()))
        self.assertTrue(agy_hook.command(self.runtime).endswith(self.runtime.as_posix()))


if __name__ == "__main__":
    unittest.main()
