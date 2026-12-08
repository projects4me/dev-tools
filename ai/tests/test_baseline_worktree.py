"""baseline.worktree(): reuse a healthy baseline checkout, rebuild a missing one or one whose .git link is broken."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import baseline  # noqa: E402

SHA = "05bd9ab3" + "0" * 32


class WorktreeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.path = self.dir / "baseline" / "ares"
        self.said = []
        self._patch("BASELINE_DIR", new=self.dir / "baseline")
        self._patch("say", new=self.said.append)
        self.git = self._patch("git")
        self.run_ = self._patch("run")

    def _patch(self, name, **kwargs):
        patcher = mock.patch.object(baseline, name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _checkout(self, link=None):
        """A baseline folder with a leftover file and, if given, `link` as its .git file's content."""
        self.path.mkdir(parents=True)
        (self.path / "stale.txt").write_text("left from the old checkout", encoding="utf-8")
        if link is not None:
            (self.path / ".git").write_text(link, encoding="utf-8")

    def _admin_dir(self):
        admin = self.dir / "repo" / ".git" / "worktrees" / "ares2"
        admin.mkdir(parents=True)
        return admin

    def _added(self):
        return [c.args for c in self.git.call_args_list if c.args[1:3] == ("worktree", "add")]

    def assert_rebuilt(self):
        self.assertFalse((self.path / "stale.txt").exists())
        self.git.assert_any_call("ares", "worktree", "prune")
        self.assertEqual(self._added(), [("ares", "worktree", "add", "--detach", "-f", str(self.path), SHA)])
        self.run_.assert_not_called()

    def assert_reused(self):
        self.assertTrue((self.path / "stale.txt").exists())
        self.assertEqual(self._added(), [])
        self.assertEqual([c.args[0] for c in self.run_.call_args_list], [
            ["git", "-C", str(self.path), "checkout", "-q", "--detach", "-f", SHA],
            ["git", "-C", str(self.path), "clean", "-qfd"],
        ])

    def test_missing_folder_is_added(self):
        self.assertEqual(baseline.worktree("ares", SHA), self.path)
        self.assert_rebuilt()
        self.assertFalse(any("rebuilding" in line for line in self.said))

    def test_folder_without_git_is_rebuilt(self):
        self._checkout()
        baseline.worktree("ares", SHA)
        self.assert_rebuilt()

    def test_link_to_a_windows_path_is_rebuilt(self):
        # A workspace moved from Windows: the .git file still names D:/…/worktrees/ares5, which git can't open.
        self._checkout("gitdir: D:/Claude/Workspace/Projects/Pr4M/.git/modules/ares/worktrees/ares5\n")
        baseline.worktree("ares", SHA)
        self.assert_rebuilt()
        self.assertTrue(any("rebuilding" in line for line in self.said))

    def test_link_to_a_pruned_admin_folder_is_rebuilt(self):
        self._checkout(f"gitdir: {self.dir / 'repo' / '.git' / 'worktrees' / 'gone'}\n")
        baseline.worktree("ares", SHA)
        self.assert_rebuilt()

    def test_git_file_without_a_gitdir_line_is_rebuilt(self):
        self._checkout("not a git link\n")
        baseline.worktree("ares", SHA)
        self.assert_rebuilt()

    def test_healthy_worktree_is_reused(self):
        self._checkout(f"gitdir: {self._admin_dir()}\n")
        baseline.worktree("ares", SHA)
        self.assert_reused()

    def test_relative_link_is_followed_from_the_checkout(self):
        self._admin_dir()
        self._checkout("gitdir: ../../repo/.git/worktrees/ares2\n")
        baseline.worktree("ares", SHA)
        self.assert_reused()

    def test_git_directory_is_reused(self):
        self._checkout()
        (self.path / ".git").mkdir()
        baseline.worktree("ares", SHA)
        self.assert_reused()


if __name__ == "__main__":
    unittest.main()
