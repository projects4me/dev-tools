"""`p4m clio setup` against a faked Gaia. Run: python -m unittest discover -s tests"""

import itertools
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE.parent.parent / "gaia-mcp"))

import clio_setup  # noqa: E402
import p4m  # noqa: E402
import server  # noqa: E402

SECRET = "s3cret-value"
ARES_SCOPES = json.dumps(["issue.get", "searchpending.get", "agent.delegate", "agent.get"])


class FakeGaia:
    """Tables of plain rows. find() ignores the query, so the setup's exact match is what picks a row."""

    flatten = staticmethod(server.Gaia.flatten)

    def __init__(self, **tables):
        self.tables = {name: [dict(r) for r in rows] for name, rows in tables.items()}
        self.calls = []
        self.ids = itertools.count(1)

    def find(self, module, query=None, limit=None, **_):
        return [dict(r) for r in self.tables.get(module, [])]

    def request(self, method, path, params=None, body=None):
        self.calls.append((method, path, body))
        module, _, record_id = path.partition("/")
        rows = self.tables.setdefault(module, [])
        if method == "GET":
            return {"data": [self._res(module, r) for r in rows if r["id"] == record_id]}
        attributes = dict(body["data"]["attributes"])
        if method == "PATCH":
            row = next(r for r in rows if r["id"] == record_id)
            row.update(attributes)
            return {"data": self._res(module, row)}
        row = dict(attributes, id=f"{module}-{next(self.ids)}")
        if module == "serviceenrollmenttoken":
            row["token"] = "enroll-token"
        if module == "agent":
            row["userId"] = "user-clio"
            self.tables.setdefault("user", []).append({"id": "user-clio", "accountStatus": "Active"})
        rows.append(row)
        return {"data": self._res(module, row)}

    @staticmethod
    def _res(module, row):
        return {"type": module, "id": row["id"], "attributes": {k: v for k, v in row.items() if k != "id"}}

    def writes(self, method=None):
        return [(m, p) for m, p, _ in self.calls if m != "GET" and (method is None or m == method)]


PROJECT = {"id": "p1", "shortCode": "DOC", "workspaceId": "ws123456789"}
ARES_CLIENT = {"id": "sc-ares", "clientId": "service-ares", "kind": "ares", "status": "active", "scopes": ARES_SCOPES}
CLIO = {"id": "agent-1", "name": "Clio", "workspaceId": "ws123456789", "userId": "user-clio", "runtimeId": "sc-ares",
        "delegationScopes": json.dumps(list(clio_setup.DELEGATION_SCOPES))}
CFG = {"ANTHROPIC_API_KEY": "k", "GAIA_CLIENT_ID": "service-ares", "GAIA_CLIENT_SECRET": "x"}


def set_up(gaia, cfg=CFG, project="DOC"):
    enrolled, saved = [], []

    def enroll(token):
        enrolled.append(token)
        gaia.tables["serviceclient"].append({"id": "sc-new", "clientId": "service-new", "kind": "ares",
                                             "status": "active", "scopes": "[\"issue.get\"]"})
        return {"clientId": "service-new", "clientSecret": SECRET, "serviceClientId": "sc-new"}

    setup = clio_setup.ClioSetup(gaia, enroll, lambda cid, secret: saved.append((cid, secret)), "local.test")
    return setup, setup.run(cfg, project), enrolled, saved


def done_gaia(**overrides):
    tables = {"serviceclient": [ARES_CLIENT], "project": [PROJECT], "agent": [CLIO],
              "user": [{"id": "user-clio", "accountStatus": "Active"}],
              "membership": [{"id": "m1", "projectId": "p1", "userId": "user-clio"}],
              "projectai": [{"id": "pa1", "projectId": "p1", "enabled": 1, "provider": "anthropic",
                             "agentId": "agent-1"}]}
    tables.update(overrides)
    return FakeGaia(**tables)


