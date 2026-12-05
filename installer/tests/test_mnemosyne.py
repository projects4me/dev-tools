"""Mnemosyne in the local stack. Run: python -m unittest discover -s tests"""

import base64
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import p4m  # noqa: E402


class ServiceTableTest(unittest.TestCase):
    def test_mnemosyne_is_routed_behind_the_proxy_and_its_db_is_not(self):
        s = p4m.SVC["mnemosyne"]
        self.assertEqual((s.repo, s.container, s.host, s.upstream, s.health_path, s.group),
                         ("mnemosyne", "mnemosyne-dev", "mnemosyne", "mnemosyne-dev:8000", "/health", "core"))
        db = p4m.SVC["mnemosyne-db"]
        self.assertEqual((db.repo, db.group, db.host, db.upstream), ("mnemosyne", "core", None, None))

    def test_repo_and_start_order(self):
        self.assertEqual(p4m.REPOS["mnemosyne"], ("main", "docker-compose.yml"))
        order = p4m.STACK_ORDER
        self.assertEqual(order[order.index("gaia") + 1], "mnemosyne")

    def test_hostname_is_added_for_the_hosts_file(self):
        self.assertIn(p4m.fqdn("mnemosyne"), p4m.all_hostnames())
        self.assertNotIn("mnemosyne-db", " ".join(p4m.all_hostnames()))

    def test_resolves_by_repo_name(self):
        names = [s.name for s in p4m.resolve_services(["mnemosyne"])]
        self.assertEqual(names, ["mnemosyne-db", "mnemosyne"])   # its database comes up with it


