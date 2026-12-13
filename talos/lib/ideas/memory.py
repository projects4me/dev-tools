"""The agent-memory block: what Nestor keeps about an idea across sessions, and where Talos stores it.

Nestor ends every reply with one fenced block

    ```agent-memory
    {"state": {"status": "...", "decisions": [...], "rejected": [{"option": "...", "why": "..."}], "open": [...]},
     "lessons": [{"kind": "preference", "text": "..."}]}
    ```

Talos removes it from the reply (always), validates it (`parse`, strictly: the limits are the role prompt's), and,
when memory writes are on, replaces the idea's working state and adds the lessons as candidates through gaia-mcp's
agent tools (`MemoryStore`). The block is data: nothing in it is run.
"""

import json
import re

from ..config import log

BLOCK = re.compile(r"```agent-memory[ \t]*\r?\n(.*?)\r?\n[ \t]*```", re.S)
STATUS_CHARS = 500
LIST_LIMITS = {"decisions": 15, "open": 10}
REJECTED_LIMIT = 15
ITEM_CHARS = 300
STATE_CHARS = 8000          # also gaia-mcp's STATE_MAX (keep in step)
MAX_LESSONS = 3
LESSON_KINDS = ("preference", "practice", "mistake")
SUBJECT = "idea"
LESSONS_CHARS = 12000       # the active lessons a fresh session is given, highest weight first


def extract(reply):
    """(reply text without the memory block(s), raw JSON of the last block or None)."""
    blocks = list(BLOCK.finditer(reply or ""))
    if not blocks:
        return (reply or "").strip(), None
    return BLOCK.sub("", reply).strip(), blocks[-1].group(1)


def _texts(value, name, limit, errors):
    if not isinstance(value, list) or not all(isinstance(t, str) and t.strip() for t in value):
        errors.append(f"state.{name}: a list of non-empty texts")
        return []
    if len(value) > limit:
        errors.append(f"state.{name}: at most {limit} items")
    if any(len(t) > ITEM_CHARS for t in value):
        errors.append(f"state.{name}: each item at most {ITEM_CHARS} characters")
    return [t.strip() for t in value]


def parse(raw):
    """{"state": {...}, "lessons": [...]} normalised, or raise ValueError listing every problem."""
    try:
        block = json.loads(raw)
    except ValueError as e:
        raise ValueError(f"not valid JSON ({e})")
    if not isinstance(block, dict) or not isinstance(block.get("state"), dict):
        raise ValueError("the block must be a JSON object with a state object")
    errors, state = [], block["state"]
    status = state.get("status")
    if not isinstance(status, str) or not status.strip():
        errors.append("state.status: required text")
        status = ""
    elif len(status.strip()) > STATUS_CHARS:
        errors.append(f"state.status: at most {STATUS_CHARS} characters")
    out = {"status": status.strip()}
    for name, limit in LIST_LIMITS.items():
        out[name] = _texts(state.get(name, []), name, limit, errors)
    rejected = state.get("rejected", [])
    out["rejected"] = []
    if not isinstance(rejected, list) or not all(isinstance(r, dict) for r in rejected):
        errors.append("state.rejected: a list of {option, why}")
    else:
        if len(rejected) > REJECTED_LIMIT:
            errors.append(f"state.rejected: at most {REJECTED_LIMIT} items")
        for r in rejected:
            option, why = r.get("option"), r.get("why")
            if not all(isinstance(t, str) and t.strip() and len(t) <= ITEM_CHARS for t in (option, why)):
                errors.append(f"state.rejected: option and why are required texts of at most {ITEM_CHARS} characters")
                break
            out["rejected"].append({"option": option.strip(), "why": why.strip()})
    if not errors and len(json.dumps(out, ensure_ascii=False)) > STATE_CHARS:
        errors.append(f"state: at most {STATE_CHARS} characters in all")
    lessons = block.get("lessons", [])
    clean = []
    if not isinstance(lessons, list):
        errors.append("lessons: a list")
    else:
        if len(lessons) > MAX_LESSONS:
            errors.append(f"lessons: at most {MAX_LESSONS} a turn")
        for n, lesson in enumerate(lessons, 1):
            text = lesson.get("text") if isinstance(lesson, dict) else None
            if (not isinstance(lesson, dict) or lesson.get("kind") not in LESSON_KINDS or not isinstance(text, str)
                    or not text.strip() or len(text) > ITEM_CHARS):
                errors.append(f"lessons[{n}]: kind ({', '.join(LESSON_KINDS)}) and text (at most {ITEM_CHARS} "
                              "characters) are required")
                continue
            clean.append({"kind": lesson["kind"], "text": text.strip()})
    if errors:
        raise ValueError("; ".join(errors))
    return {"state": out, "lessons": clean}


