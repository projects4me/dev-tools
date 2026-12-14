"""ai ci-failures on recorded `gh run view --log-failed` output. Run: python -m unittest discover -s tests"""

import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import cifailures  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "ci"


def recorded(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


def names(result):
    return [(f["kind"], f["name"]) for f in result["failures"]]


class RecordedRunsTest(unittest.TestCase):
    def test_prometheus_run_49181752761_names_the_not_ok_far_above_the_tail(self):
        log = recorded("prometheus-ember-49181752761.log")
        lines = log.splitlines()
        at = next(i for i, l in enumerate(lines) if "not ok 204" in l)
        self.assertGreater(len(lines) - at, 150)          # out of reach of the 150-line tail
        result = cifailures.parse(log)
        self.assertEqual(result["total"], 1)
        failure = result["failures"][0]
        self.assertEqual((failure["job"], failure["step"], failure["kind"], failure["name"]),
                         ("Build-and-Test", "Run Ember test", "ember",
                          "Feature: Docs | History: Scenario: Versions are grouped by day with kind labels"))
        self.assertEqual(failure["detail"],
                         "message: the first day labels\nactual: Yesterday\nexpected: Today,Yesterday")

    def test_gaia_phpunit_crash_and_the_diagnostics_gate_it_starved(self):
        result = cifailures.parse(recorded("gaia-phpunit-fatal-49147350953.log"))
        self.assertEqual([(f["step"], f["kind"]) for f in result["failures"]],
                         [("Run PHPUnit (whole suite, quarantine excluded)", "php-fatal"),
                          ("PHP diagnostics gate (no deprecation or warning in Gaia code)", "diagnostics")])
        self.assertTrue(result["failures"][0]["name"].startswith(
            "Class Gaia\\Tests\\Controller\\Components\\Schedules\\RecordingQueue contains 3 abstract methods"))
        self.assertEqual(result["failures"][1]["name"], "Cannot read logs/php-diagnostics.log")

    def test_gaia_diagnostics_gate_verdict(self):
        self.assertEqual(names(cifailures.parse(recorded("gaia-diagnostics-49126866208.log"))),
                         [("diagnostics", "1 PHP deprecations or warnings in Gaia code: the gate fails.")])

    def test_api_tester_and_phpunit_failures_with_their_messages(self):
        result = cifailures.parse(recorded("gaia-api-phpunit.log"))
        self.assertEqual(names(result), [
            ("api", "nosmtp-settings-test-email-no-host"),
            ("phpunit", "Gaia\\Tests\\Controller\\Components\\Collab\\DocAccessComponentTest::testLockedIsSentOnce"),
            ("phpunit", "Gaia\\Tests\\Libraries\\Runtime\\JobQueueTest::testReplayKeepsOrder")])
        api, first, _ = result["failures"]
        self.assertEqual(api["step"], "Run api-tester (backend)")
        self.assertEqual(api["detail"], "- status: expected 502, got 422\n"
                                        "- jsonEqual: testResult expected 'UNKNOWN_ERROR', got 'SMTP_PASSWORD_REQUIRED'")
        self.assertEqual(first["detail"], "Failed asserting that false is true.")

    def test_lint_errors_name_the_file_relative_to_the_checkout(self):
        self.assertEqual(names(cifailures.parse(recorded("prometheus-lint.log"))), [
            ("lint", "app/components/issue/card.js:12:3 'unused' is assigned a value but never used (no-unused-vars)"),
            ("lint", "app/templates/components/issue/card.hbs:4:2 Unexpected {{log}} usage. (no-log)")])


def gh_log(*lines, job="Lint", step="Run lint tests"):
    return "".join(f"{job}\t{step}\t2026-12-14T00:00:00.0000000Z {line}\n" for line in lines)


class ParseTest(unittest.TestCase):
    def test_node_test_not_ok_with_its_error(self):
        log = gh_log("not ok 3 - legacy classes stay out", "  ---", "  duration_ms: 1.2", "  error: |-",
                     "    found .active in app/styles/x.scss", "  code: 'ERR_ASSERTION'", "  ...")
        self.assertEqual(cifailures.parse(log)["failures"][0] | {"job": None},
                         {"job": None, "step": "Run lint tests", "kind": "node-test",
                          "name": "legacy classes stay out", "detail": "error: found .active in app/styles/x.scss"})

    def test_a_numbered_line_outside_phpunits_list_is_not_a_failure(self):
        self.assertEqual(cifailures.parse(gh_log("1) prepare the database", "2) run"))["total"], 0)

    def test_a_crash_without_a_failure_line_finds_nothing(self):
        self.assertEqual(cifailures.parse(gh_log("Segmentation fault", "##[error]Process completed with exit code 139.")),
                         {"failures": [], "total": 0})

    def test_only_the_first_shown_are_returned_but_all_are_counted(self):
        log = gh_log(*[f"not ok {i} Chrome 1 - [1 ms] - Unit | t{i}" for i in range(cifailures.SHOWN + 5)])
        result = cifailures.parse(log)
        self.assertEqual((len(result["failures"]), result["total"]), (cifailures.SHOWN, cifailures.SHOWN + 5))

    def test_a_negative_value_keeps_its_sign(self):
        log = gh_log("not ok 1 Chrome 1 - [1 ms] - Unit | count", "    ---", "        actual: -1",
                     "        expected: >-", "          -5", "        message: -> wrong", "    ...")
        self.assertEqual(cifailures.parse(log)["failures"][0]["detail"],
                         "message: -> wrong\nactual: -1\nexpected: -5")

    def test_a_lint_error_after_a_blank_line_has_no_file(self):
        log = gh_log("app/x.js", "  1:2  error  Unexpected var  no-var", "", "  3:4  error  stray  rule")
        self.assertEqual(names(cifailures.parse(log)), [("lint", "app/x.js:1:2 Unexpected var (no-var)")])

    def test_lines_without_job_and_step_are_skipped(self):
        self.assertEqual(cifailures.steps("no tabs here\n"), [])


class CommandTest(unittest.TestCase):
    def test_json_output_reads_the_run_with_gh(self):
        with mock.patch.object(cifailures, "ody", return_value=recorded("prometheus-ember-49181752761.log")) as ody, \
                mock.patch.object(cifailures, "say") as say:
            code = cifailures.cmd_ci_failures(SimpleNamespace(repo="prometheus", run="49181752761", json=True))
        self.assertEqual(code, 0)
        ody.assert_called_once_with("prometheus", "gh", "run", "view", "49181752761", "--repo",
                                    "Projects4Me/prometheus", "--log-failed")
        out = json.loads(say.call_args[0][0])
        self.assertEqual((out["run"], out["total"], out["failures"][0]["kind"]), ("49181752761", 1, "ember"))


if __name__ == "__main__":
    unittest.main()