class UrlEnvTest(unittest.TestCase):
    def test_gaia_url_is_the_docker_network_address(self):
        self.assertEqual(p4m.url_env()["mnemosyne"], {"MNEMOSYNE_GAIA_URL": "http://gaia-dev:80"})

    def test_override_carries_the_url_and_references_secrets_without_values(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(p4m, "STATE_DIR", Path(d)), \
                mock.patch.object(p4m, "CERT_DIR", Path(d) / "certs"):
            text = p4m.write_overrides()["mnemosyne"].read_text(encoding="utf-8")
        self.assertIn('MNEMOSYNE_GAIA_URL: "http://gaia-dev:80"', text)
        self.assertIn('MNEMOSYNE_CREDENTIAL_KEYS: "${MNEMOSYNE_CREDENTIAL_KEYS:-}"', text)


class CheckoutTest(unittest.TestCase):
    def test_absent_optional_repo_is_skipped_with_a_note(self):
        services = p4m.resolve_services(["gaia", "mnemosyne"])
        with mock.patch.object(p4m, "checked_out", side_effect=lambda r: r != "mnemosyne"), \
                mock.patch.object(p4m, "warn") as warn:
            groups = [r for r, _ in p4m.by_repo(services)]
        self.assertEqual(groups, ["gaia"])
        self.assertIn("mnemosyne is not checked out", warn.call_args[0][0])

    def test_present_repo_is_kept(self):
        services = p4m.resolve_services(["mnemosyne"])
        with mock.patch.object(p4m, "checked_out", return_value=True):
            self.assertEqual([r for r, _ in p4m.by_repo(services)], ["mnemosyne"])


RAW = bytes(range(200, 232))                              # encodes with + and / (- and _ when URL-safe)
URLSAFE = base64.urlsafe_b64encode(RAW).decode("ascii")
STANDARD = base64.b64encode(RAW).decode("ascii")


class KeyGenerationTest(unittest.TestCase):
    def _env(self, text):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        f = Path(d.name) / "p4m.env"
        if text is not None:
            f.write_text(text, encoding="utf-8")
        return f

    def _values(self, f):
        with mock.patch.object(p4m, "ENV_FILE", f):
            return p4m.load_env()

    def test_generates_a_key_when_missing(self):
        f = self._env(p4m.DEFAULT_ENV)
        with mock.patch.object(p4m, "ENV_FILE", f), mock.patch.dict("os.environ", clear=False):
            for k in ("MNEMOSYNE_CREDENTIAL_KEYS", "MNEMOSYNE_CREDENTIAL_KEY_ID"):
                p4m.os.environ.pop(k, None)
            self.assertTrue(p4m.ensure_mnemosyne_key())
        v = self._values(f)
        kid, key = v["MNEMOSYNE_CREDENTIAL_KEYS"].split(":")
        self.assertEqual(kid, v["MNEMOSYNE_CREDENTIAL_KEY_ID"])
        self.assertEqual(len(base64.b64decode(key, validate=True)), 32)   # how Mnemosyne's parse_keys reads it

    def test_generated_keys_are_standard_base64(self):
        for _ in range(20):   # a URL-safe key would show - or _ in almost every draw
            line = next(ln for ln in p4m.mnemosyne_key_entry().splitlines()
                        if ln.startswith("MNEMOSYNE_CREDENTIAL_KEYS="))
            key = line.split(":", 1)[1]
            self.assertEqual(len(base64.b64decode(key, validate=True)), 32)

    def test_keeps_an_existing_key(self):
        f = self._env(p4m.DEFAULT_ENV + "\nMNEMOSYNE_CREDENTIAL_KEY_ID=k\nMNEMOSYNE_CREDENTIAL_KEYS=k:abc\n")
        with mock.patch.object(p4m, "ENV_FILE", f), mock.patch.dict("os.environ", clear=False):
            for k in ("MNEMOSYNE_CREDENTIAL_KEYS", "MNEMOSYNE_CREDENTIAL_KEY_ID"):
                p4m.os.environ.pop(k, None)
            self.assertFalse(p4m.ensure_mnemosyne_key())
        self.assertEqual(self._values(f)["MNEMOSYNE_CREDENTIAL_KEYS"], "k:abc")

    def test_converts_an_existing_urlsafe_key_in_place_without_printing_it(self):
        f = self._env(p4m.DEFAULT_ENV + "\nMNEMOSYNE_CREDENTIAL_KEY_ID=local-1\n"
                      f"MNEMOSYNE_CREDENTIAL_KEYS=local-1:{URLSAFE}\n")
        with mock.patch.object(p4m, "ENV_FILE", f), mock.patch("builtins.print") as pr:
            self.assertTrue(p4m.convert_mnemosyne_keys())
            self.assertFalse(p4m.convert_mnemosyne_keys())   # already standard: the file is left alone
        pr.assert_not_called()
        v = self._values(f)
        self.assertEqual(v["MNEMOSYNE_CREDENTIAL_KEY_ID"], "local-1")
        self.assertEqual(v["MNEMOSYNE_CREDENTIAL_KEYS"], f"local-1:{STANDARD}")

    def test_convert_without_a_settings_file_changes_nothing(self):
        f = self._env(None)
        with mock.patch.object(p4m, "ENV_FILE", f):
            self.assertFalse(p4m.convert_mnemosyne_keys())
        self.assertFalse(f.exists())

    def test_replaces_an_empty_key_without_duplicating_lines(self):
        f = self._env(p4m.DEFAULT_ENV + "\nMNEMOSYNE_CREDENTIAL_KEYS=\n")
        with mock.patch.object(p4m, "ENV_FILE", f), mock.patch.dict("os.environ", clear=False):
            p4m.os.environ.pop("MNEMOSYNE_CREDENTIAL_KEYS", None)
            p4m.os.environ.pop("MNEMOSYNE_CREDENTIAL_KEY_ID", None)
            self.assertTrue(p4m.ensure_mnemosyne_key())
        text = f.read_text(encoding="utf-8")
        self.assertEqual(len(re.findall(r"^MNEMOSYNE_CREDENTIAL_KEYS=", text, re.M)), 1)
        self.assertEqual(len(re.findall(r"^MNEMOSYNE_CREDENTIAL_KEY_ID=", text, re.M)), 1)

    def test_the_key_is_never_printed(self):
        f = self._env(p4m.DEFAULT_ENV)
        with mock.patch.object(p4m, "ENV_FILE", f), mock.patch("builtins.print") as pr:
            p4m.os.environ.pop("MNEMOSYNE_CREDENTIAL_KEYS", None)
            p4m.ensure_mnemosyne_key()
        pr.assert_not_called()


class StandardKeysTest(unittest.TestCase):
    def test_urlsafe_key_becomes_standard_with_the_same_bytes(self):
        text = f"A=1\nMNEMOSYNE_CREDENTIAL_KEYS=local-1:{URLSAFE}\nB=2\n"
        self.assertEqual(p4m.with_standard_mnemosyne_keys(text),
                         f"A=1\nMNEMOSYNE_CREDENTIAL_KEYS=local-1:{STANDARD}\nB=2\n")

    def test_standard_key_is_left_as_is(self):
        text = f"MNEMOSYNE_CREDENTIAL_KEYS=local-1:{STANDARD}\n"
        self.assertEqual(p4m.with_standard_mnemosyne_keys(text), text)

    def test_unpadded_urlsafe_key_is_converted(self):
        text = f"MNEMOSYNE_CREDENTIAL_KEYS=k:{URLSAFE.rstrip('=')}\n"
        self.assertEqual(p4m.with_standard_mnemosyne_keys(text), f"MNEMOSYNE_CREDENTIAL_KEYS=k:{STANDARD}\n")

    def test_each_comma_separated_entry_is_converted_on_its_own(self):
        other = base64.b64encode(b"x" * 32).decode("ascii")
        text = f"MNEMOSYNE_CREDENTIAL_KEYS=old-1:{URLSAFE}, new_2:{other},k3:{URLSAFE}\n"
        self.assertEqual(p4m.with_standard_mnemosyne_keys(text),
                         f"MNEMOSYNE_CREDENTIAL_KEYS=old-1:{STANDARD}, new_2:{other},k3:{STANDARD}\n")

    def test_a_key_that_is_not_base64_is_left_for_mnemosyne_to_report(self):
        text = "MNEMOSYNE_CREDENTIAL_KEYS=k:not-a_key!\n"
        self.assertEqual(p4m.with_standard_mnemosyne_keys(text), text)

    def test_a_key_of_the_wrong_length_is_left_for_mnemosyne_to_report(self):
        text = f"MNEMOSYNE_CREDENTIAL_KEYS=k:{base64.urlsafe_b64encode(RAW[:31]).decode('ascii')}\n"
        self.assertRegex(text, "k:.*[-_]")
        self.assertEqual(p4m.with_standard_mnemosyne_keys(text), text)

    def test_a_quoted_value_is_left_as_is(self):
        text = f'MNEMOSYNE_CREDENTIAL_KEYS="k:{URLSAFE}"\n'
        self.assertEqual(p4m.with_standard_mnemosyne_keys(text), text)

    def test_other_settings_are_untouched(self):
        text = f"OTHER_KEYS=local-1:{URLSAFE}\nMNEMOSYNE_CREDENTIAL_KEY_ID=local-1\n"
        self.assertEqual(p4m.with_standard_mnemosyne_keys(text), text)


if __name__ == "__main__":
    unittest.main()