class FreshSetupTest(unittest.TestCase):
    def setUp(self):
        self.gaia = FakeGaia(serviceclient=[], project=[PROJECT])
        _, self.report, self.enrolled, self.saved = set_up(self.gaia, {"ANTHROPIC_API_KEY": "k"})

    def test_enrolls_ares_with_an_admin_token_and_saves_its_secret(self):
        token_call = self.gaia.calls[0]
        self.assertEqual(token_call[:2], ("POST", "serviceenrollmenttoken"))
        self.assertEqual(token_call[2]["data"]["attributes"]["kind"], "ares")
        self.assertEqual(self.enrolled, ["enroll-token"])
        self.assertEqual(self.saved, [("service-new", SECRET)])
        self.assertTrue(self.report.credentials_changed)

    def test_creates_clio_bound_to_the_ares_client_in_the_project_workspace(self):
        agent = self.gaia.tables["agent"][0]
        self.assertEqual((agent["name"], agent["workspaceId"], agent["runtimeId"]), ("Clio", "ws123456789", "sc-new"))
        self.assertEqual(agent["delegationScopes"], list(clio_setup.DELEGATION_SCOPES))
        self.assertEqual(agent["email"], "clio.ws123456@local.test")

    def test_adds_the_membership_and_turns_ai_on_with_local_limits(self):
        self.assertEqual(self.gaia.tables["membership"][0], {"id": self.gaia.tables["membership"][0]["id"],
                                                             "projectId": "p1", "userId": "user-clio"})
        ai = self.gaia.tables["projectai"][0]
        clio_id = self.gaia.tables["agent"][0]["id"]
        self.assertEqual((ai["enabled"], ai["provider"], ai["agentId"]), (True, "anthropic", clio_id))
        self.assertEqual(ai["projectRequestsPerHour"], 300)

    def test_reports_the_scopes_the_api_cant_add(self):
        self.assertEqual(len(self.report.missing), 1)
        self.assertIn("agent.delegate, agent.get", self.report.missing[0])
        self.assertIn("sc-new", self.report.missing[0])

    def test_never_reports_the_secret(self):
        self.assertNotIn(SECRET, " ".join(self.report.done + self.report.missing))

    def test_writes_no_permission(self):
        self.assertFalse([p for _, p in self.gaia.writes() if p.split("/")[0] in ("role", "userrole", "permission")])


class RerunTest(unittest.TestCase):
    def test_changes_nothing_when_everything_is_set_up(self):
        gaia = done_gaia()
        _, report, enrolled, saved = set_up(gaia)
        self.assertEqual(gaia.writes(), [])
        self.assertEqual((enrolled, saved, report.missing), ([], [], []))
        self.assertFalse(report.credentials_changed)

    def test_rebinds_clio_and_adds_the_scopes_it_lacks(self):
        gaia = done_gaia(agent=[dict(CLIO, runtimeId="sc-talos", delegationScopes='["doc.get", "issue.get"]')])
        set_up(gaia)
        self.assertEqual(gaia.writes(), [("PATCH", "agent/agent-1")])
        agent = gaia.tables["agent"][0]
        self.assertEqual(agent["runtimeId"], "sc-ares")
        self.assertEqual(agent["delegationScopes"], ["doc.get", "issue.get", "docassist.get", "docassist.update",
                                                     "user.get"])

    def test_turns_ai_on_and_sets_clio_on_an_existing_row_without_touching_limits(self):
        gaia = done_gaia(projectai=[{"id": "pa1", "projectId": "p1", "enabled": "0", "provider": "anthropic",
                                     "agentId": None, "userBudgetUsd": 1}])
        set_up(gaia)
        patch = [b for m, p, b in gaia.calls if p == "projectai/pa1"][0]["data"]["attributes"]
        self.assertEqual(patch, {"enabled": True, "agentId": "agent-1", "id": "pa1"})

    def test_a_clio_of_another_workspace_is_not_reused(self):
        gaia = done_gaia(agent=[dict(CLIO, workspaceId="other")])
        set_up(gaia)
        self.assertIn(("POST", "agent"), gaia.writes())

    def test_reports_an_inactive_clio_user(self):
        gaia = done_gaia(user=[{"id": "user-clio", "accountStatus": "Disabled"}])
        _, report, _, _ = set_up(gaia)
        self.assertIn("disabled", report.missing[0])

    def test_reports_a_new_clio_whose_user_is_not_live(self):
        gaia = done_gaia(agent=[])
        gaia.tables["user"] = []
        real = gaia.request

        def request(method, path, body=None):
            reply = real(method, path, body=body)
            if (method, path) == ("POST", "agent"):
                gaia.tables["user"][-1]["accountStatus"] = "Pending"
            return reply
        gaia.request = request
        _, report, _, _ = set_up(gaia)
        self.assertTrue(any("pending" in line for line in report.missing))


