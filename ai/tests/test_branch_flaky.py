"""A full run's unexpected failure outside the diff is re-run on the branch (adt-5595): one that passes a re-run is
flaky and doesn't block; one that fails every re-run, or that sits in a test the diff touches, still fails."""

import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import branchflaky, tests  # noqa: E402

CASE = "issue-tags-create"


def result(failures, suite="api", ran=3, summary=None, **kw):
    return tests.SuiteResult(suite, summary or f"{suite}: run", list(failures), "log", 1 if failures else 0,
                             len(failures), ran, **kw)


class InDiffTest(unittest.TestCase):
    def test_a_name_in_the_added_text_is_in_the_diff(self):
        self.assertTrue(branchflaky.in_diff(CASE, f'  "id": "{CASE}",', []))

    def test_an_untouched_case_is_not(self):
        self.assertFalse(branchflaky.in_diff(CASE, '"id": "other-case"', ["app/x.php"]))

    def test_qunit_module_or_test_name_in_the_added_text(self):
        name = "Acceptance | Issue tags: it adds a tag"
        self.assertTrue(branchflaky.in_diff(name, "module('Acceptance | Issue tags', function", []))
        self.assertTrue(branchflaky.in_diff(name, "test('it adds a tag', async", []))
        self.assertFalse(branchflaky.in_diff(name, "test('it removes a tag'", []))

    def test_pytest_node_in_a_changed_file(self):
        name = "code/tests/test_kb.py::KbTest::test_sync[slow]"
        self.assertTrue(branchflaky.in_diff(name, "", ["tests/test_kb.py"]))
        self.assertTrue(branchflaky.in_diff(name, "def test_sync(self):", []))
        self.assertFalse(branchflaky.in_diff(name, "", ["tests/test_other.py"]))

    def test_phpunit_class_in_a_changed_file(self):
        name = "Tests\\Unit\\IssueTagTest::testCreate"
        self.assertTrue(branchflaky.in_diff(name, "", ["tests/Unit/IssueTagTest.php"]))
        self.assertFalse(branchflaky.in_diff(name, "", ["tests/Unit/OtherTest.php"]))

    def test_devtools_unittest_module_changed(self):
        name = "ai:test_x (test_lib.LibTest.test_x)"
        self.assertTrue(branchflaky.in_diff(name, "", ["ai/tests/test_lib.py"]))
        self.assertFalse(branchflaky.in_diff(name, "", ["ai/tests/test_kb.py"]))


class ConfirmTest(unittest.TestCase):
    def confirm(self, reruns, runs=None, known=(), eligible=lambda n: True, times=2):
        asked = []
        results = iter(reruns)

        def rerun(suite, names):
            asked.append((suite, names))
            return next(results)
        with mock.patch.object(branchflaky, "say"):
            got = branchflaky.confirm(runs or [result([CASE, "known-one"])], lambda suite: set(known), eligible,
                                      rerun, times)
        return got, asked

    def test_a_failure_that_passes_a_rerun_is_flaky(self):
        got, asked = self.confirm([result([])], known=("known-one",))
        self.assertEqual(got, {"api": {CASE}})
        self.assertEqual(asked, [("api", [CASE])])

    def test_a_failure_that_fails_every_rerun_is_not(self):
        got, asked = self.confirm([result([CASE]), result([CASE])], known=("known-one",))
        self.assertEqual(got, {})
        self.assertEqual(len(asked), 2)

    def test_passing_the_second_rerun_is_enough_and_only_the_rest_run_again(self):
        got, asked = self.confirm([result(["b"]), result([])], runs=[result(["a", "b"])])
        self.assertEqual(got, {"api": {"a", "b"}})
        self.assertEqual(asked, [("api", ["a", "b"]), ("api", ["b"])])

    def test_a_failure_in_the_diff_is_not_rerun(self):
        got, asked = self.confirm([], eligible=lambda n: n != CASE, known=("known-one",))
        self.assertEqual((got, asked), ({}, []))

    def test_a_rerun_that_says_nothing_is_no_evidence(self):
        for empty in (result([], ran=0), result([], summary="no summary (see log)"), result([], interrupted=True)):
            got, _ = self.confirm([empty, empty], known=("known-one",))
            self.assertEqual(got, {}, empty)

    def test_a_suite_that_cannot_rerun_is_left_alone(self):
        got, asked = self.confirm([None], runs=[result(["error 1"], suite="lint")])
        self.assertEqual(got, {})
        self.assertEqual(len(asked), 1)

    def test_zero_reruns_turns_it_off(self):
        self.assertEqual(self.confirm([], times=0, known=("known-one",)), ({}, []))

    def test_a_rerun_that_ran_fewer_tests_than_it_named_is_no_evidence(self):
        got, _ = self.confirm([result([], ran=1), result([], ran=1)], runs=[result(["a", "b"])])
        self.assertEqual(got, {})

    def test_a_rerun_that_raises_leaves_the_failure_unexpected(self):
        def rerun(suite, names):
            raise RuntimeError("docker is down")
        with mock.patch.object(branchflaky, "say"):
            got = branchflaky.confirm([result([CASE])], lambda suite: set(), lambda n: True, rerun, 2)
        self.assertEqual(got, {})

    def test_a_boolean_setting_is_not_a_count(self):
        with mock.patch.object(branchflaky, "config", return_value={"flakyReruns": True}):
            self.assertEqual(branchflaky.reruns(), branchflaky.DEFAULT_RERUNS)


class RecordTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        patch = mock.patch.object(branchflaky, "STATE_DIR", Path(d.name))
        patch.start()
        self.addCleanup(patch.stop)
        lock = mock.patch.object(branchflaky, "state_locked", return_value=mock.MagicMock())
        lock.start()
        self.addCleanup(lock.stop)

    def test_records_each_flaky_test_and_keeps_the_newest(self):
        at = datetime(2026, 12, 13, tzinfo=timezone.utc)
        with mock.patch.object(branchflaky, "KEEP_RECORDS", 2):
            branchflaky.record("gaia", {"api": {"a"}}, "claude-issue-1", "sha1", at)
            branchflaky.record("gaia", {"api": {"c", "b"}}, "claude-issue-2", "sha2", at)
        got = branchflaky.load("gaia")
        self.assertEqual([(e["name"], e["branch"], e["base"]) for e in got],
                         [("b", "claude-issue-2", "sha2"), ("c", "claude-issue-2", "sha2")])
        self.assertEqual(got[0]["at"], "2026-12-13T00:00:00+00:00")

    def test_an_unreadable_record_is_empty(self):
        (branchflaky.STATE_DIR / "flaky-gaia.json").write_text("{", encoding="utf-8")
        self.assertEqual(branchflaky.load("gaia"), [])


class RerunTargetsTest(unittest.TestCase):
    def test_per_suite(self):
        self.assertEqual(tests.branch_rerun_targets("gaia", "api", ["a", "b"]), {"api": "a|b"})
        self.assertEqual(tests.branch_rerun_targets("gaia", "phpunit", ["x"]), {})
        self.assertEqual(tests.branch_rerun_targets("prometheus", "ember", ["M | N: it (works)"]),
                         {"ember": r"/(M \| N: it \(works\))/i"})
        self.assertIsNone(tests.branch_rerun_targets("prometheus", "lint", ["x"]))
        for repo, suite in (("hermes", "hermes"), ("ares", "pytest")):
            self.assertEqual(tests.branch_rerun_targets(repo, suite, ["x"]), {})
        for suite in ("acl", "client", "search"):
            self.assertIsNone(tests.branch_rerun_targets("gaia", suite, ["x"]))
        self.assertEqual(tests.branch_rerun_targets("mnemosyne", "mnemosyne", ["t.py::a"]),
                         {"mnemosyne": r"/t\.py::a/"})


