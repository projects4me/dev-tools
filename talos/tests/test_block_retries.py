"""Gaia's block retries (block_retries.py): reading agent.retry.requested, moving the block to retrying and queueing
the issue, the catch-up of retry_due blocks on (re)connect, and what is not retried."""

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import block_retries  # noqa: E402
from lib.config import TalosError  # noqa: E402

AGENT_USER = "u-agent"


def due(block_id="b-1", issue_id="i-1", retry_count=1, status="retry_due", agent_id="ag-1"):
    return {"id": block_id, "issueId": issue_id, "agentId": agent_id, "status": status, "retryCount": retry_count}


class FakeGaia:
    """The service client: blocks by id (GET), PATCHes recorded, find() answers the retry_due query."""

    def __init__(self, blocks=(due(),), fail_patch=None):
        self.blocks, self.fail_patch = list(blocks), fail_patch
        self.patches, self.queries = [], []

    def request(self, method, path, params=None, body=None):
        if method == "GET":
            row = next((b for b in self.blocks if path == f"agentblock/{b['id']}"), None)
            if row is None:
                raise RuntimeError(f"no {path}")
            attributes = {k: v for k, v in row.items() if k != "id"}
            return {"data": {"type": "agentblock", "id": row["id"], "attributes": attributes}}
        if self.fail_patch:
            raise self.fail_patch
        self.patches.append((method, path, body["data"]["attributes"]))
        for row in self.blocks:
            if path == f"agentblock/{row['id']}":
                row.update(body["data"]["attributes"])
        return {"data": body["data"]}

    def find(self, module, query=None, limit=None, **kwargs):
        self.queries.append((module, query))
        return [b for b in self.blocks if b["status"] == block_retries.RETRY_DUE]


class FakeTracker:
    def __init__(self, issues):
        self.issues = issues

    def issue_by_id(self, issue_id):
        if issue_id not in self.issues:
            raise TalosError(f"no issue {issue_id}")
        return dict(self.issues[issue_id])


class FakeDispatcher:
    user_id = AGENT_USER

    def __init__(self, queued=True):
        self.retries, self.queued = [], queued

    def retry_block(self, number, block_id, source):
        self.retries.append((number, block_id, source))
        return self.queued


def retrier(gaia, issues=None, queued=True):
    agent = mock.Mock(gaia_agent_id="ag-1")
    agent.name = "odysseus"
    issues = {"i-1": {"number": 42, "assignee": AGENT_USER}} if issues is None else issues
    dispatcher = FakeDispatcher(queued)
    return block_retries.Retrier(agent, FakeTracker(issues), dispatcher, lambda: gaia), dispatcher


class RequestOfTest(unittest.TestCase):
    def test_reads_the_ids_and_attempt_from_the_meta(self):
        envelope = {"eventName": block_retries.EVENT, "resource": "agentblock",
                    "meta": {"blockId": "b-1", "issueId": "i-1", "agentId": "ag-1", "attempt": 2}}
        self.assertEqual(block_retries.request_of(envelope),
                         {"blockId": "b-1", "issueId": "i-1", "agentId": "ag-1", "attempt": 2})

    def test_other_or_incomplete_envelopes_are_none(self):
        self.assertIsNone(block_retries.request_of({"eventName": "workflow.agent.run.requested", "meta": {}}))
        self.assertIsNone(block_retries.request_of({"eventName": block_retries.EVENT,
                                                    "meta": {"blockId": "b-1", "issueId": "i-1"}}))
        self.assertIsNone(block_retries.request_of(None))