def check(raw):
    """(parsed block, None) or (None, the problems)."""
    try:
        return parse(raw), None
    except ValueError as e:
        return None, str(e)


class MemoryStore:
    """Writes a parsed block to Gaia as the agent: the working state (replaced, with the version read) and the
    lessons (candidates with the idea as evidence). `tool(name, args)` is a gaia-mcp tool call (Tracker.tool)."""

    def __init__(self, tool, agent_id, name="agent"):
        self.tool, self.agent_id, self.name = tool, str(agent_id), name

    def _subject(self, idea_id):
        return {"agent": self.agent_id, "subject_type": SUBJECT, "subject_id": str(idea_id)}

    def state(self, idea_id):
        """The idea's stored working state (a dict), or None when there is none or Gaia can't be asked."""
        try:
            current = self.tool("get_agent_state", self._subject(idea_id))
        except Exception as e:
            log(f"idea #{idea_id}: agent state not read: {e}", self.name)
            return None
        return current.get("state") if current.get("exists") and isinstance(current.get("state"), dict) else None

    def lessons(self):
        """The agent's active lessons as one instruction per line, highest weight first, at most LESSONS_CHARS
        characters (the rest are left out). "" when there are none or Gaia can't be asked."""
        try:
            rows = self.tool("list_agent_lessons", {"agent": self.agent_id, "status": "active"})["lessons"]
        except Exception as e:
            log(f"lessons not read: {e}", self.name)
            return ""
        lines, used = [], 0
        for row in rows:
            text = " ".join(str(row.get("text") or "").split())
            if not text:
                continue
            if used + len(text) + 3 > LESSONS_CHARS:
                continue   # too long for what is left; a shorter, lower-weight lesson may still fit
            lines.append(f"- {text}")
            used += len(text) + 3
        return "\n".join(lines)

    def write(self, idea_id, block, session_id=None):
        """Store the block. Never raises: a failed write is logged and the reply goes out regardless. Returns
        whether the state was written."""
        written = False
        try:
            self._put_state(idea_id, block["state"], session_id)
            written = True
        except Exception as e:
            log(f"idea #{idea_id}: agent state not written: {e}", self.name)
        for lesson in block["lessons"]:
            try:
                self.tool("add_agent_lesson", dict(self._subject(idea_id), kind=lesson["kind"], text=lesson["text"]))
            except Exception as e:
                log(f"idea #{idea_id}: lesson not written: {e}", self.name)
        return written

    def _put_state(self, idea_id, state, session_id):
        args = dict(self._subject(idea_id), state=json.dumps(state, ensure_ascii=False))
        if session_id:
            args["session_id"] = session_id
        for attempt in (1, 2):
            current = self.tool("get_agent_state", self._subject(idea_id))
            version = current.get("version") if current.get("exists") else None
            try:
                self.tool("put_agent_state", dict(args, **({} if version is None else {"version": version})))
                return
            except Exception as e:
                # gaia-mcp words both a stale version and a state that appeared meanwhile as "Version conflict"
                if attempt == 2 or "Version conflict" not in str(e):
                    raise
