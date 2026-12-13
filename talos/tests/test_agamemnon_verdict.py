"""Reading `ai test`'s FAIL lines: names with spaces, and every label `ai test` prints after them (adt-5492)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib.agamemnon import lint, verdict  # noqa: E402

OUTPUT = ("api client: 2 failed\n"
          "  FAIL docassist-create-ares-unavailable  (known: flaky on base, failed again on a re-run of abc12345)\n"
          "  FAIL Feature: Docs | status: Scenario: a reload  <-- unexpected\n"
          "  FAIL app/a.js:3:1 no-unused-vars  (known)\n"
          "  FAIL bare-name\n"
          "RESULT: FAIL\n")


class VerdictTest(unittest.TestCase):
    def test_names_are_split_from_every_label(self):
        self.assertEqual(verdict.failures(OUTPUT), ["docassist-create-ares-unavailable",
                                                    "Feature: Docs | status: Scenario: a reload",
                                                    "app/a.js:3:1 no-unused-vars", "bare-name"])

    def test_the_branch_flaky_label_is_split_off(self):
        line = "  FAIL issue-tags-create  (flaky: passed on a re-run on the branch; not caused by the diff)\n"
        self.assertEqual(verdict.failures(line), ["issue-tags-create"])

    def test_failing_keeps_only_requested_names_found_on_fail_lines(self):
        self.assertEqual(verdict.failing(["Scenario: a reload", "bare-name", "passes"], OUTPUT),
                         ["Scenario: a reload", "bare-name"])

    def test_lint_errors_drop_the_flaky_label_too(self):
        self.assertIn("docassist-create-ares-unavailable", lint.errors(OUTPUT))


if __name__ == "__main__":
    unittest.main()