class RetryTest(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.object(block_retries, "log", lambda *a, **k: None)
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_request_moves_the_block_to_retrying_then_queues_the_issue(self):
        gaia = FakeGaia()
        r, dispatcher = retrier(gaia)
        self.assertTrue(r.retry("b-1", 2, "requested"))
        self.assertEqual(gaia.patches, [("PATCH", "agentblock/b-1", {"status": "retrying"})])
        self.assertEqual(dispatcher.retries, [(42, "b-1", "Gaia retry 2 of block b-1 (requested)")])

    def test_a_block_no_longer_retry_due_or_of_another_agent_is_not_retried(self):
        """A repeated or late request (the block is retrying, resolved or escalated) moves nothing."""
        for block in (due(status="retrying"), due(status="escalated"), due(agent_id="ag-2")):
            gaia = FakeGaia([block])
            r, dispatcher = retrier(gaia)
            self.assertFalse(r.retry("b-1", 1, "requested"))
            self.assertEqual((gaia.patches, dispatcher.retries), ([], []))

    def test_an_unreadable_block_is_not_retried(self):
        gaia = FakeGaia([])
        r, dispatcher = retrier(gaia)
        self.assertFalse(r.retry("b-1", 1, "requested"))
        self.assertEqual((gaia.patches, dispatcher.retries), ([], []))

    def test_a_block_whose_issue_runs_already_goes_back_to_retry_due(self):
        """The run already queued or running is not the retry: the block is not left retrying with nothing on it."""
        gaia = FakeGaia()
        r, _ = retrier(gaia, queued=False)
        self.assertFalse(r.retry("b-1", 1, "requested"))
        self.assertEqual([a["status"] for _, _, a in gaia.patches], ["retrying", "retry_due"])

    def test_an_issue_no_longer_with_the_agent_is_not_retried(self):
        gaia = FakeGaia()
        r, dispatcher = retrier(gaia, {"i-1": {"number": 42, "assignee": "someone-else"}})
        self.assertFalse(r.retry("b-1", 1, "requested"))
        self.assertEqual((gaia.patches, dispatcher.retries), ([], []))

    def test_a_failed_move_queues_nothing(self):
        r, dispatcher = retrier(FakeGaia(fail_patch=RuntimeError("gaia down")))
        self.assertFalse(r.retry("b-1", 1, "requested"))
        self.assertEqual(dispatcher.retries, [])

    def test_an_unreadable_issue_is_not_retried(self):
        gaia = FakeGaia()
        r, dispatcher = retrier(gaia, {})
        self.assertFalse(r.retry("b-1", 1, "requested"))
        self.assertEqual((gaia.patches, dispatcher.retries), ([], []))

    def test_catch_up_retries_the_agents_retry_due_blocks(self):
        gaia = FakeGaia([due("b-1", "i-1", 1), due("b-2", "i-2", 3), due("b-3", "i-1", 0, status="open")])
        r, dispatcher = retrier(gaia, {"i-1": {"number": 42, "assignee": AGENT_USER},
                                       "i-2": {"number": 43, "assignee": AGENT_USER}})
        self.assertEqual(r.run_catch_up(), 2)
        self.assertEqual(gaia.queries, [("agentblock", "((Agentblock.agentId : ag-1) AND "
                                                       "(Agentblock.status : retry_due))")])
        self.assertEqual([(n, b) for n, b, _ in dispatcher.retries], [(42, "b-1"), (43, "b-2")])
        self.assertIn("catch-up", dispatcher.retries[0][2])

    def test_a_bad_row_does_not_stop_the_catch_up(self):
        gaia = FakeGaia([due("b-1", "i-1", "x"), due("b-2", "i-1", 2)])
        r, dispatcher = retrier(gaia)
        self.assertEqual(r.run_catch_up(), 1)
        self.assertEqual([b for _, b, _ in dispatcher.retries], ["b-2"])

    def test_the_thread_takes_requests_and_catch_ups_in_order(self):
        gaia = FakeGaia([due("b-1"), due("b-9")])
        r, dispatcher = retrier(gaia)
        r.start()
        r.request({"blockId": "b-1", "issueId": "i-1", "agentId": "ag-1", "attempt": 1})
        r.catch_up()
        r.stop()
        r._thread.join(5)
        self.assertFalse(r._thread.is_alive())
        self.assertEqual([b for _, b, _ in dispatcher.retries], ["b-1", "b-9"])


if __name__ == "__main__":
    unittest.main()