class RunAndRecordTest(unittest.TestCase):
    def run_it(self, reruns, full=True, added="", diff=(), clean_base=False, record=None):
        said, recorded = [], []
        runs = iter([result([CASE])] + list(reruns))
        args = mock.Mock(slot=None, filter=None, no_baseline=False)
        with mock.patch.object(tests, "run_suite", side_effect=lambda *a, **k: next(runs)) as run_suite, \
                mock.patch.object(tests, "git", return_value="newsha12345"), \
                mock.patch.object(tests.branchflaky, "diff_of", return_value=(added, []) if diff == () else diff), \
                mock.patch.object(tests.baseline, "is_clean_base", return_value=clean_base), \
                mock.patch.object(tests.baseline, "load", return_value={}), \
                mock.patch.object(tests.baseline, "require", return_value={}), \
                mock.patch.object(tests.flaky, "confirm", return_value=set()), \
                mock.patch.object(tests.branchflaky, "reruns", return_value=2), \
                mock.patch.object(tests.branchflaky, "record", side_effect=record or (lambda *a: recorded.append(a))), \
                mock.patch.object(tests.branchflaky, "say"), \
                mock.patch.object(tests.results, "tree_fingerprint"), \
                mock.patch.object(tests.results, "changed_since", return_value=False), \
                mock.patch.object(tests.results, "record"), mock.patch.object(tests, "say", said.append):
            rc = tests._run_and_record(args, "hermes", "/src", {}, full, ["api"])
        return rc, said, recorded, run_suite

    def test_a_new_failure_that_passes_a_rerun_does_not_block_and_is_named(self):
        rc, said, recorded, _ = self.run_it([result([])])
        self.assertEqual(rc, 0)
        self.assertIn(f"  FAIL {CASE}  (flaky: passed on a re-run on the branch; not caused by the diff)", said)
        self.assertEqual(recorded, [("hermes", {"api": {CASE}}, "newsha12345", "newsha12345")])

    def test_a_failure_caused_by_the_branch_still_blocks(self):
        rc, said, recorded, run_suite = self.run_it([result([CASE]), result([CASE])])
        self.assertEqual(rc, 1)
        self.assertIn(f"  FAIL {CASE}  <-- unexpected", said)
        self.assertEqual((recorded, run_suite.call_count), ([], 3))

    def test_a_failure_in_the_diff_is_not_rerun(self):
        rc, _, _, run_suite = self.run_it([], added=f'"{CASE}"')
        self.assertEqual((rc, run_suite.call_count), (1, 1))

    def test_a_targeted_run_is_not_rerun(self):
        rc, _, _, run_suite = self.run_it([], full=False)
        self.assertEqual((rc, run_suite.call_count), (1, 1))

    def test_an_unreadable_diff_is_not_rerun(self):
        rc, _, _, run_suite = self.run_it([], diff=None)
        self.assertEqual((rc, run_suite.call_count), (1, 1))

    def test_a_clean_checkout_of_the_base_is_not_rerun(self):
        rc, _, _, run_suite = self.run_it([], clean_base=True)
        self.assertEqual((rc, run_suite.call_count), (1, 1))

    def test_a_record_that_fails_keeps_the_verdict(self):
        def broken(*a):
            raise OSError("disk full")
        rc, said, _, _ = self.run_it([result([])], record=broken)
        self.assertEqual(rc, 0)
        self.assertTrue(any("couldn't record" in line for line in said))


class DiffOfTest(unittest.TestCase):
    def test_git_failing_gives_no_diff(self):
        with mock.patch.object(branchflaky, "git", side_effect=RuntimeError("bad revision")), \
                mock.patch.object(branchflaky, "say"):
            self.assertIsNone(branchflaky.diff_of("hermes", "deadbeef"))

    def test_added_lines_changed_and_untracked_files(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "new_test.py").write_text("def test_new(): pass", encoding="utf-8")
            out = {("diff", "-U0", "abc", "--"): "+++ b/x.py\n+def test_x():\n-old",
                   ("diff", "--name-only", "abc", "--"): "x.py", ("ls-files", "-o", "--exclude-standard"): "new_test.py"}
            with mock.patch.object(branchflaky, "git", side_effect=lambda repo, *a: out[a]), \
                    mock.patch.object(branchflaky, "repo_dir", return_value=d):
                added, changed = branchflaky.diff_of("hermes", "abc")
        self.assertEqual(added, "def test_x():\ndef test_new(): pass")
        self.assertEqual(changed, ["x.py", "new_test.py"])


if __name__ == "__main__":
    unittest.main()
