"""The Prometheus test-deps warm-up before a run: skipped when ready, timed and logged, never stops the run."""

import os
import re
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import prometheus_warmup  # noqa: E402

CHECKOUT = Path("ws/issue-7/prometheus")


class WarmTest(unittest.TestCase):
    def warm(self, check, prepare=None):
        lines = []
        prepare = prepare or mock.Mock(return_value=(True, ""))
        check = check if isinstance(check, mock.Mock) else mock.Mock(return_value=check)
        with mock.patch.object(prometheus_warmup, "check", check), \
                mock.patch.object(prometheus_warmup, "prepare", prepare):
            prometheus_warmup.warm(7, CHECKOUT, lines.append)
        check.assert_called_once_with(CHECKOUT)
        return lines, prepare

    def test_ready_checkout_is_not_prepared(self):
        lines, prepare = self.warm((0, "ready"))
        prepare.assert_not_called()
        self.assertEqual(lines, [])

    def test_cold_checkout_is_prepared_and_timed(self):
        lines, prepare = self.warm((3, "not ready"))
        prepare.assert_called_once_with(CHECKOUT)
        self.assertEqual(lines[0], "preparing Prometheus test deps for #7")
        self.assertRegex(lines[1], r"^#7 Prometheus test deps ready in \d+s$")

    def test_a_check_that_cannot_tell_is_logged_and_prepares_anyway(self):
        for code, out, logged in ((1, "docker is not running", "exit 1: docker is not running"),
                                  (None, "timed out after 60s", "timed out after 60s")):
            lines, prepare = self.warm((code, out))
            prepare.assert_called_once_with(CHECKOUT)
            self.assertEqual(lines[0], f"#7 Prometheus test deps check failed ({logged}): preparing anyway")
            self.assertEqual(lines[1], "preparing Prometheus test deps for #7")

    def test_an_old_runtime_copy_gets_the_update_hint(self):
        lines, _ = self.warm((2, "p4m: error: argument <suite>: invalid choice: 'prepare'"))
        self.assertIn("p4m runtime update", lines[0])

    def test_a_failed_prepare_is_logged_and_does_not_raise(self):
        lines, _ = self.warm((3, ""), mock.Mock(return_value=(False, "npm install failed")))
        self.assertRegex(lines[1], r"^#7 preparing Prometheus test deps failed after \d+s \(the run starts anyway\): "
                                   r"npm install failed$")

    def test_an_unexpected_error_is_logged_and_does_not_raise(self):
        lines, _ = self.warm(mock.Mock(side_effect=RuntimeError("docker hung")))
        self.assertEqual(len(lines), 1)
        self.assertRegex(lines[0], r"^#7 preparing Prometheus test deps failed after \d+s \(the run starts anyway\): "
                                   r"RuntimeError: docker hung$")


class P4MCallTest(unittest.TestCase):
    def call(self, fn, result):
        seen = {}

        def fake_run(cmd, **kw):
            seen.update(cmd=cmd, kw=kw)
            if isinstance(result, BaseException):
                raise result
            return subprocess.CompletedProcess(cmd, result[0], result[1], "")

        with mock.patch.object(prometheus_warmup, "_run", fake_run):
            return fn(CHECKOUT), seen

    def test_check_runs_p4m_test_prepare_check_with_a_short_timeout(self):
        got, seen = self.call(prometheus_warmup.check, (3, "  ! not ready\n"))
        self.assertEqual(got, (3, "! not ready"))
        self.assertEqual(seen["cmd"][0], sys.executable)
        self.assertEqual(Path(seen["cmd"][1]).name, "p4m.py")
        self.assertEqual(seen["cmd"][2:], ["test", "prepare", "prometheus", "--check", "--checkout", str(CHECKOUT)])
        self.assertEqual(seen["kw"]["timeout"], prometheus_warmup.CHECK_TIMEOUT)

    def test_prepare_runs_p4m_test_prepare_for_the_checkout(self):
        got, seen = self.call(prometheus_warmup.prepare, (0, "  ✓ prometheus test deps ready\n"))
        self.assertEqual(got, (True, ""))
        self.assertEqual(seen["cmd"][2:], ["test", "prepare", "prometheus", "--checkout", str(CHECKOUT)])
        self.assertEqual(seen["kw"]["timeout"], prometheus_warmup.PREPARE_TIMEOUT)

    def test_prepare_failure_returns_the_tail_of_the_output(self):
        (ok, detail), _ = self.call(prometheus_warmup.prepare, (1, "a\nb\n  ✗ npm failed\n"))
        self.assertFalse(ok)
        self.assertIn("exit 1", detail)
        self.assertIn("npm failed", detail)
        self.assertNotIn("runtime update", detail)

    def test_usage_error_gets_the_update_hint(self):
        (ok, detail), _ = self.call(prometheus_warmup.prepare, (2, "p4m: error: unrecognized arguments"))
        self.assertFalse(ok)
        self.assertIn("p4m runtime update", detail)

    def test_timeout_says_the_child_was_killed(self):
        (ok, detail), _ = self.call(prometheus_warmup.prepare, subprocess.TimeoutExpired("p4m", 5))
        self.assertFalse(ok)
        self.assertIn("timed out", detail)
        self.assertIn("killed", detail)
        self.assertEqual(self.call(prometheus_warmup.check, subprocess.TimeoutExpired("p4m", 5))[0][0], None)

    def test_prepare_timeout_outlasts_two_lock_waits_and_a_build(self):
        text = (prometheus_warmup.DEV_TOOLS / "installer" / "testenv.py").read_text(encoding="utf-8")
        lock_wait = int(re.search(r"^LOCK_WAIT = (\d+)", text, re.M).group(1))
        self.assertEqual(prometheus_warmup.PREPARE_TIMEOUT, 2 * lock_wait + 900)

    def test_not_ready_matches_p4m(self):
        text = (prometheus_warmup.DEV_TOOLS / "installer" / "p4m.py").read_text(encoding="utf-8")
        self.assertEqual(prometheus_warmup.NOT_READY,
                         int(re.search(r"^PREPARE_NOT_READY = (\d+)", text, re.M).group(1)))


class RunTimeoutTest(unittest.TestCase):
    def test_a_child_past_its_timeout_is_killed(self):
        started = []
        real_popen = subprocess.Popen

        def popen(*a, **kw):
            started.append((real_popen(*a, **kw), kw))
            return started[-1][0]

        with mock.patch.object(prometheus_warmup.subprocess, "Popen", popen):
            with self.assertRaises(subprocess.TimeoutExpired):
                prometheus_warmup._run([sys.executable, "-c", "import time; time.sleep(30)"], timeout=1)
        proc, kw = started[0]
        self.assertIsNotNone(proc.poll())           # dead (and reaped) when _run returns
        if os.name != "nt":
            self.assertTrue(kw["start_new_session"])    # its own group, so killpg stops the whole tree


if __name__ == "__main__":
    unittest.main()