class AresClientTest(unittest.TestCase):
    def test_replaces_a_runtime_kind_client_and_says_to_disable_it(self):
        gaia = done_gaia(serviceclient=[dict(ARES_CLIENT, kind="runtime")])
        _, report, enrolled, saved = set_up(gaia)
        self.assertEqual(saved, [("service-new", SECRET)])
        self.assertTrue(any("kind runtime" in line for line in report.done))
        self.assertTrue(any("disable it" in line for line in report.missing))
        self.assertEqual(gaia.tables["agent"][0]["runtimeId"], "sc-new")

    def test_enrolls_when_gaia_doesnt_know_the_configured_client(self):
        gaia = done_gaia(serviceclient=[])
        _, report, enrolled, _ = set_up(gaia)
        self.assertEqual(enrolled, ["enroll-token"])
        self.assertFalse(any("disable it" in line for line in report.missing))

    def test_reports_a_missing_anthropic_key(self):
        _, report, _, _ = set_up(done_gaia(), dict(CFG, ANTHROPIC_API_KEY=""))
        self.assertIn("ANTHROPIC_API_KEY", report.missing[0])

    def test_without_a_project_only_the_ares_client_is_set_up(self):
        gaia = done_gaia()
        _, report, _, _ = set_up(gaia, project=None)
        self.assertEqual(gaia.writes(), [])
        self.assertIn("--project", report.missing[0])


class ProjectTest(unittest.TestCase):
    def test_unknown_project(self):
        with self.assertRaisesRegex(clio_setup.SetupError, "no project with shortcode 'NOPE'"):
            set_up(done_gaia(), project="NOPE")

    def test_project_without_a_workspace(self):
        with self.assertRaisesRegex(clio_setup.SetupError, "has no workspace"):
            set_up(done_gaia(project=[dict(PROJECT, workspaceId=None)]))


class ScopesTest(unittest.TestCase):
    def test_reads_a_list_or_its_json_text(self):
        self.assertEqual(clio_setup.scopes_of(["a.get"]), ["a.get"])
        self.assertEqual(clio_setup.scopes_of('["a.get", "b.get"]'), ["a.get", "b.get"])
        self.assertEqual(clio_setup.scopes_of(None), [])
        self.assertEqual(clio_setup.scopes_of("not json"), [])


class EnvAndClientTest(unittest.TestCase):
    def test_replaces_set_and_empty_values_and_appends_missing_ones(self):
        text = "# c\nGAIA_CLIENT_ID=\nOTHER=1\n"
        out = p4m.with_env_values(text, {"GAIA_CLIENT_ID": "service-new", "GAIA_CLIENT_SECRET": r"a\1b"})
        self.assertEqual(out, "# c\nGAIA_CLIENT_ID=service-new\nOTHER=1\nGAIA_CLIENT_SECRET=a\\1b\n")

    def test_saves_the_ares_credentials_in_p4m_env(self):
        with tempfile.TemporaryDirectory() as d:
            env = Path(d) / "p4m.env"
            env.write_text("GAIA_CLIENT_ID=old\nGAIA_CLIENT_SECRET=old\n", encoding="utf-8")
            with mock.patch.object(p4m, "ENV_FILE", env):
                p4m.save_ares_credentials("service-new", SECRET)
            self.assertEqual(env.read_text(encoding="utf-8"),
                             f"GAIA_CLIENT_ID=service-new\nGAIA_CLIENT_SECRET={SECRET}\n")

    def test_reads_the_app_client_from_prometheus_config(self):
        with tempfile.TemporaryDirectory() as d:
            js = Path(d) / "environment.js"
            js.write_text("api: {\n    clientId: 'app',\n    clientSecret: 'abc123',\n", encoding="utf-8")
            self.assertEqual(p4m.app_client(js), ("app", "abc123"))
            with self.assertRaisesRegex(p4m.P4MError, "prometheus checked out"):
                p4m.app_client(Path(d) / "missing.js")


if __name__ == "__main__":
    unittest.main()
