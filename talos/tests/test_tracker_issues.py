"""Tracker.issues_in: one Gaia query per project over the matching milestones, finished statuses left out.
Run: python -m unittest discover -s tests"""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib.tracker import LinkRefused, Tracker  # noqa: E402


class StubGaia:
    def __init__(self, milestones, rows=(), blockers=None, links=None):
        self.milestones, self.rows, self.finds = milestones, list(rows), []
        self.blockers, self.links, self.blocker_calls = blockers or {}, links or {}, 0

    def blockers_in_project(self, project_id):
        self.blocker_calls += 1
        return self.blockers

    def links_of(self, number):
        return {"blockedBy": [{"issueNumber": n} for n in self.links.get(number, [])]}

    def issue_by_number(self, number, rels=None):
        return next(r for r in self.rows if int(r["issueNumber"]) == number)

    def project_options(self, project, needs):
        return {"id": "p1", "milestones": self.milestones}, {}

    def find(self, module, query, rels=None, limit=None):
        self.finds.append((module, query, rels, limit))
        return self.rows


def row(number, status, milestone, description=""):
    return {"issueNumber": str(number), "id": f"i{number}", "issuestatus": {"name": status},
            "issuemilestone": {"name": milestone}, "project": {"name": "A Gaia"}, "description": description}


class IssuesInTest(unittest.TestCase):
    def tracker(self, gaia):
        return Tracker(SimpleNamespace(name="agamemnon"), gaia=gaia, env={})

    def test_one_query_over_the_matching_milestones_without_the_skipped_statuses(self):
        gaia = StubGaia([{"id": "m1", "name": "aga-v1"}, {"id": "m2", "name": "Claude-v1"},
                         {"id": "m3", "name": "AGA-Workspace"}], [row(5, "new", "aga-v1")])
        issues = self.tracker(gaia).issues_in("A Gaia", "aga-", skip_statuses=("done", "wont_fix"))
        self.assertEqual([(i["number"], i["status"], i["milestone"]) for i in issues], [(5, "new", "aga-v1")])
        self.assertEqual(len(gaia.finds), 1)
        module, query, rels, limit = gaia.finds[0]
        self.assertEqual((module, rels, limit), ("issue", Tracker.ISSUE_RELS, -1))
        self.assertEqual(query, "((Issue.projectId : p1) AND ((Issue.milestoneId : m1) OR (Issue.milestoneId : m3))"
                                " AND (issuestatus.name !: done) AND (issuestatus.name !: wont_fix))")

    def test_every_status_without_skips(self):
        gaia = StubGaia([{"id": "m1", "name": "aga-v1"}])
        self.tracker(gaia).issues_in("A Gaia", "aga-")
        self.assertEqual(gaia.finds[0][1], "((Issue.projectId : p1) AND ((Issue.milestoneId : m1)))")

    def test_no_query_without_a_matching_milestone(self):
        gaia = StubGaia([{"id": "m2", "name": "Claude-v1"}])
        self.assertEqual(self.tracker(gaia).issues_in("A Gaia", "aga-", skip_statuses=("done",)), [])
        self.assertEqual(gaia.finds, [])


class DependsOnTest(unittest.TestCase):
    LINE = "<p><strong>Depends on:</strong> adt-12, #11</p>"

    def issue(self, description, links):
        gaia = StubGaia([], [row(5, "new", "aga-v1", description)], links={5: links})
        return Tracker(SimpleNamespace(name="a"), gaia=gaia, env={}).issue(5)["dependsOn"]

    def test_links_only(self):
        self.assertEqual(self.issue("", [9, 7]), [7, 9])

    def test_description_text_is_not_a_dependency(self):
        self.assertEqual(self.issue(self.LINE, []), [])
        self.assertEqual(self.issue("<p>it depends on the actor's role permissions (D-064)</p>", []), [])
        self.assertEqual(self.issue("<p>Depends on: #4160</p>", []), [])

    def test_links_win_over_description_text(self):
        self.assertEqual(self.issue(self.LINE, [12, 3]), [3, 12])

    def test_none(self):
        self.assertEqual(self.issue("", []), [])

    def test_issues_in_makes_one_link_query_for_the_scan(self):
        gaia = StubGaia([{"id": "m1", "name": "aga-v1"}],
                        [row(5, "new", "aga-v1", self.LINE), row(6, "new", "aga-v1")], blockers={5: [12, 2]})
        issues = Tracker(SimpleNamespace(name="a"), gaia=gaia, env={}).issues_in("A Gaia", "aga-")
        self.assertEqual([i["dependsOn"] for i in issues], [[2, 12], []])
        self.assertEqual(gaia.blocker_calls, 1)


class LinkIssuesTest(unittest.TestCase):
    def test_a_refusal_is_its_own_error_with_gaias_message(self):
        import server as gaia_mcp

        class Refusing:
            def link_issues(self, *a):
                raise gaia_mcp.GaiaValidationError("Would create a cycle", 422)

        t = Tracker(SimpleNamespace(name="a"), gaia=Refusing(), env={})
        with self.assertRaises(LinkRefused) as c:
            t.link_issues(1, 2, "blocks")
        self.assertIn("cycle", str(c.exception))


class LogEstimateTest(unittest.TestCase):
    def test_hours_are_logged_as_an_estimate_in_days_of_8_hours(self):
        class Gaia:
            def __init__(self):
                self.posted = []

            def issue_by_number(self, number, rels=None):
                return {"id": "i9", "issueNumber": number, "projectId": "p1", "projectShortcode": "adt"}

            def request(self, method, path, body=None):
                self.posted.append((method, path, body["data"]["attributes"]))

        gaia = Gaia()
        t = Tracker(SimpleNamespace(name="nestor"), gaia=gaia, env={})
        t.log_estimate(9, 12.5, "Planned by Agent Nestor")
        for hours in (0.5, 8, 40):
            t.log_estimate(9, hours, "x")
        (method, path, first), *rest = gaia.posted
        self.assertEqual((method, path), ("POST", "timelog"))
        self.assertEqual({k: first[k] for k in ("issueId", "context", "days", "hours", "minutes", "description")},
                         {"issueId": "i9", "context": "est", "days": 1, "hours": 4, "minutes": 30,
                          "description": "Planned by Agent Nestor"})
        self.assertNotIn("spentOn", first)
        self.assertEqual([(a["days"], a["hours"], a["minutes"]) for _, _, a in rest],
                         [(0, 0, 30), (1, 0, 0), (5, 0, 0)])


if __name__ == "__main__":
    unittest.main()
