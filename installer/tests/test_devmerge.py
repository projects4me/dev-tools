"""Unit tests for devmerge: the working tree merged with origin/dev, on real throwaway git repos."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import devmerge  # noqa: E402

ENV = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.autocrlf=false", "-c", "init.defaultBranch=dev"]


def git(cwd, *args):
    return subprocess.run(["git", *ENV, "-C", str(cwd), *args], capture_output=True, text=True, check=True,
                          stdin=subprocess.DEVNULL).stdout.strip()


def write(root, rel, text):
    p = Path(root) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8", newline="\n")


class Repos:
    """An `upstream` repo on branch dev and a clone `work` on a feature branch."""

    def __init__(self, tmp):
        self.up, self.work = Path(tmp) / "up", Path(tmp) / "work"
        self.up.mkdir()
        git(self.up, "init", "-q")
        write(self.up, "a.txt", "a1\na2\na3\na4\na5\n")
        write(self.up, "b.txt", "b\n")
        write(self.up, "gone.txt", "gone\n")
        write(self.up, ".gitignore", "ignored/\n")
        git(self.up, "add", "-A")
        git(self.up, "commit", "-qm", "base")
        git(tmp, "clone", "-q", str(self.up), str(self.work))
        git(self.work, "checkout", "-qb", "feature")

    def dev_commit(self, files, delete=()):
        for rel, text in files.items():
            write(self.up, rel, text)
        for rel in delete:
            (self.up / rel).unlink()
        git(self.up, "add", "-A")
        git(self.up, "commit", "-qm", "dev")

    def blob(self, merge, rel):
        return devmerge.read_blobs(self.work, [merge.files[rel].sha])[merge.files[rel].sha].decode()


class MergeWithDevTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.r = Repos(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def prepare(self):
        return devmerge.prepare(self.r.work)

    def test_dev_already_in_the_branch_differs_in_nothing(self):
        write(self.r.work, "a.txt", "local edit\n")         # uncommitted work is never "dev's"
        merge, lines = self.prepare()
        self.assertEqual(merge.files, {})
        self.assertEqual(merge.commit, git(self.r.up, "rev-parse", "HEAD"))
        self.assertEqual(lines, [f"p4m: merged with origin/dev {merge.short} (already in the branch)"])

    def test_dev_changes_come_in_and_the_branch_keeps_its_own(self):
        write(self.r.work, "b.txt", "branch b\n")           # uncommitted
        write(self.r.work, "new.txt", "untracked\n")        # untracked, not ignored
        write(self.r.work, "ignored/x.txt", "x\n")
        self.r.dev_commit({"a.txt": "a1\na2\na3\na4\nDEV\n", "dev-new.txt": "from dev\n"}, delete=["gone.txt"])
        status = git(self.r.work, "status", "--porcelain")
        merge, lines = self.prepare()
        self.assertEqual(set(merge.files), {"a.txt", "dev-new.txt", "gone.txt"})
        self.assertEqual(self.r.blob(merge, "dev-new.txt"), "from dev\n")
        self.assertIsNone(merge.files["gone.txt"])
        self.assertEqual(merge.commit, git(self.r.up, "rev-parse", "HEAD"))
        self.assertIn("3 file(s) differ", lines[-1])
        # the checkout, its index and its files are untouched
        self.assertEqual(git(self.r.work, "status", "--porcelain"), status)
        self.assertEqual((self.r.work / "a.txt").read_text(encoding="utf-8"), "a1\na2\na3\na4\na5\n")

    def test_a_file_both_sides_changed_is_merged(self):
        write(self.r.work, "a.txt", "BRANCH\na2\na3\na4\na5\n")
        self.r.dev_commit({"a.txt": "a1\na2\na3\na4\nDEV\n"})
        merge, _ = self.prepare()
        self.assertEqual(self.r.blob(merge, "a.txt"), "BRANCH\na2\na3\na4\nDEV\n")

    def test_a_conflict_names_the_files(self):
        write(self.r.work, "a.txt", "a1\na2\na3\na4\nBRANCH\n")
        git(self.r.work, "commit", "-qam", "branch")
        self.r.dev_commit({"a.txt": "a1\na2\na3\na4\nDEV\n"})
        with self.assertRaises(devmerge.DevMergeConflict) as e:
            self.prepare()
        self.assertEqual(e.exception.paths, ["a.txt"])
        self.assertEqual(devmerge.conflict_line(e.exception),
                         "p4m: conflicts with dev: merge origin/dev into the branch first (a.txt)")

    def test_a_conflicted_name_with_a_space_and_unicode_comes_back_unquoted(self):
        name = "caf\u00e9 x.txt"
        write(self.r.work, name, "branch\n")
        git(self.r.work, "add", "-A")
        git(self.r.work, "commit", "-qm", "branch")
        self.r.dev_commit({name: "dev\n"})
        with self.assertRaises(devmerge.DevMergeConflict) as e:
            self.prepare()
        self.assertEqual(e.exception.paths, [name])

    def test_a_failed_fetch_marks_the_merge_stale(self):
        self.prepare()
        git(self.r.work, "remote", "set-url", "origin", str(Path(self.r.work).parent / "gone"))
        merge, lines = self.prepare()
        self.assertIsNotNone(merge)
        self.assertTrue(lines[0].startswith("p4m: could not fetch origin/dev"))
        self.assertIn(" [stale: fetch failed]", lines[-1])

    def test_dev_moving_after_a_fetch_is_picked_up(self):
        self.assertEqual(self.prepare()[0].files, {})
        self.r.dev_commit({"b.txt": "dev b\n"})
        self.assertEqual(set(self.prepare()[0].files), {"b.txt"})

    def test_no_dev_ref_runs_unmerged(self):
        git(self.r.work, "remote", "remove", "origin")
        merge, lines = self.prepare()
        self.assertIsNone(merge)
        self.assertTrue(lines[0].startswith("p4m: could not fetch origin/dev"))
        self.assertTrue(lines[-1].startswith("p4m: not merged with dev: no origin/dev"))

    def test_read_blobs_reads_several_in_one_call(self):
        a = git(self.r.work, "rev-parse", "HEAD:a.txt")
        b = git(self.r.work, "rev-parse", "HEAD:b.txt")
        self.assertEqual(devmerge.read_blobs(self.r.work, [a, b, a]), {a: b"a1\na2\na3\na4\na5\n", b: b"b\n"})
        self.assertEqual(devmerge.read_blobs(self.r.work, []), {})


if __name__ == "__main__":
    unittest.main()
