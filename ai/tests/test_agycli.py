"""The agy CLI as a one-shot process: binary, run, stop and result (adt-5850). Run: python -m unittest discover -s
tests"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import agycli  # noqa: E402
from lib.common import AiError  # noqa: E402


def result_line(**result):
    return json.dumps({"event": "result", "result": {"conversation_id": "c1", **result}})


class ResultTest(unittest.TestCase):
    def test_the_result_of_a_successful_run(self):
        out = '{"event":"init"}\n' + result_line(status="SUCCESS", response="No findings")
        self.assertEqual(agycli.result(out, "", 0)["response"], "No findings")

    def test_a_stream_cut_off_mid_json_has_no_result(self):
        out = '{"event":"init"}\n' + result_line(status="SUCCESS", response="No findings")[:40]
        with self.assertRaisesRegex(AiError, "no result"):
            agycli.result(out, "", 0)

    def test_a_failed_run_or_no_result_is_an_error(self):
        with self.assertRaisesRegex(AiError, "print_timeout"):
            agycli.result(result_line(status="ERROR", finished_reason="print_timeout"), "", 0)
        with self.assertRaisesRegex(AiError, "not signed in"):
            agycli.result("", "not signed in", 1)


class RunTest(unittest.TestCase):
    def run_agy(self, side_effect):
        proc = mock.MagicMock(returncode=0, pid=7)
        proc.__enter__.return_value = proc
        proc.communicate.side_effect = side_effect
        with mock.patch.object(agycli, "agy_bin", return_value="agy"), \
                mock.patch.object(agycli.subprocess, "Popen", return_value=proc) as popen, \
                mock.patch.object(agycli, "stop") as stop:
            try:
                return agycli.run(["-p="], "/scratch", "the diff", 600), popen, proc, stop
            except subprocess.TimeoutExpired:
                return None, popen, proc, stop

    def test_the_prompt_goes_on_stdin_as_one_stream_json_message(self):
        with mock.patch.dict(agycli.os.environ, {"SSH_CONNECTION": ""}):
            got, popen, proc, _ = self.run_agy([("out", "err")])
        self.assertEqual(got, ("out", "err", 0))
        self.assertEqual(popen.call_args[0][0], ["agy", "-p="])
        kwargs = popen.call_args[1]
        self.assertEqual((kwargs["cwd"], kwargs["stdin"]), ("/scratch", subprocess.PIPE))
        self.assertEqual(kwargs["env"]["SSH_CONNECTION"], agycli.SSH_CONNECTION)
        sent, timeout = proc.communicate.call_args[0][0], proc.communicate.call_args[1]["timeout"]
        self.assertEqual(json.loads(sent), {"event": "user", "message": {"content": "the diff"}})
        self.assertEqual(timeout, 600 + agycli.GRACE_SECONDS)

    def test_a_signed_in_ssh_session_keeps_its_own(self):
        with mock.patch.dict(agycli.os.environ, {"SSH_CONNECTION": "1.2.3.4 5 6.7.8.9 22"}):
            _, popen, _, _ = self.run_agy([("", "")])
        self.assertEqual(popen.call_args[1]["env"]["SSH_CONNECTION"], "1.2.3.4 5 6.7.8.9 22")

    def test_a_timeout_stops_the_tree_and_raises(self):
        got, _, proc, stop = self.run_agy([subprocess.TimeoutExpired("agy", 1)])
        self.assertIsNone(got)
        stop.assert_called_once_with(proc)


class StopTest(unittest.TestCase):
    def test_a_child_ignoring_sigterm_is_still_killed(self):
        child = ("import signal, sys, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                 "print('ready', flush=True)\ntime.sleep(60)\n")
        proc = subprocess.Popen([sys.executable, "-c", child], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, start_new_session=(os.name != "nt"))
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        self.assertEqual(proc.stdout.readline().strip(), "ready")
        with mock.patch.object(agycli, "KILL_WAIT_SECONDS", 1):
            agycli.stop(proc)
        self.assertIsNotNone(proc.poll())

    def test_the_group_is_killed_when_the_leader_outlives_sigterm(self):
        proc = mock.Mock(pid=7)
        proc.wait.side_effect = subprocess.TimeoutExpired("agy", 1)
        proc.communicate.side_effect = subprocess.TimeoutExpired("agy", 1)    # never hangs on a stuck pipe
        with mock.patch.object(agycli, "kill_tree") as term, mock.patch.object(agycli.os, "killpg",
                                                                                  create=True) as killpg:
            agycli.stop(proc)
        term.assert_called_with(7)
        if os.name != "nt":
            killpg.assert_called_once_with(7, agycli.signal.SIGKILL)
        else:
            self.assertEqual(term.call_count, 2)


class AgyBinTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.binary = Path(self.dir.name) / "agy-here"
        self.binary.write_text("", encoding="utf-8")
        self.config = Path(self.dir.name) / "config.local.json"
        patch = mock.patch.object(agycli, "TALOS_CONFIG", self.config)
        patch.start()
        self.addCleanup(patch.stop)

    def find(self, env=None, path=None):
        with mock.patch.dict(agycli.os.environ, env or {}), \
                mock.patch.object(agycli.shutil, "which", return_value=path):
            if not env:
                agycli.os.environ.pop("AGY_BIN", None)
            return agycli.agy_bin()

    def test_agy_bin_then_talos_agybin_then_path(self):
        self.config.write_text(json.dumps({"agyBin": str(self.binary), "claudeBin": "x"}), encoding="utf-8")
        self.assertEqual(self.find({"AGY_BIN": str(self.binary)}, "/usr/bin/agy"), str(self.binary))
        self.assertEqual(self.find(path="/usr/bin/agy"), str(self.binary))
        self.config.write_text(json.dumps({"agyBin": ""}), encoding="utf-8")
        self.assertEqual(self.find(path="/usr/bin/agy"), "/usr/bin/agy")

    def test_an_unreadable_talos_config_falls_back_to_path(self):
        self.config.write_text("{not json", encoding="utf-8")
        self.assertEqual(self.find(path="/usr/bin/agy"), "/usr/bin/agy")

    def test_none_found_names_all_three(self):
        with self.assertRaisesRegex(AiError, "AGY_BIN, agyBin in .*config.local.json, or put agy on PATH"):
            self.find()

    def test_a_configured_binary_that_is_missing_is_an_error(self):
        self.config.write_text(json.dumps({"agyBin": str(self.binary) + "-gone"}), encoding="utf-8")
        with self.assertRaisesRegex(AiError, "does not exist"):
            self.find()


if __name__ == "__main__":
    unittest.main()
