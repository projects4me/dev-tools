"""The machine health report. Run: python -m unittest discover -s tests"""

import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import health_report as hr  # noqa: E402

UP = {"cli": True, "daemon": True}


class BuildTest(unittest.TestCase):
    def test_linux_report(self):
        r = hr.build(docker=UP, load=(1.234, 8), mem=42.5, suites=["gaia"])
        self.assertEqual(r, {"dockerHealthy": True, "load1": 1.23, "cpuCount": 8, "memAvailablePercent": 42.5,
                             "runningSuites": ["gaia"], "gaiaReachable": True})

    def test_windows_has_no_load_average(self):
        with mock.patch.object(hr.os, "getloadavg", side_effect=AttributeError, create=True), \
                mock.patch.object(hr.os, "cpu_count", return_value=4):
            r = hr.build(docker={"cli": True, "daemon": False}, mem=10.0)
        self.assertIsNone(r["load1"])
        self.assertEqual(r["cpuCount"], 4)
        self.assertFalse(r["dockerHealthy"])

    def test_memory_by_platform(self):
        with mock.patch.object(hr, "_meminfo_percent", return_value=33.33):
            self.assertEqual(hr.read_mem_available_percent("linux"), 33.3)
        with mock.patch.object(hr, "_windows_percent", return_value=50.0):
            self.assertEqual(hr.read_mem_available_percent("win32"), 50.0)
        with mock.patch.object(hr, "_meminfo_percent", side_effect=OSError):
            self.assertIsNone(hr.read_mem_available_percent("linux"))

    def test_running_suites_are_the_repos_holding_a_slot(self):
        leases = [NS(repo="gaia", slot=1), NS(repo="gaia", slot=2), NS(repo="prometheus", slot=0), NS(repo="", slot=3)]
        self.assertEqual(hr.running_suites(leases), ["gaia"])


class PostTest(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(hr, "build", return_value={"cpuCount": 2})
        p.start()
        self.addCleanup(p.stop)

    def test_posts_the_report(self):
        gaia = mock.Mock()
        self.assertTrue(hr.report_once(lambda: gaia))
        method, path = gaia.request.call_args[0]
        self.assertEqual((method, path), ("POST", "runtimehealth"))
        self.assertEqual(gaia.request.call_args[1]["body"]["data"]["attributes"], {"cpuCount": 2})

    def test_failed_post_is_logged_and_tried_again(self):
        gaia = mock.Mock()
        gaia.request.side_effect = [RuntimeError("down"), {}]
        with mock.patch.object(hr, "log") as log:
            self.assertFalse(hr.report_once(lambda: gaia))
            self.assertTrue(hr.report_once(lambda: gaia))
        self.assertIn("down", log.call_args[0][0])
        self.assertEqual(gaia.request.call_count, 2)


class SurvivalTest(unittest.TestCase):
    def test_an_error_while_building_is_logged_and_does_not_raise(self):
        def broken():
            raise RuntimeError("lease list changed")
        with mock.patch.object(hr, "log") as log:
            self.assertFalse(hr.report_once(lambda: NS(request=mock.Mock()), broken))
        self.assertIn("lease list changed", log.call_args[0][0])

    def test_loop_keeps_reporting_after_a_failure(self):
        calls = []
        def gaia():
            calls.append(1)
            raise RuntimeError("down")
        with mock.patch.object(hr, "log"):
            stop = hr.start(gaia, interval=0.01)
            deadline = time.time() + 2
            while len(calls) < 3 and time.time() < deadline:
                time.sleep(0.01)
            stop.set()
        self.assertGreaterEqual(len(calls), 3)


if __name__ == "__main__":
    unittest.main()
