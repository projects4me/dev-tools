"""The Docs collab server and Ares' Clio settings in the local stack. Run: python -m unittest discover -s tests"""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import p4m  # noqa: E402

# The tests never read the developer's own p4m.env.
_settings = mock.patch.object(p4m, "settings", return_value={"P4M_DOMAIN": "example.test"})


def setUpModule():
    _settings.start()


def tearDownModule():
    _settings.stop()


def overrides(poll: bool = False) -> dict[str, str]:
    with tempfile.TemporaryDirectory() as d, mock.patch.object(p4m, "STATE_DIR", Path(d)), \
            mock.patch.object(p4m, "CERT_DIR", Path(d) / "certs"), \
            mock.patch.object(p4m, "polling_enabled", return_value=poll):
        return {repo: path.read_text(encoding="utf-8") for repo, path in p4m.write_overrides().items()}


def service_block(text: str, name: str) -> str:
    """The lines of one service in a generated override, up to the next service or top-level key."""
    lines = text.splitlines()
    start = lines.index(f"  {name}:")
    end = next((i for i in range(start + 1, len(lines))
                if lines[i] and not lines[i].startswith("    ")), len(lines))
    return "\n".join(lines[start:end])


class ServiceTableTest(unittest.TestCase):
    def test_collab_is_a_hermes_service_routed_behind_the_proxy(self):
        s = p4m.SVC["collab"]
        self.assertEqual((s.repo, s.compose, s.container, s.group, s.host, s.upstream),
                         ("hermes", "collab", "collab", "core", "collab", "collab:1234"))
        self.assertIn("collab.example.test", p4m.all_hostnames())

    def test_core_starts_collab_and_hermes_names_only_the_relay(self):
        self.assertIn("collab", [s.name for s in p4m.resolve_services(["core"])])
        self.assertEqual([s.name for s in p4m.resolve_services(["hermes"])], ["hermes"])

    def test_proxy_routes_the_collab_host(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(p4m, "PROXY_DIR", Path(d)):
            p4m.write_proxy()
            caddyfile = (Path(d) / "Caddyfile").read_text(encoding="utf-8")
        self.assertIn("collab.example.test {\n\treverse_proxy collab:1234\n}", caddyfile)


class UrlEnvTest(unittest.TestCase):
    def setUp(self):
        self.env = p4m.url_env()

    def test_browser_reaches_collab_through_the_proxy(self):
        self.assertEqual(self.env["prometheus"]["COLLAB_URL_DEV"], "wss://collab.example.test")
        self.assertEqual(self.env["collab"]["COLLAB_ALLOWED_ORIGINS"], "https://app.example.test")

    def test_services_reach_each_other_on_the_docker_network(self):
        self.assertEqual(self.env["collab"]["GAIA_URL"], "http://gaia-dev:80")
        self.assertEqual(self.env["gaia"]["COLLAB_URL"], "http://collab:1234")
        self.assertEqual(self.env["ares"], {"GAIA_URL": "http://gaia-dev:80", "HERMES_URL": "http://hermes:9000",
                                            "COLLAB_URL": "ws://collab:1234",
                                            "MNEMOSYNE_URL": "http://mnemosyne-dev:8000"})

    def test_test_gaias_do_not_notify_the_dev_collab(self):
        for name in ("gaia-test", "gaia-test-hermes-down", "gaia-test-ares"):
            self.assertNotIn("COLLAB_URL", self.env[name], name)


class OverrideTest(unittest.TestCase):
    def setUp(self):
        self.files = overrides()

    def test_collab_joins_the_network_without_host_ports(self):
        block = service_block(self.files["hermes"], "collab")
        self.assertIn(f"networks: [{p4m.NETWORK}]", block)
        self.assertIn("ports: !reset []", block)
        self.assertIn('GAIA_URL: "http://gaia-dev:80"', block)

    def test_the_secret_stays_out_of_the_overrides(self):
        # gaia's and hermes' own compose files read COLLAB_SECRET from p4m.env
        for text in self.files.values():
            self.assertNotIn("COLLAB_SECRET", text)

    def test_ares_gets_the_clio_urls(self):
        block = service_block(self.files["ares"], "ares")
        for line in ('COLLAB_URL: "ws://collab:1234"', 'MNEMOSYNE_URL: "http://mnemosyne-dev:8000"',
                     'GAIA_URL: "http://gaia-dev:80"', 'WATCHFILES_FORCE_POLLING: "false"'):
            self.assertIn(line, block)
        self.assertNotIn("GAIA_CLIENT_SECRET", block)   # comes from p4m.env through the repo compose file

    def test_ares_keeps_polling_when_enabled(self):
        self.assertIn('WATCHFILES_FORCE_POLLING: "true"', service_block(overrides(poll=True)["ares"], "ares"))


class AresClientWarningTest(unittest.TestCase):
    def test_reports_each_missing_setting(self):
        self.assertEqual(p4m.missing_ares_client({}), ["GAIA_CLIENT_ID", "GAIA_CLIENT_SECRET"])
        self.assertEqual(p4m.missing_ares_client({"GAIA_CLIENT_ID": "x", "GAIA_CLIENT_SECRET": ""}),
                         ["GAIA_CLIENT_SECRET"])
        self.assertEqual(p4m.missing_ares_client({"GAIA_CLIENT_ID": "x", "GAIA_CLIENT_SECRET": "y"}), [])

    def test_warning_names_the_settings_and_the_fix(self):
        msg = p4m.ares_client_warning(["GAIA_CLIENT_ID", "GAIA_CLIENT_SECRET"])
        self.assertIn("GAIA_CLIENT_ID and GAIA_CLIENT_SECRET", msg)
        self.assertIn("Clio", msg)
        self.assertIn("Serviceclient of kind 'ares'", msg)

    def test_one_warning_per_missing_ares_setting(self):
        warnings = p4m.ares_setting_warnings({})
        self.assertEqual(len(warnings), 2)
        self.assertIn("ANTHROPIC_API_KEY", warnings[0])
        self.assertIn("GAIA_CLIENT_ID and GAIA_CLIENT_SECRET", warnings[1])

    def test_no_warning_when_ares_is_configured(self):
        cfg = {"ANTHROPIC_API_KEY": "k", "GAIA_CLIENT_ID": "x", "GAIA_CLIENT_SECRET": "y"}
        self.assertEqual(p4m.ares_setting_warnings(cfg), [])

    def test_default_env_lists_the_client_settings_empty(self):
        values = dict(line.split("=", 1) for line in p4m.DEFAULT_ENV.splitlines()
                      if line and not line.startswith("#") and "=" in line)
        self.assertEqual((values["GAIA_CLIENT_ID"], values["GAIA_CLIENT_SECRET"]), ("", ""))


class CollabSecretTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.env_file = Path(tmp.name) / "p4m.env"

    def load(self, text=None):
        if text is not None:
            self.env_file.write_text(text, encoding="utf-8")
        with mock.patch.object(p4m, "ENV_FILE", self.env_file):
            return p4m.load_env()

    def test_new_file_gets_a_secret_that_stays(self):
        secret = self.load()["COLLAB_SECRET"]
        self.assertGreaterEqual(len(secret), 32)
        self.assertEqual(self.load()["COLLAB_SECRET"], secret)
        self.assertEqual(self.env_file.read_text(encoding="utf-8").count("COLLAB_SECRET="), 1)

    def test_existing_secret_is_kept(self):
        self.assertEqual(self.load("P4M_DOMAIN=example.test\nCOLLAB_SECRET=mine\n")["COLLAB_SECRET"], "mine")

    def test_empty_secret_is_replaced(self):
        env = self.load("COLLAB_SECRET=\nP4M_DOMAIN=example.test\n")
        self.assertTrue(env["COLLAB_SECRET"])
        self.assertEqual(env["P4M_DOMAIN"], "example.test")
        self.assertEqual(self.env_file.read_text(encoding="utf-8").count("COLLAB_SECRET="), 1)

    def test_secrets_differ_per_machine(self):
        self.assertNotEqual(p4m.collab_secret_entry(), p4m.collab_secret_entry())


if __name__ == "__main__":
    unittest.main()
