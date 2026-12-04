import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ai"))

from lib import tests  # noqa: E402


class AresSuiteRegistrationTest(unittest.TestCase):
    def test_ares_runs_pytest(self):
        self.assertEqual(tests.SUITES["ares"], ["pytest"])

    def test_pytest_suite_runs_p4m_test_pytest_on_the_checkout(self):
        with mock.patch.object(tests, "_run_logged", return_value=(0, "3 passed in 0.10s\n", "log")) as run, \
                mock.patch.object(tests, "_p4m", side_effect=lambda *a: list(a)):
            r = tests.run_suite("ares", "pytest", "/ws/ares")
        self.assertEqual(run.call_args[0][1], ["test", "pytest", "--src", "/ws/ares"])
        self.assertEqual((r.suite, r.ran, r.failed_count), ("pytest", 3, 0))


class PytestResultTest(unittest.TestCase):
    def judge(self, out, code):
        r = tests._pytest_result(out, "log", code)
        return r, tests.judge(r, set())

    def test_pass_with_skips_is_a_pass(self):
        r, (ok, unexpected) = self.judge("....s.\n635 passed, 1 skipped in 12.34s\n", 0)
        self.assertTrue(ok)
        self.assertEqual((r.ran, r.failed_count, r.failures), (635, 0, []))
        self.assertEqual(r.summary, "pytest: 635 passed, 1 skipped in 12.34s")

    def test_failures_and_errors_are_named_and_counted(self):
        out = ("..F.E\n=========================== short test summary info ============================\n"
               "FAILED tests/test_a.py::test_x - AssertionError: boom\n"
               "ERROR tests/test_b.py::test_y - RuntimeError\n"
               "1 failed, 3 passed, 1 error in 0.50s\n")
        r, (ok, unexpected) = self.judge(out, 1)
        self.assertFalse(ok)
        self.assertEqual(r.failures, ["tests/test_a.py::test_x", "tests/test_b.py::test_y"])
        self.assertEqual((r.failed_count, r.ran), (2, 5))
        self.assertEqual(unexpected, r.failures)

    def test_known_failure_passes(self):
        r = tests._pytest_result("==== short test summary info ====\nFAILED tests/test_a.py::test_x - e\n"
                                 "1 failed, 2 passed in 1s\n", "log", 1)
        self.assertEqual(tests.judge(r, {"tests/test_a.py::test_x"}), (True, []))

    def test_collection_error_counts_as_a_failure(self):
        out = ("==== short test summary info ====\nERROR tests/test_c.py\n"
               "!!! Interrupted: 1 error during collection !!!\n1 error in 0.20s\n")
        r, (ok, _) = self.judge(out, 2)
        self.assertFalse(ok)
        self.assertEqual((r.failures, r.failed_count), (["tests/test_c.py"], 1))

    def test_failure_and_teardown_error_of_one_test_can_be_known(self):
        out = ("==== short test summary info ====\nFAILED tests/test_a.py::test_x - assert 1\n"
               "ERROR tests/test_a.py::test_x - RuntimeError\n1 failed, 2 passed, 1 error in 1s\n")
        r = tests._pytest_result(out, "log", 1)
        self.assertEqual(tests.judge(r, {"tests/test_a.py::test_x"}), (True, []))

    def test_captured_log_lines_are_not_failures_and_spaced_ids_are_whole(self):
        out = ("----- Captured log call -----\nERROR    app.x:mod.py:12 upstream down\n"
               "==== short test summary info ====\nFAILED tests/test_a.py::test_x[a b] - assert 1\n"
               "1 failed, 2 passed in 1s\n")
        r = tests._pytest_result(out, "log", 1)
        self.assertEqual(r.failures, ["tests/test_a.py::test_x[a b]"])

    def test_exit_0_without_summary_is_no_summary(self):
        r, (ok, _) = self.judge("container exited\n", 0)
        self.assertTrue(r.summary.startswith("no summary"))     # what judge and the baseline check for
        self.assertFalse(ok)

    def test_only_skips_is_not_a_pass(self):
        r, (ok, _) = self.judge("ss\n2 skipped in 0.01s\n", 0)
        self.assertEqual(r.ran, 0)
        self.assertFalse(ok)

    def test_verbose_final_line_with_rules(self):
        r = tests._pytest_result("===== 4 passed, 2 warnings in 3.21s =====\n", "log", 0)
        self.assertEqual((r.ran, r.summary), (4, "pytest: 4 passed, 2 warnings in 3.21s"))

    def test_no_summary_fails(self):
        r, (ok, _) = self.judge("docker: no such container\n", 1)
        self.assertIn("no summary", r.summary)
        self.assertFalse(ok)


if __name__ == "__main__":
    unittest.main()
