"""A test that newly fails on the base branch, or flakes on several branches, is reported once as a Bug (adt-5596):
the same base failure seen by several runs files one issue, an open bug for the test is commented on, and the FAIL
line names it."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import basebugs, baseline, tests  # noqa: E402

TEST = r"Tests\Unit\ShortCodeBehaviorTest::testRender"


class FakeTracker:
    """Records the calls a report makes; `issues` are what the subject search returns."""

    def __init__(self, issues=(), open_numbers=(), fail=None):
        self.issues, self.open_numbers, self.fail = list(issues), set(open_numbers), fail
        self.created, self.comments, self.searches = [], [], []
        self.next = 7001

    def is_open(self, number):
        return number in self.open_numbers

    def find(self, project, term):
        if self.fail:
            raise self.fail
        self.searches.append((project, term))
        return self.issues

    def create(self, **fields):
        self.created.append(fields)
        number, self.next = self.next, self.next + 1
        self.open_numbers.add(number)
        return {"issueNumber": number, "projectShortcode": "agaia", "url": f"http://ui/agaia/{number}"}

    def comment(self, number, text):
        self.comments.append((number, text))


class Isolated(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        for target, value in ((basebugs, "STATE_DIR"), (baseline, "STATE_DIR")):
            p = mock.patch.object(target, value, Path(d.name))
            p.start()
            self.addCleanup(p.stop)
        for p in (mock.patch.object(basebugs, "state_locked", return_value=mock.MagicMock()),
                  mock.patch.object(basebugs, "config", return_value={"reviewer": "Rev"}),
                  mock.patch.object(basebugs, "say")):
            p.start()
            self.addCleanup(p.stop)

    def base(self, sha, tracker, branch="claude-issue-1", previous="prev0000"):
        return basebugs.report_base_failure("gaia", "phpunit", TEST, "dev", previous, sha, branch, "boom", tracker)


class ReportTest(Isolated):
    def test_several_runs_on_one_base_failure_file_one_bug(self):
        t = FakeTracker()
        refs = {self.base("sha1aaaa", t, branch=f"claude-issue-{n}")["ref"] for n in (1, 2, 3)}
        self.assertEqual(refs, {"agaia-7001"})
        self.assertEqual(len(t.created), 1)
        self.assertEqual(t.comments, [])
        self.assertEqual(len(t.searches), 1, "a reported event doesn't call the tracker again")
        fields = t.created[0]
        self.assertEqual((fields["project"], fields["type"], fields["assignee"], fields["priority"]),
                         ("A Gaia", "Bug", "Rev", "high"))
        self.assertIn(TEST, fields["subject"])
        self.assertIn("prev0000..sha1aaaa", fields["description"])
        self.assertIn("boom", fields["description"])

    def test_open_bug_gets_a_comment_for_a_new_event(self):
        t = FakeTracker()
        self.base("sha1aaaa", t)
        rec = self.base("sha2bbbb", t, branch="claude-issue-9", previous="sha0cccc")
        self.assertEqual(len(t.created), 1)
        self.assertEqual([n for n, _ in t.comments], [7001])
        self.assertIn("claude-issue-9", t.comments[0][1])
        self.assertEqual(rec["events"], ["base:sha1aaaa", "base:sha2bbbb"])

    def test_closed_bug_is_filed_again(self):
        t = FakeTracker()
        self.base("sha1aaaa", t)
        t.open_numbers.clear()
        rec = self.base("sha2bbbb", t)
        self.assertEqual(len(t.created), 2)
        self.assertEqual((rec["ref"], rec["events"]), ("agaia-7002", ["base:sha2bbbb"]))

    def test_open_issue_found_by_subject_is_commented_not_recreated(self):
        found = {"issueNumber": 5052, "projectShortcode": "agaia", "subject": f"phpunit: {TEST} fails on dev",
                 "status": "in_progress", "url": "http://ui/5052"}
        t = FakeTracker(issues=[found])
        rec = self.base("sha1aaaa", t)
        self.assertEqual((t.created, [n for n, _ in t.comments]), ([], [5052]))
        self.assertEqual(rec["ref"], "agaia-5052")
        self.assertEqual(t.searches, [("A Gaia", r"ShortCodeBehaviorTest::testRender")])

    def test_closed_or_unrelated_issues_found_by_search_dont_count(self):
        t = FakeTracker(issues=[{"issueNumber": 1, "subject": f"phpunit: {TEST} fails on dev", "status": "done"},
                                {"issueNumber": 2, "subject": "phpunit: testRender is slow", "status": "new"}])
        self.base("sha1aaaa", t)
        self.assertEqual((len(t.created), t.comments), (1, []))

    def test_open_issue_naming_a_longer_test_doesnt_count(self):
        t = FakeTracker(issues=[{"issueNumber": 3, "subject": f"phpunit: {TEST}Twice fails on dev", "status": "new"}])
        self.base("sha1aaaa", t)
        self.assertEqual((len(t.created), t.comments), (1, []))

    def test_repo_without_a_project_reports_nothing(self):
        t = FakeTracker()
        self.assertIsNone(basebugs.report("nowhere", "unit", "x", "base:s", "s", "d", "c", t))
        self.assertEqual((t.created, t.searches), ([], []))

    def test_tracker_error_reports_nothing_and_retries_next_run(self):
        t = FakeTracker(fail=RuntimeError("gaia down"))
        self.assertIsNone(self.base("sha1aaaa", t))
        self.assertEqual(basebugs.load("gaia"), {})
        t.fail = None
        self.assertEqual(self.base("sha1aaaa", t)["ref"], "agaia-7001")

    def test_no_reviewer_reports_nothing(self):
        t = FakeTracker()
        with mock.patch.object(basebugs, "config", return_value={}):
            self.assertIsNone(self.base("sha1aaaa", t))
        self.assertEqual(t.created, [])

    def test_lock_held_by_another_run_reports_nothing(self):
        t = FakeTracker()
        with mock.patch.object(basebugs, "state_locked", side_effect=basebugs.AiError("busy")):
            self.assertIsNone(self.base("sha1aaaa", t))
        self.assertEqual(t.created, [])

    def test_flaky_event_is_per_branch(self):
        t = FakeTracker()
        for branch in ("a", "a", "b"):
            basebugs.report_flaky("gaia", "api", "case-x", ["a", "b", "c"], branch, "sha1aaaa", "", t)
        self.assertEqual(len(t.created), 1)
        self.assertIn("is flaky", t.created[0]["subject"])
        self.assertEqual(len(t.comments), 1)


class GaiaBugsTest(unittest.TestCase):
    def test_is_open_reads_get_issue_status(self):
        with mock.patch.object(basebugs, "tracker_call", side_effect=[{"status": "in_progress"}, {"status": "done"}]):
            self.assertEqual((basebugs.GaiaBugs().is_open(5), basebugs.GaiaBugs().is_open(6)), (True, False))


class HelpersTest(unittest.TestCase):
    def test_new_on_base(self):
        self.assertEqual(basebugs.new_on_base(["a", "b", "c", "d"], ["a", "b", "c", "e"], ["a"], ["c"]), ["b"])
        self.assertEqual(basebugs.new_on_base(["a"], ["a"], None, []), [], "no earlier commit: nothing is new")

    def test_repeat_offenders_counts_distinct_branches(self):
        entries = [{"suite": "api", "name": "x", "branch": b} for b in ("a", "a", "b", "c")] + \
                  [{"suite": "api", "name": "y", "branch": "a"}, {"suite": "ember", "name": "x", "branch": "d"}]
        found = {"api": {"x", "y"}}
        self.assertEqual(basebugs.repeat_offenders(entries, found, 3), {("api", "x"): ["a", "b", "c"]})
        self.assertEqual(basebugs.repeat_offenders(entries, found, 4), {})

    def test_excerpt_and_search_term(self):
        log = "start\nFAIL case-x\n  - expected 200\n  - got 500\nnext"
        self.assertEqual(basebugs.excerpt(log, "case-x", limit=3), "FAIL case-x\n  - expected 200\n  - got 500")
        self.assertEqual(basebugs.excerpt(log, "other"), "")
        self.assertEqual(basebugs.search_term("Unit | Service | foo: renders (x)"), "Service")
        self.assertEqual(basebugs.search_term("()"), "")

    def test_flaky_after_config(self):
        for value, expected in ((5, 5), (0, 3), (True, 3), ("4", 3)):
            with mock.patch.object(basebugs, "config", return_value={"flakyReportAfter": value}):
                self.assertEqual(basebugs.flaky_after(), expected)


class PreviousTest(Isolated):
    def test_newest_recorded_ancestor_with_the_suite(self):
        baseline.save("gaia", "old", "phpunit", ["a"])
        baseline.save("gaia", "mid", "api", ["b"])
        baseline.save("gaia", "side", "phpunit", ["c"])
        baseline.save("gaia", "new", "phpunit", ["a", "d"])
        ancestors = {"old", "mid"}
        self.assertEqual(baseline.previous("gaia", "new", "phpunit", lambda a, b: a in ancestors), ("old", ["a"]))
        self.assertEqual(baseline.previous("gaia", "new", "ember", lambda a, b: True), (None, None))


class RunWiringTest(Isolated):
    def test_reports_only_this_runs_new_base_failures(self):
        run = tests.SuiteResult("phpunit", "phpunit: run", ["a", "b", "f"], "log", 1, 3, 10)
        base = {"phpunit": ["a", "b", "c"]}
        with mock.patch.object(tests.baseline, "previous", return_value=("prev1234", ["a"])), \
                mock.patch.object(tests, "current_branch", return_value="claude-issue-1"), \
                mock.patch.object(tests, "base_branch", return_value="dev"), \
                mock.patch.object(tests.basebugs, "report_base_failure") as report:
            tests.report_base_failures("gaia", "sha12345", [run], base, {"phpunit": set()})
        report.assert_called_once()
        self.assertEqual(report.call_args.args[:7],
                         ("gaia", "phpunit", "b", "dev", "prev1234", "sha12345", "claude-issue-1"))

    def test_reports_at_most_max_per_run(self):
        names = [f"t{i}" for i in range(basebugs.MAX_PER_RUN + 3)]
        run = tests.SuiteResult("phpunit", "phpunit: run", names, "log", 1, len(names), 10)
        with mock.patch.object(tests.baseline, "previous", return_value=("prev1234", [])), \
                mock.patch.object(tests, "current_branch", return_value="claude-issue-1"), \
                mock.patch.object(tests, "base_branch", return_value="dev"), \
                mock.patch.object(tests, "say"), \
                mock.patch.object(tests.basebugs, "report_base_failure") as report:
            tests.report_base_failures("gaia", "sha12345", [run, run], {"phpunit": names}, {"phpunit": set()})
        self.assertEqual(report.call_count, basebugs.MAX_PER_RUN)

    def test_excused_names_and_runs_without_base_failures_ask_nothing(self):
        run = tests.SuiteResult("phpunit", "phpunit: run", ["a"], "log", 1, 1, 10)
        with mock.patch.object(tests.baseline, "previous") as previous, \
                mock.patch.object(tests.basebugs, "report_base_failure") as report:
            tests.report_base_failures("gaia", "sha", [run], {"phpunit": ["a"]}, {"phpunit": {"a"}})
            tests.report_base_failures("gaia", "sha", [run], {}, {})
        previous.assert_not_called()
        report.assert_not_called()

    def test_fail_line_names_the_bug(self):
        bug = {"ref": "agaia-7001", "url": "http://ui/7001"}
        self.assertEqual(tests.failure_label("a", {"a"}, set(), "sha", bug=bug),
                         "(known)  [bug agaia-7001 http://ui/7001]")
        self.assertEqual(tests.failure_label("a", set(), set(), "sha"), "<-- unexpected")


if __name__ == "__main__":
    unittest.main()
