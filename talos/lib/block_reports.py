"""Reporting what happened to Gaia (Agent runtime AR-006): a run that ends blocked becomes an `agentblock`, and every
hand-off to a person an `agentevent` of kind `handed_off`, both posted as Talos' service client (the runtime Gaia
knows). Gaia classifies the block and computes its signature from the reason and the log tail.

Reporting is best effort: a failure is logged and never fails or delays the run, and the comments stay as they are.

Gaia answers a block report with the class it gave the block (Agent runtime D-002). A contention or service_down block
is Gaia's to retry (D-004, `RETRIED_CLASSES`): the dispatcher leaves its issue with the agent and Gaia asks for the
retry with agent.retry.requested (block_retries.py)."""

import re
from collections import namedtuple

from .config import log

TAIL_BYTES = 8 * 1024          # Gaia's DETAIL_MAX_BYTES (agentblockBehavior)
READ_BYTES = 64 * 1024         # how much of the end of a run log is read to cut the tail from

RETRIED_CLASSES = ("contention", "service_down")    # Gaia times these blocks' retries (Agent runtime D-004)

STEPS = ("implement", "ci_fix", "conflict_fix", "review_fix", "other")          # Gaia's agentblock step values

_MASKS = (
    (re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,}|xox[abprs]-[A-Za-z0-9-]{10,})"),
     "***"),
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 ***"),
    (re.compile(r"(?i)\b([A-Za-z0-9_]*(?:token|secret|password|passwd|api_?key|client_secret)[A-Za-z0-9_]*)(\\?\"?\s*[=:]\s*\\?\"?)[^\s\"',;&\\]+"),
     r"\1\2***"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S), "***"),
    (re.compile(r"(?i)(https?://[^/\s:@]+:)[^@\s/]+@"), r"\1***@"),
)


def mask(text):
    """The text with tokens, passwords and secret-looking assignments replaced by ***."""
    for pattern, replacement in _MASKS:
        text = pattern.sub(replacement, text)
    return text


def refused_commands(result):
    """The commands a run's permission mode refused, from the result's `permission_denials` (Claude Code lists each
    refused tool call with its tool name and input): "Bash: git push" or just the tool's name. Without duplicates."""
    denials = (result or {}).get("permission_denials")
    found = []
    for denial in denials if isinstance(denials, list) else []:
        if not isinstance(denial, dict):
            continue
        tool = str(denial.get("tool_name") or "tool")
        data = denial.get("tool_input")
        command = data.get("command") if isinstance(data, dict) else None
        text = f"{tool}: {mask(' '.join(str(command).split()))[:200]}" if command else tool
        if text not in found:
            found.append(text)
    return found


def refusal_reason(commands):
    """The block reason for refused commands: a broken block, naming them."""
    return "broken: permission refused for " + "; ".join(commands)


def log_tail(path, limit=TAIL_BYTES):
    """The last `limit` bytes of a run log, secrets masked ("" when there is no log or it can't be read)."""
    if not path:
        return ""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - READ_BYTES))
            raw = f.read()
    except OSError:
        return ""
    text = mask(raw.decode("utf-8", errors="replace"))
    return text.encode("utf-8")[-limit:].decode("utf-8", errors="ignore").lstrip("\n")


class ReportedBlock(namedtuple("ReportedBlock", "id block_class")):
    """A block Gaia took: its id and the class Gaia gave it ("" when the answer carried none)."""

    @property
    def retried_by_gaia(self):
        """Whether Gaia retries the block on time (and escalates it), so Talos must not hand it off."""
        return self.block_class in RETRIED_CLASSES


class Reporter:
    """Posts blocks and hand-offs to Gaia. `client()` returns the gaia-mcp client signed in as Talos' service client."""

    def __init__(self, client, name="talos"):
        self._client, self.name = client, name

    def _post(self, module, attributes):
        """The row Gaia created (or the open block a repeat was merged into), or None."""
        client = self._client()
        payload = client.request("POST", module, body={"data": {"type": module, "attributes": attributes}})
        rows = client.flatten(payload)
        return rows[0] if rows and rows[0].get("id") else None

    def block(self, issue, agent_id, step, reason, log_text=""):
        """Report a blocked run; returns the ReportedBlock, or None when it could not be reported."""
        if not agent_id or not issue.get("id"):
            return None
        attributes = {"issueId": str(issue["id"]), "agentId": str(agent_id),
                      "step": step if step in STEPS else "other",
                      "reason": str(reason or "agent_blocked"), "detail": log_text or str(reason or "agent_blocked")}
        try:
            row = self._post("agentblock", attributes)
            block = ReportedBlock(str(row["id"]), str(row.get("class") or "")) if row else None
            log(f"#{issue.get('number')} block reported to Gaia ({attributes['reason']}"
                + (f", class {block.block_class}" if block and block.block_class else "") + ")", self.name)
            return block
        except Exception as e:          # noqa: BLE001  (never fails the run)
            log(f"#{issue.get('number')} block not reported to Gaia: {e}", self.name)
            return None

    def handed_off(self, issue, agent_id, block_id=None):
        """Report a hand-off to a person; returns True when Gaia took it."""
        if not agent_id or not issue.get("id"):
            return False
        attributes = {"issueId": str(issue["id"]), "agentId": str(agent_id), "kind": "handed_off"}
        if block_id:
            attributes["blockId"] = str(block_id)
        try:
            self._post("agentevent", attributes)
            return True
        except Exception as e:          # noqa: BLE001  (never fails the run)
            log(f"#{issue.get('number')} hand-off not reported to Gaia: {e}", self.name)
            return False
