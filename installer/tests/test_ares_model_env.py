"""Ares model settings passed from p4m.env. Run: python -m unittest discover -s tests"""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import p4m  # noqa: E402


def ares_override(cfg: dict[str, str]) -> str:
    with tempfile.TemporaryDirectory() as d, mock.patch.object(p4m, "STATE_DIR", Path(d)), \
            mock.patch.object(p4m, "CERT_DIR", Path(d) / "certs"), mock.patch.object(p4m, "settings", lambda: cfg):
        return p4m.write_overrides()["ares"].read_text(encoding="utf-8")


class AresModelEnvTest(unittest.TestCase):
    def test_set_values_are_passed_as_references(self):
        text = ares_override({"CLIO_MODEL": "claude-x", "ARES_DEFAULT_MODEL": "claude-y"})
        self.assertIn('CLIO_MODEL: "${CLIO_MODEL}"', text)
        self.assertIn('ARES_DEFAULT_MODEL: "${ARES_DEFAULT_MODEL}"', text)

    def test_unset_and_empty_values_are_left_out(self):
        text = ares_override({"CLIO_MODEL": "", "ANTHROPIC_API_KEY": "k"})
        self.assertNotIn("CLIO_MODEL", text)
        self.assertNotIn("ARES_DEFAULT_MODEL", text)

    def test_json_value_needs_no_escaping(self):
        self.assertEqual(p4m.ares_model_env({"CLIO_MODEL_PRICES": '{"m": {"input": 3}}'}),
                         {"CLIO_MODEL_PRICES": "${CLIO_MODEL_PRICES}"})

    def test_other_settings_are_not_passed(self):
        self.assertEqual(p4m.ares_model_env({"ANTHROPIC_API_KEY": "k", "P4M_DOMAIN": "x"}), {})


if __name__ == "__main__":
    unittest.main()
