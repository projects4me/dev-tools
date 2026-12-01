"""Unit tests for Agamemnon's pr-diff verb (the PR's committed changes against its base) and the ci_failed tiers that
let it triage a failure without a base-branch CI run. Run: python -m unittest discover -s tests"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from lib.agamemnon import premise, tool  # noqa: E402
from lib.agamemnon.verbs import Refused  # noqa: E402
import test_agamemnon_aga as base  # noqa: E402
from test_agamemnon_aga import git  # noqa: E402


class PrDiffTest(base.AgaTest):
    def setUp(self):
        super().setUp()
        self.settings.premise = premise.load()

    def committed_workspace(self):
        folder = self.workspace()
        (folder / "app.scss").write_text("a\nb\nc\n", encoding="utf-8")
        git(folder, "add", ".")
        git(folder, "commit", "-m", "base")
        git(folder, "update-ref", "refs/remotes/origin/dev", "HEAD")
        (folder / "app.scss").write_text("a\nb\nz-index: 9;\nc\n", encoding="utf-8")
        (folder / "other.txt").write_text("x\n", encoding="utf-8")
        git(folder, "add", ".")
        git(folder, "commit", "-m", "pr change")
        return folder

    def test_pr_diff_is_a_committed_diff_and_says_whether_the_pr_added_the_line(self):
        self.committed_workspace()
        out = self.aga("ci_failed", "pr-diff")
        self.assertIn("+z-index: 9;", out["diff"])
        self.assertIn("other.txt", out["diff"])
        added = self.aga("ci_failed", "pr-diff", {"target": "app.scss:3"})
        self.assertTrue(added["line_added_by_pr"])
        self.assertNotIn("other.txt", added["diff"])
        self.assertFalse(self.aga("ci_failed", "pr-diff", {"target": "app.scss:1"})["line_added_by_pr"])
        self.assertFalse(self.aga("ci_failed", "pr-diff", {"target": "missing.scss"})["in_diff"])

    def test_pr_diff_is_bounded(self):
        folder = self.committed_workspace()
        (folder / "big.txt").write_text("\n".join(str(i) for i in range(tool.DIFF_LINES + 50)), encoding="utf-8")
        git(folder, "add", ".")
        git(folder, "commit", "-m", "big")
        out = self.aga("ci_failed", "pr-diff", {"target": "big.txt"})
        self.assertTrue(out["truncated"])

    def test_ci_failed_may_run_the_base_checks(self):
        self.assertIn("basetest", premise.load().tiers_for("ci_failed"))

    def test_file_bug_for_ci_needs_a_failing_base_run_when_base_ci_has_none(self):
        self.committed_workspace()
        self.merger.jobs = []
        with self.assertRaisesRegex(Refused, "lint-base|base-ci"):
            self.aga("ci_failed", "file-bug", {"title": "t", "signature": "lint: x", "body": "b"})


NL = chr(10)


class AddedLinesTest(unittest.TestCase):
    def test_added_line_starting_with_plus_signs_is_counted(self):
        patch = NL.join(["diff --git a/x b/x", "--- a/x", "+++ b/x", "@@ -1,2 +1,3 @@", " a", "+++i;", "+b"])
        self.assertEqual(tool._added_lines(patch), {2, 3})

    def test_next_file_header_is_not_counted(self):
        patch = NL.join(["diff --git a/x b/x", "--- a/x", "+++ b/x", "@@ -1 +1,2 @@", " a", "+b",
                           "diff --git a/y b/y", "--- a/y", "+++ b/y", "@@ -1 +1,2 @@", " a", "+c"])
        self.assertEqual(tool._added_lines(patch), {2})


if __name__ == "__main__":
    unittest.main()
