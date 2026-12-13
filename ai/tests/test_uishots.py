"""The screenshot gate of `ai ship` (lib/uishots.py). Run: python -m unittest discover -s tests"""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import ship, uishots  # noqa: E402
from lib.common import AiError  # noqa: E402

PAIR = {"route": "/app/x", "width": 390, "theme": "dark", "pair": "/s/app-x/390-dark-pair.png"}


class GateTest(unittest.TestCase):
    def gate(self, files, rec=None, fingerprint="f1", reason=None, repo="prometheus", exists=True):
        with mock.patch.object(uishots.testmap, "changed_files", return_value=files), \
                mock.patch.object(uishots, "repo_dir", return_value="."), \
                mock.patch.object(uishots, "last", return_value=rec), \
                mock.patch.object(uishots.Path, "exists", return_value=exists), \
                mock.patch.object(uishots.results, "tree_fingerprint", return_value=fingerprint):
            return uishots.gate(repo, "origin/dev", reason)

    def test_no_template_or_style_change_needs_nothing(self):
        self.assertIsNone(self.gate(["app/models/a.js", "README.md"]))
        self.assertIsNone(self.gate(["a.hbs"], repo="gaia"))

    def test_refused_without_shots_or_reason(self):
        with self.assertRaisesRegex(AiError, "no recorded `ai look`"):
            self.gate(["app/templates/a.hbs"])

    def test_refused_when_the_tree_changed_since_the_look(self):
        rec = {"fingerprint": "old", "pairs": [PAIR]}
        with self.assertRaisesRegex(AiError, "tree changed since the last `ai look`"):
            self.gate(["app/styles/a.scss"], rec)

    def test_shots_whose_files_are_gone_are_refused(self):
        with self.assertRaises(AiError):
            self.gate(["a.hbs"], rec={"fingerprint": "f1", "pairs": [PAIR]}, exists=False)

    def test_a_non_text_reason_is_refused(self):
        with self.assertRaises(AiError):
            self.gate(["a.hbs"], reason=True)

    def test_current_shots_pass(self):
        result = self.gate(["app/styles/a.scss"], {"fingerprint": "f1", "pairs": [PAIR]})
        self.assertEqual((result["pairs"], result["reason"]), ([PAIR], None))

    def test_a_reason_passes_without_shots_and_is_shown(self):
        result = self.gate(["app/styles/a.scss"], reason=" no route shows it ")
        self.assertEqual(result["reason"], "no route shows it")
        self.assertIn("None: no route shows it", uishots.pr_section(result))
        self.assertIn("no route shows it", uishots.notes_html(result))

    def test_shots_win_over_a_reason(self):
        result = self.gate(["a.hbs"], {"fingerprint": "f1", "pairs": [PAIR]}, reason="x")
        self.assertIsNone(result["reason"])


class AttachTest(unittest.TestCase):
    def test_pairs_are_attached_under_unique_names_and_listed(self):
        with tempfile.TemporaryDirectory() as tmp:
            png = Path(tmp) / "app-x" / "390-dark-pair.png"
            png.parent.mkdir()
            png.write_bytes(b"png")
            result = {"files": ["a.hbs"], "reason": None, "pairs": [dict(PAIR, pair=str(png))]}
            seen = []
            uishots.attach(result, 7, lambda **a: seen.append((a["issue_number"], Path(a["file_path"]).name,
                                                               Path(a["file_path"]).read_bytes())))
            self.assertEqual(seen, [(7, "app-x-390-dark-pair.png", b"png")])
            self.assertIn("app-x-390-dark-pair.png", uishots.pr_section(result))

    def test_scrolled_pairs_get_their_position_in_the_name_and_label(self):
        pair = dict(PAIR, position="bottom", pair="/s/app-x/390-dark-bottom-pair.png")
        self.assertEqual(uishots.file_name(pair), "app-x-390-dark-bottom-pair.png")
        self.assertEqual(uishots.label(pair), "/app/x 390px dark, scrolled to the bottom")
        self.assertEqual(uishots.label(PAIR), "/app/x 390px dark")

    def test_attached_names_are_skipped_and_reported_one_by_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            pairs = []
            for route in ("a", "b"):
                png = Path(tmp) / route / "390-dark-pair.png"
                png.parent.mkdir()
                png.write_bytes(b"png")
                pairs.append(dict(PAIR, pair=str(png)))
            result = {"files": ["a.hbs"], "reason": None, "pairs": pairs}
            seen, done = [], []
            uishots.attach(result, 7, lambda **a: seen.append(Path(a["file_path"]).name), ["a-390-dark-pair.png"],
                           done.append)
            self.assertEqual(seen, ["b-390-dark-pair.png"])
            self.assertEqual(done, ["b-390-dark-pair.png"])

    def test_missing_shot_files_refuse_with_a_message(self):
        result = {"files": ["a.hbs"], "reason": None, "pairs": [dict(PAIR, pair="/nonexistent/x/390-dark-pair.png")]}
        with self.assertRaises(AiError):
            uishots.attach(result, 7, self.fail)

    def test_an_unreadable_record_counts_as_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "look-last.json"
            path.write_text("{half", encoding="utf-8")
            with mock.patch.object(uishots, "_file", return_value=path):
                self.assertIsNone(uishots.last())

    def test_nothing_to_attach_for_a_reason_or_no_ui_change(self):
        uishots.attach(None, 7, self.fail)
        uishots.attach({"pairs": [], "reason": "r"}, 7, self.fail)
        self.assertEqual(uishots.pr_section(None), "")


class ShipTest(unittest.TestCase):
    def test_pr_body_gets_the_screenshots_section(self):
        spec = {"what": "w", "why": "y"}
        body = ship.pr_body(spec, "adt-1", ["ok"], None, {"reason": "r", "pairs": []})
        self.assertIn("## Screenshots\nNone: r", body)
        self.assertNotIn("Screenshots", ship.pr_body(spec, "adt-1", ["ok"]))


if __name__ == "__main__":
    unittest.main()
