"""gaia-mcp agent-memory tools (working state and lessons) against a fake Gaia client.
Run: python -m unittest discover -s tests (from dev-tools/gaia-mcp)"""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import server  # noqa: E402


class MemoryGaia:
    email = "nestor@example.com"
    flatten = staticmethod(server.Gaia.flatten)
    agent_state = server.Gaia.agent_state
    agent_lessons = server.Gaia.agent_lessons

    def __init__(self):
        self.rows = {}
        self.queries = []
        self.requests = []
        self.conflict = False

    def agent(self, name):
        return {"id": "ag-1", "name": "Nestor"}

    def find(self, module, query=None, **kw):
        self.queries.append((module, query))
        return list(self.rows.get(module, []))

    def request(self, method, path, params=None, body=None):
        self.requests.append((method, path, body))
        if self.conflict:
            raise server.GaiaError("Gaia returned 409", 409)
        attrs = body["data"]["attributes"]
        if method == "POST":
            return {"data": {"type": path, "id": f"{path}-1", "attributes": dict(attrs, version=1)}}
        return {"data": {"type": path.split("/")[0], "id": path.split("/")[1],
                         "attributes": dict(attrs, version=attrs.get("version", 0) + 1)}}


class AgentStateTest(unittest.TestCase):
    def setUp(self):
        self.g = MemoryGaia()
        self.tools = server.Tools(self.g)
        self.args = {"agent": "Nestor", "subject_type": "idea", "subject_id": "idea-1"}

    def test_no_state_yet(self):
        self.assertEqual(self.tools.get_agent_state(self.args), {"exists": False, "version": None, "state": None})
        self.assertIn("Agentstate.subjectId : idea-1", self.g.queries[0][1])

    def test_get_returns_version_and_parsed_state(self):
        self.g.rows["agentstate"] = [{"id": "s1", "version": 3, "body": '{"status": "x"}', "sessionId": "sess"}]
        out = self.tools.get_agent_state(self.args)
        self.assertEqual((out["exists"], out["version"], out["state"]), (True, 3, {"status": "x"}))

    def test_without_a_version_it_creates(self):
        out = self.tools.put_agent_state(dict(self.args, state={"status": "x"}, session_id="s"))
        method, path, body = self.g.requests[0]
        a = body["data"]["attributes"]
        self.assertEqual((method, path, out), ("POST", "agentstate", {"id": "agentstate-1", "version": 1}))
        self.assertEqual((a["agentId"], a["subjectType"], a["subjectId"], a["sessionId"]), ("ag-1", "idea", "idea-1", "s"))
        self.assertEqual(json.loads(a["body"]), {"status": "x"})

    def test_with_a_version_it_updates_that_row(self):
        self.g.rows["agentstate"] = [{"id": "s1", "version": 3, "body": "{}"}]
        out = self.tools.put_agent_state(dict(self.args, state='{"status": "y"}', version=3))
        method, path, body = self.g.requests[0]
        self.assertEqual((method, path, out["version"]), ("PATCH", "agentstate/s1", 4))
        self.assertEqual(body["data"]["attributes"]["version"], 3)
        self.assertNotIn("agentId", body["data"]["attributes"])

    def test_a_409_is_a_clear_conflict(self):
        self.g.rows["agentstate"] = [{"id": "s1", "version": 3, "body": "{}"}]
        self.g.conflict = True
        with self.assertRaises(server.GaiaError) as ctx:
            self.tools.put_agent_state(dict(self.args, state={}, version=2))
        self.assertEqual(ctx.exception.status, 409)
        self.assertIn("Version conflict", str(ctx.exception))

    def test_a_version_for_a_missing_state_is_an_error(self):
        with self.assertRaises(server.GaiaError):
            self.tools.put_agent_state(dict(self.args, state={}, version=1))
        self.assertEqual(self.g.requests, [])

    def test_bad_arguments_write_nothing(self):
        for bad in (dict(self.args, subject_type="project", state={}), dict(self.args, subject_id=" ", state={}),
                    dict(self.args, state="[1]"), dict(self.args, state=None), dict(self.args, state="{oops"),
                    dict(self.args, state={"a": "x" * 8001}), dict(self.args, state={}, version="abc")):
            with self.assertRaises(server.GaiaError):
                self.tools.put_agent_state(bad)
        self.assertEqual(self.g.requests, [])

    def test_a_create_409_says_one_exists_already(self):
        self.g.conflict = True
        with self.assertRaises(server.GaiaError) as ctx:
            self.tools.put_agent_state(dict(self.args, state={"a": 1}))
        self.assertEqual(ctx.exception.status, 409)
        self.assertIn("exists already", str(ctx.exception))


