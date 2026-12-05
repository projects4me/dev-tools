"""mcp_register: registering the gaia and mnemosyne MCP servers. Run: python -m unittest discover -s tests"""

import sys
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import mcp_register  # noqa: E402


class FakeClaude:
    """Stands in for the claude CLI: `registered` maps a server name to the command line it was added with."""

    def __init__(self, registered=None):
        self.registered = dict(registered or {})
        self.calls = []

    def run(self, argv, **kwargs):
        args = argv[1:]
        self.calls.append(args)
        if args[:2] == ["mcp", "get"]:
            name = args[2]
            if name in self.registered:
                return CompletedProcess(argv, 0, stdout=f"{name}:\n  Command: {self.registered[name]}\n", stderr="")
            return CompletedProcess(argv, 1, stdout="", stderr="not found")
        if args[:2] == ["mcp", "remove"]:
            self.registered.pop(args[2], None)
        if args[:2] == ["mcp", "add"]:
            self.registered[args[4]] = " ".join(args[6:])
        return CompletedProcess(argv, 0, stdout="", stderr="")

    def added(self):
        return [c[4] for c in self.calls if c[:2] == ["mcp", "add"]]

    def removed(self):
        return [c[2] for c in self.calls if c[:2] == ["mcp", "remove"]]


class RegisterMcpTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.tools = Path(self.dir.name) / "dev-tools"
        self.env = self.tools / "gaia-mcp" / "gaia-mcp.env"
        self.env.parent.mkdir(parents=True)
        self.launcher = str(mcp_register.mnemosyne_launcher(self.tools))
        self.gaia = f"{sys.executable} {self.tools / 'gaia-mcp' / 'server.py'}"

    def set_env(self, text):
        self.env.write_text(text, encoding="utf-8")

    def run_register(self, claude, found="claude"):
        with mock.patch.object(mcp_register, "find_claude", return_value=found), \
                mock.patch.object(mcp_register.subprocess, "run", side_effect=claude.run):
            return mcp_register.register_mcp(self.tools, self.env)

    def test_registers_both_when_url_is_set(self):
        self.set_env("GAIA_URL=x\nMNEMOSYNE_URL=https://m.local\n")
        claude = FakeClaude()
        self.run_register(claude)
        self.assertEqual(["gaia", "mnemosyne"], claude.added())
        self.assertEqual(self.launcher, claude.registered["mnemosyne"])

    def test_removes_mnemosyne_when_url_is_unset(self):
        self.set_env("GAIA_URL=x\n")
        claude = FakeClaude({"gaia": self.gaia, "mnemosyne": self.launcher})
        self.run_register(claude)
        self.assertEqual(["mnemosyne"], claude.removed())
        self.assertEqual([], claude.added())
        self.assertNotIn("mnemosyne", claude.registered)

    def test_unset_and_not_registered_changes_nothing(self):
        claude = FakeClaude({"gaia": self.gaia})
        self.run_register(claude)
        self.assertEqual([], claude.added() + claude.removed())

    def test_repoints_a_registration_from_another_folder(self):
        self.set_env("MNEMOSYNE_URL=https://m.local\n")
        claude = FakeClaude({"gaia": self.gaia, "mnemosyne": "/elsewhere/dev-tools/mnemosyne-mcp/mnemosyne-mcp"})
        self.run_register(claude)
        self.assertEqual(["mnemosyne"], claude.removed())
        self.assertEqual(["mnemosyne"], claude.added())
        self.assertEqual(self.launcher, claude.registered["mnemosyne"])

    def test_idempotent(self):
        self.set_env("MNEMOSYNE_URL=https://m.local\n")
        claude = FakeClaude()
        self.run_register(claude)
        claude.calls.clear()
        self.run_register(claude)
        self.assertEqual([], claude.added() + claude.removed())

    def test_no_cli_warns_and_runs_nothing(self):
        self.set_env("MNEMOSYNE_URL=https://m.local\n")
        claude = FakeClaude()
        with mock.patch("builtins.print") as out:
            self.run_register(claude, found=None)
        self.assertEqual([], claude.calls)
        self.assertIn("Claude Code CLI not found", out.call_args[0][0])

    def test_returns_status(self):
        self.assertTrue(self.run_register(FakeClaude()))
        self.assertFalse(self.run_register(FakeClaude(), found=None))
        failing = FakeClaude()
        real = failing.run
        failing.run = lambda argv, **kw: (CompletedProcess(argv, 1, stdout="", stderr="boom")
                                          if argv[1:3] == ["mcp", "add"] else real(argv, **kw))
        self.assertFalse(self.run_register(failing))

    def test_changed_interpreter_is_repointed(self):
        claude = FakeClaude({"gaia": f"/old/python {self.tools / 'gaia-mcp' / 'server.py'}"})
        self.run_register(claude)
        self.assertEqual(["gaia"], claude.removed())
        self.assertEqual(["gaia"], claude.added())

    def test_foreign_mnemosyne_registration_is_kept_when_unset(self):
        claude = FakeClaude({"gaia": self.gaia, "mnemosyne": "https://other.example/mcp"})
        self.run_register(claude)
        self.assertEqual([], claude.removed())

    def test_process_env_counts_as_set(self):
        with mock.patch.dict(mcp_register.os.environ, {"MNEMOSYNE_URL": "https://m.local"}):
            self.assertEqual("https://m.local", mcp_register.mnemosyne_url(self.env))

    def test_reads_only_the_url_key(self):
        self.set_env("GAIA_PASSWORD=secret\nMNEMOSYNE_URL = \"https://m.local\"\n")
        self.assertEqual("https://m.local", mcp_register.mnemosyne_url(self.env))
        self.assertEqual("", mcp_register.mnemosyne_url(self.env.with_name("missing.env")))


if __name__ == "__main__":
    unittest.main()
