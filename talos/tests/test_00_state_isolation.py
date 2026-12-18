"""Keeps the whole test run off the live Talos state (talos.log, talos.db, ...).

Discovery imports test modules alphabetically, so this one runs before any other imports lib.config: it points
TALOS_STATE_DIR at a temporary directory for the run, and turns run metrics off (lib/run_telemetry.py). Run: python -m unittest discover -s tests"""

import atexit
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# One per-run folder holds every tempfile.mkdtemp()/mkstemp() of the run (tests rarely clean theirs up, and each
# leaves ~200 inodes), and is removed at exit.
RUN_TMP = tempfile.mkdtemp(prefix="talos-test-run-")
atexit.register(shutil.rmtree, RUN_TMP, True)
tempfile.tempdir = RUN_TMP
if "TALOS_STATE_DIR" not in os.environ:
    os.environ["TALOS_STATE_DIR"] = tempfile.mkdtemp(prefix="talos-test-state-")
os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = ""     # set but empty: run metrics off, even while `p4m obs up`

from lib import config  # noqa: E402


class StateIsolationTest(unittest.TestCase):
    def test_state_dir_is_not_the_live_one(self):
        self.assertNotEqual(config.STATE_DIR, config.LOCAL_DIR / "talos" / "state")

    def test_log_writes_to_the_temporary_state(self):
        config.log("isolation probe")
        self.assertIn("isolation probe", (config.STATE_DIR / "talos.log").read_text(encoding="utf-8"))

    def test_mkdtemp_lands_in_the_per_run_folder(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        self.assertEqual(Path(d).parent, Path(RUN_TMP))
