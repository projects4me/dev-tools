"""Gaia's retries of reported blocks (Agent runtime AR-004, D-004): Gaia times when a contention or service_down block
is retried and publishes `agent.retry.requested` {blockId, issueId, agentId, attempt} (hermes ah-5884). Talos obeys
it: the block moves to `retrying` and the issue is re-dispatched to the same agent, on its existing branch and
session, as an assignment would be. The run's outcome is reported as usual (block_reports.py): a new block on it is
the retry failing, a hand-on resolves the block.

Hermes keeps no history, so on each (re)connect the blocks Gaia left `retry_due` for the agent are read and retried
too. The work runs on its own thread: the listener thread must not wait on Gaia."""

import queue
import threading

from .config import TalosError, log

EVENT = "agent.retry.requested"
RETRY_DUE, RETRYING = "retry_due", "retrying"
_CATCH_UP, _STOP = object(), object()


def request_of(envelope):
    """The retry an agent.retry.requested envelope asks for ({blockId, issueId, agentId, attempt}, from its meta), or
    None for any other envelope or one without a block, issue or agent."""
    if not isinstance(envelope, dict) or envelope.get("eventName") != EVENT:
        return None
    meta = envelope.get("meta") or {}
    retry = {key: str(meta.get(key) or "") for key in ("blockId", "issueId", "agentId")}
    if not all(retry.values()):
        return None
    try:
        retry["attempt"] = int(meta.get("attempt") or 0)
    except (TypeError, ValueError):
        retry["attempt"] = 0
    return retry


class Retrier:
    """One agent's retries: `client()` is the gaia-mcp client signed in as Talos' service client (it reads and moves the
    blocks), `tracker` the agent's own (it reads the issue), `dispatcher` the agent's (it runs the issue)."""

    def __init__(self, agent, tracker, dispatcher, client):
        self.agent, self.tracker, self.dispatcher, self._client = agent, tracker, dispatcher, client
        self.agent_id = str(agent.gaia_agent_id or "")
        self._queue = queue.Queue()
        self._thread = None

    def start(self):
        self._thread = threading.Thread(target=self._loop, name=f"retries-{self.agent.name}", daemon=True)
        self._thread.start()

    def stop(self):
        """The thread ends once what was queued before is done."""
        self._queue.put(_STOP)

    def request(self, retry):
        """agent.retry.requested for this agent (request_of)."""
        self._queue.put(retry)

    def catch_up(self):
        """(Re)connected: retry the blocks Gaia set retry_due while the socket was down."""
        self._queue.put(_CATCH_UP)

    def _loop(self):
        while True:
            item = self._queue.get()
            if item is _STOP:
                return
            try:
                if item is _CATCH_UP:
                    self.run_catch_up()
                else:
                    self.retry(item["blockId"], item["attempt"], "requested")
            except Exception as e:      # noqa: BLE001  (one bad request never stops the retries)
                log(f"block retry failed: {e}", self.agent.name)

    def run_catch_up(self):
        """Retry every block of this agent that Gaia left retry_due; returns how many were queued."""
        rows = self._client().find("agentblock", f"((Agentblock.agentId : {self.agent_id}) AND "
                                                 f"(Agentblock.status : {RETRY_DUE}))", limit=-1)
        queued = 0
        for row in rows:
            try:
                queued += self.retry(str(row.get("id") or ""), int(row.get("retryCount") or 0), "catch-up", row)
            except Exception as e:      # noqa: BLE001  (one bad row never stops the others)
                log(f"block {row.get('id')} not retried on catch-up: {e}", self.agent.name)
        return queued

    def retry(self, block_id, attempt, source, block=None):
        """Move the block to retrying and queue its issue; False (logged) when the block is no longer this agent's
        retry_due one (a repeated or late request), its issue is no longer the agent's, or Gaia failed. A failed move
        queues nothing: the block stays retry_due and the next catch-up takes it. `block` is the row when the caller
        has just read it (catch-up); otherwise it is read here."""
        if not block_id:
            return False
        try:
            block = block or _attributes(self._client().request("GET", f"agentblock/{block_id}"))
        except Exception as e:          # noqa: BLE001  (gaia-mcp raises its own errors)
            log(f"block {block_id} unreadable, not retried ({e})", self.agent.name)
            return False
        if block.get("status") != RETRY_DUE or str(block.get("agentId") or "") != self.agent_id:
            log(f"block {block_id} not retried: it is {block.get('status')}, of agent {block.get('agentId')}",
                self.agent.name)
            return False
        issue_id = str(block.get("issueId") or "")
        try:
            issue = self.tracker.issue_by_id(issue_id)
        except TalosError as e:
            log(f"block {block_id}: issue {issue_id} unreadable, not retried ({e})", self.agent.name)
            return False
        number = issue["number"]
        if str(issue.get("assignee") or "") != str(self.dispatcher.user_id):
            log(f"#{number} block {block_id} not retried: the issue is no longer assigned to the agent",
                self.agent.name)
            return False
        if not self._move(block_id, RETRYING, number):
            return False
        if self.dispatcher.retry_block(number, block_id, f"Gaia retry {attempt} of block {block_id} ({source})"):
            return True
        self._move(block_id, RETRY_DUE, number)     # a run already queued or running is not the retry: try later
        return False

    def _move(self, block_id, status, number):
        try:
            self._client().request("PATCH", f"agentblock/{block_id}", body={"data": {
                "type": "agentblock", "id": block_id, "attributes": {"status": status}}})
        except Exception as e:          # noqa: BLE001  (gaia-mcp raises its own errors)
            log(f"#{number} block {block_id} not moved to {status} ({e})", self.agent.name)
            return False
        return True


def _attributes(payload):
    """A JSON:API single-record answer as one flat row (id and attributes)."""
    data = (payload or {}).get("data") or {}
    return {"id": data.get("id"), **(data.get("attributes") or {})}
