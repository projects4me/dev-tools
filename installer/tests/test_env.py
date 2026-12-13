"""p4m.env: the per-machine settings file. Run: python -m unittest discover -s tests"""

import base64
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import p4m  # noqa: E402


class PhpunitCommandTest(unittest.TestCase):
    def test_whole_suite_from_the_config_when_no_path(self):
        cmd = p4m.phpunit_command("box", "pr4m_test", None, None)
        self.assertEqual(cmd[-3:], ["-c", "tests/phpunit.xml", "--do-not-cache-result"])
        self.assertIn("DB_NAME=pr4m_test", cmd)

    def test_exclude_groups_are_passed_through_and_the_path_comes_last(self):
        cmd = p4m.phpunit_command("box", "db", "tests/models", ["quarantine", "slow"])
        self.assertEqual(cmd[-5:], ["--exclude-group", "quarantine", "--exclude-group", "slow", "tests/models"][-5:])
        self.assertLess(cmd.index("--do-not-cache-result"), cmd.index("--exclude-group"))


class MigrateRefusalTest(unittest.TestCase):
    """A Talos run (P4M_WORKSPACE set) never migrates pr4m, the engineer's dev database."""

    def test_refused_in_a_run_workspace(self):
        why = p4m.migrate_refusal({"P4M_WORKSPACE": "/ws/.runs/issue-42"})
        self.assertIn("refusing to migrate pr4m", why)
        self.assertIn("/ws/.runs/issue-42", why)
        self.assertIsNone(p4m.migrate_refusal({}))
        self.assertIsNone(p4m.migrate_refusal({"P4M_WORKSPACE": ""}))

    def test_migrate_stops_before_touching_docker(self):
        with mock.patch.dict(os.environ, {"P4M_WORKSPACE": "/ws/.runs/issue-42"}), \
                mock.patch.object(p4m, "run") as run, mock.patch.object(p4m, "compose") as compose:
            with self.assertRaises(p4m.P4MError):
                p4m.migrate()
        run.assert_not_called()
        compose.assert_not_called()


class OverrideServicesTest(unittest.TestCase):
    """A generated override names only services p4m knows. An override block for a service the repo's compose file
    no longer defines (no image, no build) makes docker reject the whole project."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        tmp = Path(self.tmp.name)
        patches = {"STATE_DIR": tmp / "state", "CERT_DIR": tmp / "state" / "certs", "ENV_FILE": tmp / "p4m.env"}
        for name, value in patches.items():
            patcher = mock.patch.object(p4m, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    @staticmethod
    def services_in(path: Path) -> list[str]:
        """The service names under the top-level `services:` key of a generated override."""
        names, inside = [], False
        for line in path.read_text(encoding="utf-8").splitlines():
            if line and not line.startswith((" ", "#")):
                inside = line == "services:"
            elif inside and line.startswith("  ") and not line.startswith("   ") and line.rstrip().endswith(":"):
                names.append(line.strip()[:-1])
        return names

    def test_override_services_belong_to_their_repo(self):
        for repo, path in p4m.write_overrides().items():
            for name in self.services_in(path):
                with self.subTest(repo=repo, service=name):
                    self.assertIn(name, p4m.SVC)
                    self.assertEqual(p4m.SVC[name].repo, repo)

    def test_xhgui_is_gone(self):
        """Gaia dropped its xhgui service (agaia-4756)."""
        self.assertNotIn("xhgui", p4m.SVC)
        self.assertNotIn("xhgui", self.services_in(p4m.write_overrides()["gaia"]))

    def test_gaia_test_ares_reaches_ares_while_gaia_test_does_not(self):
        """agaia meaning-search cases need an API on the test database that reaches ares-dev."""
        path = p4m.write_overrides()["gaia"]
        text = path.read_text(encoding="utf-8")
        self.assertIn("gaia-test-ares", self.services_in(path))
        block = text[text.index("  gaia-test-ares:"):]
        block = block.split("\n  gaia-", 1)[0]
        self.assertIn("extends:", block)
        self.assertIn("service: gaia-test\n", block)
        self.assertIn("container_name: gaia-test-ares", block)
        self.assertIn("http://ares-dev:8000", block)
        self.assertNotEqual(p4m.url_env()["gaia-test"]["LLM_SERVICE_URL"], "http://ares-dev:8000")
        self.assertIn(f"api-test-ares.{p4m.settings()['P4M_DOMAIN']}", p4m.all_hostnames())


class SettingsKeyTest(unittest.TestCase):
    """Gaia's settings encryption key is generated once per machine and never replaced."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = p4m.ENV_FILE
        p4m.ENV_FILE = Path(self.tmp.name) / "p4m.env"

    def tearDown(self):
        p4m.ENV_FILE = self.old
        self.tmp.cleanup()

    def test_new_file_gets_a_valid_key(self):
        key = p4m.load_env()["SETTINGS_ENCRYPTION_KEY"]
        self.assertEqual(len(base64.b64decode(key, validate=True)), 32)   # SettingsCipher's format
        self.assertEqual(p4m.load_env()["SETTINGS_ENCRYPTION_KEY"], key)  # stable across loads
        self.assertEqual(p4m.ENV_FILE.read_text(encoding="utf-8").count("SETTINGS_ENCRYPTION_KEY="), 1)

    def test_existing_file_gets_one_and_keeps_its_settings(self):
        p4m.ENV_FILE.write_text("P4M_DOMAIN=example.test\nANTHROPIC_API_KEY=abc", encoding="utf-8")
        env = p4m.load_env()
        self.assertEqual((env["P4M_DOMAIN"], env["ANTHROPIC_API_KEY"]), ("example.test", "abc"))
        self.assertEqual(len(base64.b64decode(env["SETTINGS_ENCRYPTION_KEY"])), 32)

    def test_existing_key_is_kept(self):
        p4m.ENV_FILE.write_text("P4M_DOMAIN=example.test\nSETTINGS_ENCRYPTION_KEY=mine\n", encoding="utf-8")
        self.assertEqual(p4m.load_env()["SETTINGS_ENCRYPTION_KEY"], "mine")

    def test_keys_differ_per_machine(self):
        self.assertNotEqual(p4m.settings_key_entry(), p4m.settings_key_entry())


