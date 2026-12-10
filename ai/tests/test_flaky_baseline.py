"""How `ai test` judges a failure against the base (adt-5492): a filtered run on a clean checkout of the base commit
(Agamemnon's test-base) applies no baseline; on a branch, a failure this base commit's one baseline run did not show,
but an earlier base commit did, is re-run on the base: it is known (flaky on the base) only if it fails there again."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import baseline, flaky, tests  # noqa: E402

CASE = "docassist-create-ares-unavailable"


def result(failures, summary="api client: failed"):
    return tests.SuiteResult("api", summary, list(failures), "log", 1 if failures else 0, len(failures), 3)


class StateDirMixin:
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        patch = mock.patch.object(baseline, "STATE_DIR", Path(d.name))
        patch.start()
        self.addCleanup(patch.stop)

    def write(self, commits):
        (baseline.STATE_DIR / "baseline-gaia.json").write_text(
            json.dumps({"schema": baseline.SCHEMA, "commits": commits}), encoding="utf-8")


class RecentFailuresTest(StateDirMixin, unittest.TestCase):
    def test_names_each_failure_with_the_newest_commit_it_failed_on(self):
        self.write({"old": {"api": [CASE, "x"]}, "mid": {"api": [CASE]}, "new": {"api": []}})
        self.assertEqual(baseline.recent_failures("gaia", "api", exclude="new"), {CASE: "mid", "x": "old"})

    def test_the_excluded_commit_and_other_suites_do_not_count(self):
        self.write({"a": {"phpunit": [CASE]}, "b": {"api": ["y"]}})
        self.assertEqual(baseline.recent_failures("gaia", "api", exclude="b"), {})

    def test_no_file_is_no_failures(self):
        self.assertEqual(baseline.recent_failures("gaia", "api", exclude="b"), {})


class ConfirmTest(StateDirMixin, unittest.TestCase):
    def confirm(self, rerun, failures=(CASE, "y", "new-only"), known=("z",)):
        self.write({"old": {"api": [CASE, "y"]}, "new": {"api": ["z"]}})
        ran = []
        with mock.patch.object(baseline, "worktree", return_value="/base"), \
                mock.patch.object(baseline, "drop_container"), mock.patch.object(flaky, "say"):
            got = flaky.confirm("gaia", "new", [result(failures)], lambda suite: set(known),
                                 lambda suite, src, names: (ran.append((suite, src, names)), rerun)[1])
        return got, ran

    def test_a_test_that_fails_again_on_the_base_is_recorded_there(self):
        got, ran = self.confirm(result([CASE, "unasked"]))
        self.assertEqual(got, {CASE})
        self.assertEqual(ran, [("api", "/base", [CASE, "y"])])        # only failures seen on an earlier base commit
        self.assertEqual(baseline.load("gaia", "new")["api"], [CASE, "z"])

    def test_a_test_that_passes_on_the_base_is_not_excused(self):
        got, _ = self.confirm(result([]))
        self.assertEqual(got, set())
        self.assertEqual(baseline.load("gaia", "new")["api"], ["z"])

    def test_a_rerun_without_a_summary_or_a_suite_that_cannot_rerun_excuses_nothing(self):
        self.assertEqual(self.confirm(result([CASE], summary="no summary (see log)"))[0], set())
        self.assertEqual(self.confirm(None)[0], set())

    def test_nothing_is_rerun_without_an_earlier_base_failure(self):
        got, ran = self.confirm(result([CASE]), failures=("new-only",))
        self.assertEqual((got, ran), (set(), []))


class RecheckFilterTest(unittest.TestCase):
    def test_each_suite_reruns_only_the_names_or_whole_or_not_at_all(self):
        self.assertEqual(tests.recheck_filter("gaia", "api", ["a", "b"]), {"api": "a|b"})
        self.assertEqual(tests.recheck_filter("gaia", "phpunit", ["A::t"]), {})
        self.assertEqual(tests.recheck_filter("mnemosyne", "mnemosyne", ["t.py::a b"]), {"mnemosyne": r"/t\.py::a\ b/"})
        self.assertIsNone(tests.recheck_filter("prometheus", "ember", ["x"]))


class JudgeAgainstTheBaseTest(unittest.TestCase):
    def run_it(self, on_clean_base, base=None, confirmed=frozenset(), flt=CASE, no_baseline=False):
        args = mock.Mock(slot=None, filter=flt, no_baseline=no_baseline)
        said, recorded = [], set()          # what confirm adds to the base commit's baseline

        def confirm_rerun(*a):
            recorded.update(confirmed)
            return set(confirmed)
        with mock.patch.object(tests, "run_suite", return_value=result([CASE])), \
                mock.patch.object(tests, "git", return_value="newsha12345"), \
                mock.patch.object(tests.baseline, "is_clean_base", return_value=on_clean_base), \
                mock.patch.object(tests.baseline, "load",
                                  side_effect=lambda *a: {"api": sorted(set((base or {}).get("api", [])) |
                                                                        recorded)}) as load, \
                mock.patch.object(tests.baseline, "require", return_value=base or {}) as require, \
                                mock.patch.object(tests.flaky, "confirm", side_effect=confirm_rerun) as confirm, \
                mock.patch.object(tests.results, "tree_fingerprint"), \
                mock.patch.object(tests.results, "changed_since", return_value=False), \
                mock.patch.object(tests.results, "record"), mock.patch.object(tests, "say", said.append):
            rc = tests._run_and_record(args, "gaia", "/src", {"api": flt}, False, ["api"])
        return rc, said, load, require, confirm

    def test_gaia_filtered_run_on_the_clean_base_applies_no_baseline(self):
        rc, said, load, require, confirm = self.run_it(True, base={"api": [CASE]})
        self.assertEqual(rc, 1)
        load.assert_not_called()
        require.assert_not_called()
        confirm.assert_not_called()
        self.assertIn(f"  FAIL {CASE}  <-- unexpected", said)

    def test_failure_that_fails_again_on_the_base_is_known_flaky(self):
        rc, said, *_ = self.run_it(False, base={"api": []}, confirmed={CASE})
        self.assertEqual(rc, 0)
        self.assertIn(f"  FAIL {CASE}  (known: flaky on base, failed again on a re-run of newsha12)", said)

    def test_failure_fixed_on_the_base_and_broken_again_is_unexpected(self):
        rc, said, *_ = self.run_it(False, base={"api": []}, confirmed=set())
        self.assertEqual(rc, 1)
        self.assertIn(f"  FAIL {CASE}  <-- unexpected", said)

    def test_failure_never_seen_on_the_base_is_unexpected(self):
        rc, said, *_ = self.run_it(False, base={"api": []})
        self.assertEqual(rc, 1)
        self.assertIn(f"  FAIL {CASE}  <-- unexpected", said)

    def test_no_baseline_reruns_nothing(self):
        rc, _, _, _, confirm = self.run_it(False, base={"api": []}, no_baseline=True)
        self.assertEqual(rc, 1)
        confirm.assert_not_called()

    def test_failure_on_this_base_commit_stays_plain_known(self):
        rc, said, *_ = self.run_it(False, base={"api": [CASE]})
        self.assertEqual(rc, 0)
        self.assertIn(f"  FAIL {CASE}  (known)", said)


if __name__ == "__main__":
    unittest.main()
