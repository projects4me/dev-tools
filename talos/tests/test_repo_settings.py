"""The shipped repoSettings give long-suite repos a Bash cap above Claude Code's 600 s default (adt-5497)."""

import json
import unittest
from pathlib import Path

CONFIG = Path(__file__).resolve().parent.parent / "config.json"
DEFAULT_BASH_CAP_MS = 600000


class ShippedRepoSettingsTest(unittest.TestCase):
    def setUp(self):
        self.settings = json.loads(CONFIG.read_text(encoding="utf-8"))["repoSettings"]

    def test_gaia_runs_get_a_raised_cap(self):
        # a full ai test gaia (api backend, acl, client, search, then phpunit) runs past 10 minutes on the Linux host
        self.assertIn("gaia", self.settings)

    def test_every_entry_raises_the_default_cap(self):
        for repo, settings in self.settings.items():
            with self.subTest(repo=repo):
                self.assertGreater(int(settings["env"]["BASH_MAX_TIMEOUT_MS"]), DEFAULT_BASH_CAP_MS)


if __name__ == "__main__":
    unittest.main()