class PrepareTestDbRetryTest(unittest.TestCase):
    def _run(self, codes):
        from unittest import mock
        results = [mock.Mock(returncode=c) for c in codes]
        with mock.patch.object(p4m, "is_running", return_value=True), \
                mock.patch.object(p4m, "fix_eol_in"), mock.patch.object(p4m, "find_bash", return_value="bash"), \
                mock.patch.object(p4m.time, "sleep"), mock.patch.object(p4m, "warn"), \
                mock.patch.object(p4m, "info"), \
                mock.patch.object(p4m, "run", side_effect=results) as run:
            p4m.prepare_test_db(Path("/tmp/gaia"))
        return run

    def test_retries_dll_init_failure(self):
        self.assertEqual(self._run([3221225794, -1073741502, 0]).call_count, 3)

    def test_gives_up_after_two_retries(self):
        with self.assertRaises(p4m.P4MError):
            self._run([3221225794, 3221225794, 3221225794])

    def test_other_failures_are_not_retried(self):
        with self.assertRaises(p4m.P4MError):
            self._run([1])



class PrepareCheckoutTestDbTest(unittest.TestCase):
    def _run(self, migrate_error=None):
        from unittest import mock
        pg = mock.Mock()
        order = mock.Mock()
        order.attach_mock(pg, "pg")
        with mock.patch.object(p4m, "is_running", return_value=True),                 mock.patch.object(p4m, "test_slots", return_value=mock.Mock(pg=pg)),                 mock.patch.object(p4m, "migrate_scratch", side_effect=migrate_error) as migrate,                 mock.patch.object(p4m, "prepare_test_db") as prepare:
            try:
                p4m.prepare_checkout_test_db(Path("/tmp/gaia"))
            finally:
                self.pg, self.migrate, self.prepare = pg, migrate, prepare

    def test_schema_comes_from_a_scratch_copy_migrated_with_the_checkout(self):
        self._run()
        scratch = f"{p4m.testslots.SCRATCH_PREFIX}_unslotted"
        self.pg.copy.assert_called_once_with("pr4m", scratch)
        self.migrate.assert_called_once_with(Path("/tmp/gaia"), scratch)
        self.prepare.assert_called_once_with(Path("/tmp/gaia"), source_db=scratch)
        self.pg.drop.assert_called_with(scratch)

    def test_scratch_is_dropped_when_the_migration_fails(self):
        with self.assertRaises(RuntimeError):
            self._run(RuntimeError("boom"))
        self.prepare.assert_not_called()
        self.pg.drop.assert_called_with(f"{p4m.testslots.SCRATCH_PREFIX}_unslotted")


class RunBashRetryTest(unittest.TestCase):
    def test_run_bash_retries_dll_init_failure_and_returns_the_result(self):
        from unittest import mock
        results = [mock.Mock(returncode=3221225794), mock.Mock(returncode=7)]
        with mock.patch.object(p4m, "find_bash", return_value="bash"), mock.patch.object(p4m.time, "sleep"), \
                mock.patch.object(p4m, "warn"), mock.patch.object(p4m, "run", side_effect=results) as run:
            self.assertEqual(p4m.run_bash(["x.sh"], cwd=Path("/tmp")).returncode, 7)
        self.assertEqual(run.call_args_list[0].args[0], ["bash", "x.sh"])
        self.assertEqual(run.call_count, 2)


class DiagnosticsCommandTest(unittest.TestCase):
    """`p4m test diagnostics` runs the gate on the synced tree; a prepared `p4m test api` empties its logs first."""

    def test_the_gate_runs_on_the_synced_tree_and_returns_its_exit_code(self):
        box = mock.Mock(name="box")
        box.diagnostics_command.return_value = ["docker", "exec", "gate"]
        with mock.patch.object(p4m, "_sync_gaia") as sync, \
                mock.patch.object(p4m, "run", return_value=mock.Mock(returncode=1)) as run:
            self.assertEqual(p4m._run_diagnostics(2, box), 1)
        sync.assert_called_once_with(box, locked=True)
        run.assert_called_once_with(["docker", "exec", "gate"], check=False)

    def _api(self, prepare, clear_error=None):
        from types import SimpleNamespace
        import testenv
        box = mock.Mock(name="box")
        box.name = "p4m-test-gaia-x"
        if clear_error:
            box.clear_diagnostics.side_effect = testenv.TestEnvError(clear_error)
        args = SimpleNamespace(prepare=prepare, regenerate_backend=False, mode="backend", filter=None)
        with mock.patch.object(p4m, "prepare_checkout_test_db"), mock.patch.object(p4m, "_sync_gaia"), \
                mock.patch.object(p4m, "run", return_value=mock.Mock(returncode=0)):
            rc = p4m._run_api(args, Path("/src"), None, box)
        return rc, box

    def test_a_prepared_api_run_empties_the_diagnostics_logs(self):
        self.assertEqual(self._api(True)[1].clear_diagnostics.call_count, 1)
        self.assertEqual(self._api(False)[1].clear_diagnostics.call_count, 0)     # `ai test --case`: keep them

    def test_logs_that_cannot_be_emptied_stop_the_run(self):
        with self.assertRaises(p4m.P4MError):
            self._api(True, clear_error="no such container")


if __name__ == "__main__":
    unittest.main()
