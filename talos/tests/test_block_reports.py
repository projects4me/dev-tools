"""Reporting blocks and hand-offs to Gaia (block_reports.py) with a fake client, and the dispatcher's end-of-run path."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import block_reports  # noqa: E402
import test_dispatcher  # noqa: E402
from test_dispatcher import result  # noqa: E402
from test_policy import make_issue  # noqa: E402


class FakeClient:
    """Gaia's answer to a block report carries the class it gave the block (block_class)."""

    def __init__(self, fail=None, block_class="broken"):
        self.posts, self.fail, self.block_class = [], fail, block_class

    def request(self, method, path, params=None, body=None):
        if self.fail:
            raise self.fail
        self.posts.append((method, path, body["data"]["attributes"]))
        answer = dict(body["data"]["attributes"])
        if path == "agentblock" and self.block_class:
            answer["class"] = self.block_class
        return {"data": {"id": f"{path}-1", "attributes": answer}}

    @staticmethod
    def flatten(payload):
        return [{"id": payload["data"]["id"], **payload["data"]["attributes"]}]


def reporter(client):
    return block_reports.Reporter(lambda: client, "odysseus")


ISSUE = {"id": "iss-1", "number": 42}


class ReporterTest(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.object(block_reports, "log", lambda *a, **k: None)
        patch.start()
        self.addCleanup(patch.stop)

    def test_block_is_posted_with_its_detail(self):
        client = FakeClient()
        block = reporter(client).block(ISSUE, "ag-1", "implement", "base_test_failed", "tail")
        self.assertEqual(block, block_reports.ReportedBlock("agentblock-1", "broken"))
        self.assertFalse(block.retried_by_gaia)
        self.assertEqual(client.posts, [("POST", "agentblock", {
            "issueId": "iss-1", "agentId": "ag-1", "step": "implement", "reason": "base_test_failed",
            "detail": "tail"})])

    def test_contention_and_service_down_blocks_are_retried_by_gaia(self):
        for block_class, retried in (("contention", True), ("service_down", True), ("other", False), ("", False)):
            block = reporter(FakeClient(block_class=block_class)).block(ISSUE, "ag-1", "implement", "r")
            self.assertEqual((block.block_class, block.retried_by_gaia), (block_class, retried))

    def test_unknown_step_is_other_and_empty_tail_falls_back_to_the_reason(self):
        client = FakeClient()
        reporter(client).block(ISSUE, "ag-1", "nonsense", "agent_blocked", "")
        attributes = client.posts[0][2]
        self.assertEqual((attributes["step"], attributes["detail"]), ("other", "agent_blocked"))

    def test_handed_off_event_carries_the_block(self):
        client = FakeClient()
        self.assertTrue(reporter(client).handed_off(ISSUE, "ag-1", block_id="blk"))
        self.assertEqual(client.posts[0][1:], ("agentevent", {
            "issueId": "iss-1", "agentId": "ag-1", "kind": "handed_off", "blockId": "blk"}))

    def test_a_failing_report_is_logged_not_raised(self):
        client = FakeClient(fail=RuntimeError("gaia down"))
        self.assertIsNone(reporter(client).block(ISSUE, "ag-1", "implement", "r"))
        self.assertFalse(reporter(client).handed_off(ISSUE, "ag-1"))

    def test_without_an_agent_id_nothing_is_sent(self):
        client = FakeClient()
        self.assertIsNone(reporter(client).block(ISSUE, "", "implement", "r"))
        self.assertFalse(reporter(client).handed_off(ISSUE, ""))
        self.assertEqual(client.posts, [])


class MaskTest(unittest.TestCase):
    def test_secrets_are_masked(self):
        text = ("token ghp_" + "a" * 30 + "\nAuthorization: Bearer abcdefgh12345\nGAIA_PASSWORD=hunter2\n"
                "git clone https://user:pw123@host/x\nplain line")
        out = block_reports.mask(text)
        for secret in ("ghp_aaaa", "abcdefgh12345", "hunter2", "pw123"):
            self.assertNotIn(secret, out)
        self.assertIn("plain line", out)

    def test_escaped_json_and_private_keys_are_masked(self):
        text = ('{"text":"{\\"client_secret\\": \\"s3cr3tvalue\\"}"}\n'
                "-----BEGIN OPENSSH PRIVATE KEY-----\nAAAAkeybody\n-----END OPENSSH PRIVATE KEY-----\nafter")
        out = block_reports.mask(text)
        self.assertNotIn("s3cr3tvalue", out)
        self.assertNotIn("keybody", out)
        self.assertIn("after", out)

    def test_tail_is_cut_to_8kb_and_masked(self):
        path = Path(tempfile.mkdtemp()) / "run.json"
        path.write_text("x" * 20000 + "\nSECRET_TOKEN=abc123xyz\nend", encoding="utf-8")
        tail = block_reports.log_tail(path)
        self.assertLessEqual(len(tail.encode()), block_reports.TAIL_BYTES)
        self.assertIn("SECRET_TOKEN=***", tail)
        self.assertEqual(block_reports.log_tail(None), "")
        self.assertEqual(block_reports.log_tail(path.parent / "missing"), "")


class DispatcherReportTest(unittest.TestCase):
    """The dispatcher reports a blocked run and its hand-off; other outcomes only the hand-off. Borrows the
    dispatcher suite's fixture without inheriting its tests."""
    setUp, tearDown, dispatch = (test_dispatcher.DispatcherTest.setUp, test_dispatcher.DispatcherTest.tearDown,
                                 test_dispatcher.DispatcherTest.dispatch)

    def run_with(self, outcome, client, agent_id="ag-1", retrying=None):
        """One run; `retrying` is the Gaia block the run retries (Dispatcher.retry_block)."""
        issue = make_issue()
        init = test_dispatcher.dispatcher_mod.Dispatcher.__init__

        def init_retrying(d, *args, **kwargs):
            init(d, *args, **kwargs)
            if retrying:
                test_dispatcher.dispatcher_mod.sessions.update(d.agent.name, 42, gaia_block=retrying,
                                                               gaia_retrying=True)

        with mock.patch.object(test_dispatcher.dispatcher_mod.Dispatcher, "__init__", init_retrying):
            self.outcome, tracker = self.dispatch(issue, [result(outcome)], reporter=reporter(client),
                                                  gaia_agent_id=agent_id)
        return tracker

    def test_blocked_run_posts_a_block_then_the_hand_off(self):
        client = FakeClient()
        self.run_with("blocked", client)
        self.assertEqual([p[1] for p in client.posts], ["agentblock", "agentevent"])
        self.assertEqual(client.posts[0][2]["reason"], "agent_blocked")
        self.assertEqual(client.posts[1][2]["blockId"], "agentblock-1")

    def test_a_block_gaia_retries_stays_with_the_agent(self):
        """AR-004: Talos neither hands a contention or service_down block off (so Agamemnon never holds or retries
        it) nor retries it itself; the issue stays assigned to the agent for Gaia's timer."""
        for block_class in block_reports.RETRIED_CLASSES:
            client = FakeClient(block_class=block_class)
            tracker = self.run_with("blocked", client)
            self.assertEqual(self.outcome, "blocked")
            self.assertEqual(tracker.handoffs, [])
            self.assertEqual(tracker._issue["assignee"], test_dispatcher.AGENT_ID)
            self.assertEqual([p[1] for p in client.posts], ["agentblock"])     # no hand-off event either
            self.assertIn(f"Agent Odysseus is blocked ({block_class}), Gaia retries it", tracker.comments)
            self.assertEqual(len(self.calls), 1)        # one run: no retry of Talos' own
            self.calls.clear()

    def test_a_block_gaia_does_not_retry_is_handed_off(self):
        for block_class in ("broken", "other", ""):
            tracker = self.run_with("blocked", FakeClient(block_class=block_class))
            self.assertEqual(len(tracker.handoffs), 1)

    def test_a_retry_that_hands_the_issue_on_resolves_its_block(self):
        client = FakeClient()
        self.run_with("done", client, retrying="blk-7")
        self.assertEqual(client.posts, [("POST", "agentevent", {
            "issueId": make_issue()["id"], "agentId": "ag-1", "kind": "handed_off", "blockId": "blk-7"})])

    def test_a_retry_that_needs_input_resolves_its_block_with_the_hand_off(self):
        client = FakeClient()
        self.run_with("needs_input", client, retrying="blk-7")
        self.assertEqual([p[2].get("blockId") for p in client.posts], ["blk-7"])

    def test_a_reconcile_skips_an_issue_left_for_gaia_until_gaia_asks(self):
        """A contention or service_down block leaves the issue with the agent; a reconnect must not re-run it."""
        client = FakeClient(block_class="contention")
        holder = {}
        self.dispatch(make_issue(), [result("blocked")], holder=holder, reporter=reporter(client),
                      gaia_agent_id="ag-1")
        d = holder["d"]
        self.assertIsNone(d.handle(42, reconcile=True))
        self.assertEqual(len(self.calls), 1)
        test_dispatcher.dispatcher_mod.sessions.update(d.agent.name, 42, gaia_retrying=True)   # retry_block
        self.assertFalse(d._waits_for_gaia(42))

    def test_retry_block_stores_nothing_while_the_issue_is_queued(self):
        holder = {}
        self.dispatch(make_issue(), [result("done")], holder=holder)
        d = holder["d"]
        d._pending.add(42)
        self.assertFalse(d.retry_block(42, "blk-1", "test"))
        self.assertFalse(test_dispatcher.dispatcher_mod.sessions.get(d.agent.name, 42).get("gaia_block"))

    def test_a_run_that_retries_nothing_reports_no_hand_on(self):
        client = FakeClient()
        self.run_with("done", client)
        self.assertEqual(client.posts, [])

    def test_needs_input_posts_only_the_hand_off(self):
        client = FakeClient()
        self.run_with("needs_input", client)
        self.assertEqual([p[1] for p in client.posts], ["agentevent"])

    def test_a_report_failure_never_fails_the_run(self):
        client = FakeClient(fail=RuntimeError("gaia down"))
        tracker = self.run_with("blocked", client)
        self.assertEqual(len(tracker.handoffs), 1)

    def test_an_address_review_block_is_a_review_fix(self):
        client = FakeClient()
        issue = make_issue(status_before_pickup="in_review")
        self.dispatch(issue, [result("blocked")], reporter=reporter(client), gaia_agent_id="ag-1")
        self.assertEqual(client.posts[0][2]["step"], "review_fix")

    def test_an_agent_not_declared_in_gaia_reports_nothing(self):
        client = FakeClient()
        tracker = self.run_with("blocked", client, agent_id="")
        self.assertEqual((client.posts, len(tracker.handoffs)), ([], 1))

    def test_a_refused_command_is_reported_as_a_broken_block(self):
        client = FakeClient()
        done = result("done")
        done["permission_denials"] = [{"tool_name": "Bash", "tool_input": {"command": "docker ps"}}]
        self.dispatch(make_issue(), [done], reporter=reporter(client), gaia_agent_id="ag-1")
        blocks = [p for p in client.posts if p[1] == "agentblock"]
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0][2]["reason"], "broken: permission refused for Bash: docker ps")


class RefusedCommandsTest(unittest.TestCase):
    def test_names_each_refused_command_once(self):
        denials = [{"tool_name": "Bash", "tool_input": {"command": "git  push\norigin"}},
                   {"tool_name": "Bash", "tool_input": {"command": "git push origin"}},
                   {"tool_name": "WebFetch", "tool_input": {"url": "x"}}, "junk"]
        self.assertEqual(block_reports.refused_commands({"permission_denials": denials}),
                         ["Bash: git push origin", "WebFetch"])

    def test_no_denials_no_refusal(self):
        for result_ in (None, {}, {"permission_denials": []}, {"permission_denials": "x"}):
            self.assertEqual(block_reports.refused_commands(result_), [])

    def test_secrets_in_a_refused_command_are_masked(self):
        found = block_reports.refused_commands({"permission_denials": [
            {"tool_name": "Bash", "tool_input": {"command": "curl -H 'Authorization: Bearer abcdefghijkl1234'"}}]})
        self.assertNotIn("abcdefghijkl1234", found[0])


if __name__ == "__main__":
    unittest.main()
