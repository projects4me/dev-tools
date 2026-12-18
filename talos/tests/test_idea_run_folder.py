"""The folder an agy ideas turn runs in (adt-5845)."""

import os
import sys
import tempfile
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import workspaces  # noqa: E402
from lib.ideas import run_folder  # noqa: E402


class RunFolderTest(unittest.TestCase):
    def setUp(self):
        self.root, self.tools = Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp())
        (self.root / "dev-tools" / "talos" / "state" / "nestor").mkdir(parents=True)
        (self.root / ".claude" / "skills").mkdir(parents=True)
        (self.root / "CLAUDE.md").write_text("# workspace", encoding="utf-8")

    def test_the_folder_looks_like_the_workspace_to_a_claude_turn(self):
        folder = run_folder.prepare(self.root, self.tools, "nestor-idea7")
        self.assertEqual(folder, self.root / ".runs" / "ideas" / "nestor-idea7")
        self.assertEqual(os.path.realpath(folder / "dev-tools"), os.path.realpath(self.root / "dev-tools"))
        self.assertEqual(os.path.realpath(folder / ".claude"), os.path.realpath(self.root / ".claude"))
        self.assertEqual(os.path.realpath(folder / ".dev-tools-runtime"), os.path.realpath(self.tools))
        self.assertEqual((folder / "CLAUDE.md").read_text(encoding="utf-8"), "# workspace")
        self.assertEqual((self.root / ".runs" / ".gitignore").read_text(encoding="utf-8"), "*\n")
        self.assertTrue((folder / "dev-tools" / "talos" / "state" / "nestor").is_dir())   # the real state

    def test_a_second_turn_reuses_the_folder(self):
        run_folder.prepare(self.root, self.tools, "nestor-idea7")
        (self.root / "CLAUDE.md").write_text("# changed", encoding="utf-8")
        folder = run_folder.prepare(self.root, self.tools, "nestor-idea7")
        self.assertEqual((folder / "CLAUDE.md").read_text(encoding="utf-8"), "# changed")

    def test_a_link_left_at_another_or_a_vanished_target_is_re_pointed(self):
        # a folder made before the workspace moved, or under another tooling copy, still points at the old place
        folder = run_folder.prepare(self.root, self.tools, "nestor-idea7")
        old = Path(tempfile.mkdtemp())
        workspaces.unlink(folder / ".dev-tools-runtime")
        workspaces.link(old, folder / ".dev-tools-runtime")
        gone = Path(tempfile.mkdtemp())
        workspaces.unlink(folder / ".claude")
        workspaces.link(gone, folder / ".claude")
        gone.rmdir()
        run_folder.prepare(self.root, self.tools, "nestor-idea7")
        self.assertEqual(os.path.realpath(folder / ".dev-tools-runtime"), os.path.realpath(self.tools))
        self.assertEqual(os.path.realpath(folder / ".claude"), os.path.realpath(self.root / ".claude"))

    def test_a_missing_workspace_folder_gets_no_link(self):
        (self.root / ".claude" / "skills").rmdir()
        (self.root / ".claude").rmdir()
        folder = run_folder.prepare(self.root, self.tools, "nestor-idea7")
        self.assertFalse(os.path.lexists(folder / ".claude"))
        self.assertTrue((folder / "dev-tools").is_dir())

    def test_a_turn_of_an_engine_that_reads_its_folder_gets_it_prepared(self):
        calls = []
        engine = types.SimpleNamespace(needs_run_folder=True,
                                       prepare=lambda folder, agent, mcp, tools: calls.append((folder, agent, mcp)))
        folder = run_folder.for_turn(engine, "agent", "mcp.json", self.root, self.tools, "nestor-idea7")
        self.assertEqual((folder, calls), (run_folder.path(self.root, "nestor-idea7"),
                                           [(folder, "agent", "mcp.json")]))
        engine.needs_run_folder = False
        self.assertIsNone(run_folder.for_turn(engine, "agent", None, self.root, self.tools, "x"))

    def test_removing_a_folder_leaves_what_its_links_point_at(self):
        folder = run_folder.prepare(self.root, self.tools, "nestor-replay-1")
        (folder / ".agents").mkdir()
        run_folder.remove(self.root, "nestor-replay-1")
        self.assertFalse(folder.exists())
        self.assertTrue((self.root / "dev-tools" / "talos" / "state" / "nestor").is_dir())
        self.assertTrue((self.root / ".claude" / "skills").is_dir())
        run_folder.remove(self.root, "nestor-replay-1")          # already gone: nothing to do


if __name__ == "__main__":
    unittest.main()