class AgentLessonTest(unittest.TestCase):
    def setUp(self):
        self.g = MemoryGaia()
        self.g.rows["agentlesson"] = [
            {"id": "l1", "kind": "practice", "text": "Be brief.", "status": "active", "weight": 1,
             "evidence": '[{"type":"idea","id":"a"}]'},
            {"id": "l2", "kind": "mistake", "text": "Never bundle fixes.", "status": "candidate", "weight": 4,
             "evidence": '[{"type":"idea","id":"b"}]'}]
        self.tools = server.Tools(self.g)
        self.args = {"agent": "Nestor", "kind": "practice", "text": "Brand new.",
                     "subject_type": "issue", "subject_id": "i-9"}

    def test_lessons_come_heaviest_first_and_can_be_filtered(self):
        out = self.tools.list_agent_lessons({"agent": "Nestor", "status": "active"})
        self.assertEqual([l["id"] for l in out["lessons"]], ["l2", "l1"])
        self.assertIn("Agentlesson.status : active", self.g.queries[0][1])
        with self.assertRaises(server.GaiaError):
            self.tools.list_agent_lessons({"agent": "Nestor", "status": "x"})

    def test_a_new_text_is_a_candidate_with_the_subject_as_evidence(self):
        out = self.tools.add_agent_lesson(self.args)
        a = self.g.requests[0][2]["data"]["attributes"]
        self.assertEqual((out["created"], a["status"], a["weight"]), (True, "candidate", 0))
        self.assertEqual(json.loads(a["evidence"]), [{"type": "issue", "id": "i-9"}])

    def test_a_matching_text_adds_evidence_instead(self):
        out = self.tools.add_agent_lesson(dict(self.args, text="  NEVER  bundle FIXES. "))
        method, path, body = self.g.requests[0]
        self.assertEqual((out["created"], out["evidenceCount"], method, path), (False, 2, "PATCH", "agentlesson/l2"))
        self.assertEqual(len(json.loads(body["data"]["attributes"]["evidence"])), 2)

    def test_known_evidence_is_not_added_twice(self):
        out = self.tools.add_agent_lesson(dict(self.args, text="never bundle fixes.", subject_type="idea",
                                               subject_id="b"))
        self.assertEqual((out["evidenceCount"], self.g.requests), (1, []))

    def test_a_retired_lesson_does_not_match(self):
        self.g.rows["agentlesson"][1]["status"] = "retired"
        self.assertTrue(self.tools.add_agent_lesson(dict(self.args, text="Never bundle fixes."))["created"])

    def test_bad_lessons_write_nothing(self):
        for bad in (dict(self.args, kind="tip"), dict(self.args, text=" "), dict(self.args, text="x" * 301),
                    dict(self.args, subject_type="x")):
            with self.assertRaises(server.GaiaError):
                self.tools.add_agent_lesson(bad)
        self.assertEqual(self.g.requests, [])

    def test_update_patches_only_the_given_fields(self):
        out = self.tools.update_agent_lesson({"lesson": "l2", "status": "retired", "merged_into": "l1", "weight": "2"})
        method, path, body = self.g.requests[0]
        self.assertEqual((method, path, out["changedFields"]), ("PATCH", "agentlesson/l2",
                                                                 ["mergedInto", "status", "weight"]))
        self.assertEqual(body["data"]["attributes"], {"status": "retired", "mergedInto": "l1", "weight": 2})
        self.g.requests.clear()
        for bad in ({"lesson": "l2"}, {"lesson": "l2", "status": "gone"}, {"lesson": "l2", "weight": "abc"},
                    {"lesson": "l2", "text": "x" * 301}, {"lesson": "l2", "merged_into": "l2"},
                    {"lesson": " ", "status": "active"}):
            with self.assertRaises(server.GaiaError):
                self.tools.update_agent_lesson(bad)
        self.assertEqual(self.g.requests, [])

    def test_the_tools_are_listed(self):
        names = {t[0] for t in server.TOOLS}
        self.assertLessEqual({"gaia_get_agent_state", "gaia_put_agent_state", "gaia_list_agent_lessons",
                              "gaia_add_agent_lesson", "gaia_update_agent_lesson"}, names)
        self.assertTrue(all(hasattr(server.Tools, t[1]) for t in server.TOOLS))


if __name__ == "__main__":
    unittest.main()
