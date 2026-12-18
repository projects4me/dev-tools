"""ClaudeCli: the claude binary found at startup, found again once it is gone (adt-5486)."""

import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import claude_cli, container, registry, runner  # noqa: E402
from lib.agamemnon import triage  # noqa: E402
from lib.claude_cli import ClaudeCli  # noqa: E402
from lib.config import TalosError  # noqa: E402
from lib.ideas import stream  # noqa: E402


class Finder:
    """claude_bin stand-in: the configured path, else the next of `found` (a TalosError when there is none)."""

    def __init__(self, *found):
        self.found, self.calls = list(found), []

    def __call__(self, configured=None):
        self.calls.append(configured)
        if configured:
            return configured
        if not self.found:
            raise TalosError("Claude Code CLI not found")
        return self.found.pop(0)


class ClaudeCliTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.logged = []
        patcher = mock.patch.object(claude_cli, "log", lambda msg, agent=None: self.logged.append(msg))
        patcher.start()
        self.addCleanup(patcher.stop)

    def _binary(self, version, create=True):
        path = self.dir / f"anthropic.claude-code-{version}-linux-x64" / "resources" / "native-binary" / "claude"
        if create:
            path.parent.mkdir(parents=True)
            path.write_text("", encoding="utf-8")
        return str(path)

    def test_existing_binary_is_kept(self):
        current = self._binary("2.1.337")
        find = Finder(current)
        cli = ClaudeCli(find=find)
        self.assertEqual(os.fspath(cli), current)
        self.assertEqual(find.calls, [None])
        self.assertEqual(self.logged, [])

    def test_removed_binary_is_found_again_once_and_remembered(self):
        # A VS Code extension update removed the folder of the binary Talos found at startup.
        gone, newer = self._binary("2.1.337", create=False), self._binary("2.1.400")
        find = Finder(gone, newer)
        cli = ClaudeCli(find=find)
        self.assertEqual(os.fspath(cli), newer)
        self.assertEqual(os.fspath(cli), newer)
        self.assertEqual(find.calls, [None, None])
        self.assertEqual(len(self.logged), 1)
        self.assertIn(newer, self.logged[0])

    def test_remembered_binary_gone_too_is_found_again(self):
        gone, newer, newest = (self._binary("2.1.337", create=False), self._binary("2.1.400"),
                               self._binary("2.1.500"))
        cli = ClaudeCli(find=Finder(gone, newer, newest))
        os.fspath(cli)
        Path(newer).unlink()
        self.assertEqual(os.fspath(cli), newest)

    def test_configured_claude_bin_is_never_replaced(self):
        pinned = self._binary("2.1.337")
        find = Finder(self._binary("2.1.400"))
        cli = ClaudeCli(pinned, find=find)
        Path(pinned).unlink()
        self.assertEqual(os.fspath(cli), pinned)
        self.assertEqual(find.calls, [pinned])

    def test_nothing_found_keeps_the_gone_path(self):
        # The launch then fails inside the run, which closes it and hands the issue off.
        gone = self._binary("2.1.337", create=False)
        cli = ClaudeCli(find=Finder(gone))
        self.assertEqual(os.fspath(cli), gone)
        self.assertEqual(self.logged, [])


class LaunchSitesTest(unittest.TestCase):
    """Each launch names the binary as it is now, whether given a ClaudeCli or a plain path."""

    def test_local_runner(self):
        self.assertEqual(runner.Runner().claude_bin(Path("/new/claude")), os.fspath(Path("/new/claude")))
        self.assertEqual(runner.Runner().claude_bin("/old/claude"), "/old/claude")

    def test_container_runner_names_the_in_container_claude(self):
        r = container.ContainerRunner.__new__(container.ContainerRunner)
        self.assertEqual(r.claude_bin(Path("/gone/claude")), "claude")

    def test_ideas_launcher(self):
        agent = types.SimpleNamespace(permission_mode="dontAsk", builtin_tools="", allowed_tools=[], denied_tools=[],
                                      max_turns=0)
        with mock.patch.object(stream, "Run", lambda cmd, *a, **k: cmd):
            cmd = stream.Launcher(Path("/new/claude"), agent, {}).start("hi", "opus", "system")
        self.assertEqual(cmd[0], os.fspath(Path("/new/claude")))

    def test_agamemnon_triage(self):
        agent = types.SimpleNamespace(name="agamemnon",
                                      orchestration=types.SimpleNamespace(aga_max_turns=5, aga_max_cost_usd=1.0))
        runs = []
        choice = registry.EngineChoice("claude", "", {})
        launch = triage.launcher(agent, lambda: choice, lambda engine: Path("/new/claude"), Path("."),
                                 lambda cmd, *a, **kw: (runs.append(cmd), (None, None))[1])
        launch("text", "opus", 1, 5486)
        self.assertEqual(runs[0][0], os.fspath(Path("/new/claude")))


if __name__ == "__main__":
    unittest.main()
