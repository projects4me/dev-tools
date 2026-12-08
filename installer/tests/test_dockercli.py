"""Unit tests for dockercli: the docker command runner."""

import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import dockercli  # noqa: E402


class DockerTimeoutTest(unittest.TestCase):
    def test_timeout_names_the_command(self):
        expired = subprocess.TimeoutExpired(["docker", "wait", "box"], 5)
        with mock.patch.object(dockercli.subprocess, "run", side_effect=expired), \
                self.assertRaisesRegex(dockercli.DockerTimeout, r"`docker wait box` still running after 5 s") as e:
            dockercli.run("wait", "box", timeout=5)
        self.assertTrue(e.exception.__suppress_context__)


if __name__ == "__main__":
    unittest.main()
