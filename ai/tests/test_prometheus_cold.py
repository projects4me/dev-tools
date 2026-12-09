"""`ai test prometheus` says, before a cold build or install, that it needs a long Bash timeout."""

import json
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import tests  # noqa: E402
from lib.common import DEV_TOOLS, P4M  # noqa: E402

sys.path.insert(0, str(P4M.parent))
import testenv  # noqa: E402


class ColdNoticeTest(unittest.TestCase):
    def run_suite(self, suite, check_exit):
        said = []
        with mock.patch.object(tests, "_exit_code", mock.Mock(return_value=check_exit)) as check, \
                mock.patch.object(tests, "say", said.append), \
                mock.patch.object(tests, suite, mock.Mock(return_value="result")):
            self.assertEqual(tests.run_suite("prometheus", suite, "/ws/prometheus"), "result")
        cmd = check.call_args.args[0]
        self.assertEqual(cmd[2:], ["test", "prepare", "prometheus", "--check", "--checkout", "/ws/prometheus"])
        self.assertEqual(check.call_args.kwargs["timeout"], tests.COLD_CHECK_TIMEOUT)
        return said

    def test_cold_checkout_prints_the_timeout_notice(self):
        for suite in ("lint", "ember"):
            self.assertEqual(self.run_suite(suite, check_exit=3), [tests.COLD_NOTICE], suite)

    def test_warm_checkout_prints_nothing(self):
        self.assertEqual(self.run_suite("ember", check_exit=0), [])

    def test_only_not_ready_warns(self):
        for code in (1, 2, None):           # an error, an old p4m without --check, a timeout
            self.assertEqual(self.run_suite("lint", check_exit=code), [], code)

    def test_notice_minutes_and_ms_come_from_one_constant(self):
        self.assertEqual(tests.BASH_TIMEOUT_MS, 3600000)
        self.assertIn("at least 60 minutes (3600000 ms)", tests.COLD_NOTICE)

    def test_talos_bash_cap_matches_and_outlasts_the_test_backstop(self):
        # Talos' Bash cap for Prometheus runs is the timeout the notice asks for, and above p4m's own backstop plus
        # lint and the build, so the agent sees p4m's stop message rather than a killed command.
        config = json.loads((DEV_TOOLS / "talos" / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(int(config["repoSettings"]["prometheus"]["env"]["BASH_MAX_TIMEOUT_MS"]), tests.BASH_TIMEOUT_MS)
        self.assertLessEqual(testenv.TEST_TIMEOUT * 1000 + tests.LINT_AND_BUILD_MS, tests.BASH_TIMEOUT_MS)

    def test_not_ready_matches_p4m(self):
        text = P4M.read_text(encoding="utf-8")
        self.assertEqual(tests.PREPARE_NOT_READY, int(re.search(r"^PREPARE_NOT_READY = (\d+)", text, re.M).group(1)))

    def test_other_suites_do_not_check(self):
        with mock.patch.object(tests, "_exit_code") as check, \
                mock.patch.object(tests, "hermes", mock.Mock(return_value="result")):
            tests.run_suite("hermes", "hermes", "/ws/hermes")
        check.assert_not_called()


class ExitCodeTest(unittest.TestCase):
    def test_exit_code_of_a_child(self):
        self.assertEqual(tests._exit_code([sys.executable, "-c", "import sys; sys.exit(3)"], timeout=30), 3)

    def test_a_child_past_its_timeout_is_none(self):
        self.assertIsNone(tests._exit_code([sys.executable, "-c", "import time; time.sleep(30)"], timeout=1))


if __name__ == "__main__":
    unittest.main()
