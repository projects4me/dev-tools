"""Unit tests for the one-off "Depends on" -> blocks link migration. Run: python -m unittest discover -s tests"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import dependency_migrate as migrate  # noqa: E402
from lib.config import TalosError  # noqa: E402
from lib.tracker import LinkRefused  # noqa: E402


class FakeTracker:
    def __init__(self, issues, links=None, missing=(), refuse=(), gone=()):
        self.issues, self.links, self.missing, self.refuse = issues, links or {}, set(missing), set(refuse)
        self.gone = set(gone)
        self.created = []

    def open_issues(self):
        return self.issues

    def blocks_links(self):
        return self.links

    def issue_exists(self, number):
        return number not in self.missing

    def link_issues(self, source, target, link_type):
        if (source, target) in self.gone:
            raise TalosError("issue not found")
        if (source, target) in self.refuse:
            raise LinkRefused("would make a cycle")
        self.created.append((source, target, link_type))


def issue(number, text, status="new", project="A Gaia"):
    return {"number": number, "project": project, "status": status, "description": text}


class MigrateTest(unittest.TestCase):
    def test_missing_link_is_planned_and_created(self):
        t = FakeTracker([issue(10, "<p>Depends on: #7, aprom-8</p>")])
        result = migrate.plan(t)
        self.assertEqual(result.rows, [{"issue": 10, "project": "A Gaia", "blockers": [7, 8]}])
        created, refused = migrate.apply(t, result)
        self.assertEqual((created, refused), (2, []))
        self.assertEqual(t.created, [(7, 10, "blocks"), (8, 10, "blocks")])

    def test_existing_link_is_skipped(self):
        t = FakeTracker([issue(10, "Depends on: #7, #8")], links={10: {7}})
        result = migrate.plan(t)
        self.assertEqual(result.rows[0]["blockers"], [8])
        self.assertEqual(result.existing, 1)

    def test_unresolvable_and_self_references_are_reported_not_linked(self):
        t = FakeTracker([issue(10, "Depends on: #99, #10, #7")], missing=[99])
        result = migrate.plan(t)
        self.assertEqual(result.rows[0]["blockers"], [7])
        self.assertEqual({(s["reference"], s["reason"]) for s in result.skipped},
                         {(99, "not found or not visible"), (10, "it names the issue itself")})
        migrate.apply(t, result)
        self.assertEqual(t.created, [(7, 10, "blocks")])

    def test_dry_run_plan_writes_nothing(self):
        t = FakeTracker([issue(10, "Depends on: #7")])
        migrate.report(migrate.plan(t))
        self.assertEqual(t.created, [])

    def test_finished_issues_and_no_text_are_ignored(self):
        t = FakeTracker([issue(10, "Depends on: #7", status="Won't fix"), issue(11, "Depends on: #7", status="done"),
                         issue(12, "Related to #7"), issue(13, None)])
        self.assertEqual(migrate.plan(t).rows, [])

    def test_refused_link_is_reported_and_the_rest_go_on(self):
        t = FakeTracker([issue(10, "Depends on: #7, #8")], refuse=[(7, 10)])
        created, refused = migrate.apply(t, migrate.plan(t))
        self.assertEqual(created, 1)
        self.assertEqual(refused, [{"issue": 10, "reference": 7, "reason": "would make a cycle"}])
        text = migrate.report(migrate.plan(t), refused, created)
        self.assertIn("Gaia refused", text)


class StopTest(unittest.TestCase):
    def test_lost_reference_stops_the_run_and_reports_what_was_created(self):
        t = FakeTracker([issue(10, "<p>Depends on: #7, #8</p>")], gone=[(8, 10)])
        created, refused = migrate.apply(t, migrate.plan(t))
        self.assertEqual((created, t.created), (1, [(7, 10, "blocks")]))
        self.assertIn("stopped", refused[0]["reason"])


if __name__ == "__main__":
    unittest.main()
