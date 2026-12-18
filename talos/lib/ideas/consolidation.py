"""Lesson consolidation (agent-memory contract section 5): when an agent's candidate lessons pile up, a separate run of
the same agent, with no subject and no tools, rewrites its lessons into one new active set.

After a memory write, `Consolidator.after_write` reads the agent's active and candidate lessons. When there are 10 or
more candidates, or their text with the active ones' is over 16,000 characters, the agent is given every one of them
(with its evidence count) and answers with one fenced block

    ```lesson-set
    {"lessons": [{"keep": "<id>"},
                 {"kind": "practice", "text": "...", "merges": ["<id>", "<id>"]}]}
    ```

each item either an existing lesson kept, or a new text with the lessons it merges (their evidence becomes its
evidence, so nothing is learned without evidence). `parse` checks the block strictly against the input; an invalid
block or a failed run changes nothing, and the candidates wait for the next trigger (after a failure, until
`RETRY_CANDIDATES` more have come, so a model that keeps failing does not cost a run per turn). The lessons are read
again before writing; when one changed during the run (an engineer's edit wins), nothing is written. `apply` then writes
it through
gaia-mcp: kept lessons become active with weight +1; a merge becomes active with its sources' weights summed, +1 for
this consolidation (weight counts the consolidations that kept a lesson or merged others into it); merged lessons are
retired with mergedInto; lessons left out of the new set are retired. Working state is never touched.
"""

import json
import re
import uuid
from datetime import datetime

from .. import runs as run_log
from ..config import log
from .memory import ITEM_CHARS, LESSON_KINDS, LESSONS_CHARS

BLOCK = re.compile(r"```lesson-set[ \t]*\r?\n(.*?)\r?\n[ \t]*```", re.S)
MIN_CANDIDATES = 10
MAX_INPUT_CHARS = 16000
RETRY_CANDIDATES = 5         # after a failed consolidation, how many more candidates before the next try
SUBJECT = "lessons"          # the run log's subject: a consolidation has no idea or issue
EVIDENCE_TYPES = ("idea", "issue")   # the subjects add_agent_lesson takes as evidence

SYSTEM = f"""You are consolidating your own lessons: the standing instructions you load into every fresh session. \
This run has no subject and no tools; answer only from the lessons given.

Each lesson has an id, a kind (preference: the engineer's standing wish; practice: what works; mistake: what not to \
repeat), a status (active: loaded today; candidate: proposed in a recent turn), a weight (how often earlier \
consolidations kept it) and an evidence count (how many ideas or issues it came from).

Write the new active set:
- Keep a lesson that still holds and says something no other does: {{"keep": "<id>"}}.
- Merge lessons that say the same thing or overlap into one new text: {{"kind": "...", "text": "...", "merges": \
["<id>", ...]}}. The new text says only what the merged lessons say; never add anything they don't.
- Leave out a candidate seen once that is too specific to one subject, and an active lesson a newer one contradicts \
or replaces. Left-out lessons are retired.
- Prefer lessons with more evidence and weight; an active lesson the engineer wrote or corrected wins over a \
candidate that disagrees with it.
- Each text is one instruction to yourself, at most {ITEM_CHARS} characters. Use each id at most once. The texts of \
the new set (kept and new) are at most {LESSONS_CHARS} characters in all.

Reply with only this block:

```lesson-set
{{"lessons": [{{"keep": "<id>"}}, {{"kind": "practice", "text": "...", "merges": ["<id>", "<id>"]}}]}}
```"""


def _chars(rows):
    return sum(len(str(r.get("text") or "")) for r in rows)


def due(rows):
    """Whether the agent's active and candidate lessons call for a consolidation."""
    candidates = [r for r in rows if r.get("status") == "candidate"]
    return bool(candidates) and (len(candidates) >= MIN_CANDIDATES or _chars(rows) > MAX_INPUT_CHARS)


def prompt(rows):
    """The run's input: every active and candidate lesson, as JSON lines."""
    lines = [json.dumps({"id": r["id"], "kind": r.get("kind"), "status": r.get("status"),
                         "weight": int(r.get("weight") or 0), "evidence": len(r.get("evidence") or []),
                         "text": r.get("text")}, ensure_ascii=False) for r in rows]
    return f"Your lessons ({len(rows)}), one JSON object per line:\n\n" + "\n".join(lines)


def _same(text):
    """A lesson text as add_agent_lesson compares it: case and spacing folded."""
    return " ".join(str(text or "").lower().split())


def _evidence(rows):
    """The union of the rows' evidence references add_agent_lesson can take, in order."""
    out = []
    for row in rows:
        for ref in row.get("evidence") or []:
            if isinstance(ref, dict) and ref.get("type") in EVIDENCE_TYPES and ref.get("id") and ref not in out:
                out.append({"type": ref["type"], "id": str(ref["id"])})
    return out


def parse(reply, rows):
    """The new active set from the run's reply, checked against its input `rows`: a list of {"keep": row} or
    {"kind", "text", "merges": [rows], "evidence": [refs]}. Raises ValueError listing every problem."""
    found = list(BLOCK.finditer(reply or ""))
    if not found:
        raise ValueError("no lesson-set block")
    try:
        block = json.loads(found[-1].group(1))
    except ValueError as e:
        raise ValueError(f"not valid JSON ({e})")
    items = block.get("lessons") if isinstance(block, dict) else None
    if not isinstance(items, list) or not items:
        raise ValueError("the block must be a JSON object with a non-empty lessons list")
    by_id, errors, used, out, chars = {r["id"]: r for r in rows}, [], set(), [], 0
    new_texts = set()

    def take(n, lesson_id):
        if not isinstance(lesson_id, str) or lesson_id not in by_id:
            errors.append(f"lessons[{n}]: {lesson_id!r} is not one of the given lessons")
            return None
        if lesson_id in used:
            errors.append(f"lessons[{n}]: {lesson_id} is used more than once")
        used.add(lesson_id)
        return by_id[lesson_id]

    for n, item in enumerate(items, 1):
        if isinstance(item, dict) and set(item) == {"keep"}:
            row = take(n, item["keep"])
            if row:
                out.append({"keep": row})
                chars += len(str(row.get("text") or ""))
            continue
        text = item.get("text") if isinstance(item, dict) else None
        merges = item.get("merges") if isinstance(item, dict) else None
        if (not isinstance(item, dict) or item.get("kind") not in LESSON_KINDS or not isinstance(text, str)
                or not text.strip() or len(text.strip()) > ITEM_CHARS or not isinstance(merges, list) or not merges):
            errors.append(f"lessons[{n}]: either {{keep}} or kind ({', '.join(LESSON_KINDS)}), text (at most "
                          f"{ITEM_CHARS} characters) and merges (the ids it replaces)")
            continue
        merged = [row for row in (take(n, i) for i in merges) if row]
        evidence = _evidence(merged)
        if merged and not evidence:
            errors.append(f"lessons[{n}]: the merged lessons have no evidence")
        # add_agent_lesson folds a text equal to a live lesson into that lesson: only a merged one may share it
        others = [r["id"] for r in rows if r not in merged and _same(r.get("text")) == _same(text)]
        if others or _same(text) in new_texts:
            errors.append(f"lessons[{n}]: its text repeats {', '.join(others) or 'another new lesson'}; keep that "
                          f"lesson instead")
        new_texts.add(_same(text))
        out.append({"kind": item["kind"], "text": text.strip(), "merges": merged, "evidence": evidence})
        chars += len(text.strip())
    if chars > LESSONS_CHARS:
        errors.append(f"the new set is {chars} characters; at most {LESSONS_CHARS}")
    if errors:
        raise ValueError("; ".join(errors))
    return out


def _unchanged(before, after):
    """Whether the lessons a run was given still read the same (no edit, retirement or new lesson since)."""
    key = lambda rows: sorted((str(r["id"]), r.get("status"), r.get("text"), int(r.get("weight") or 0))  # noqa: E731
                              for r in rows)
    return key(before) == key(after)


class Consolidator:
    """Runs and applies an agent's consolidation. `tool(name, args)` is a gaia-mcp tool call (Tracker.tool);
    `launcher` starts the agent's runs (stream.Launcher)."""

    def __init__(self, tool, agent_id, agent, launcher):
        self.tool, self.agent_id, self.agent, self.launcher = tool, str(agent_id), agent, launcher
        self.retry_at = 0        # after a failure: the candidate count the next try waits for

    def _lessons(self):
        return [r for status in ("active", "candidate") for r in
                self.tool("list_agent_lessons", {"agent": self.agent_id, "status": status})["lessons"]]

    def after_write(self, on_run=lambda run: None):
        """Consolidate when due. Never raises: a failure is logged and changes nothing. True if a set was applied."""
        try:
            rows = self._lessons()
        except Exception as e:
            log(f"lessons not read for consolidation: {e}", self.agent.name)
            return False
        candidates = sum(1 for r in rows if r.get("status") == "candidate")
        if not due(rows) or candidates < self.retry_at:
            return False
        try:
            reply = self._run(prompt(rows), on_run)
            new_set = parse(reply, rows)
            if not _unchanged(rows, self._lessons()):
                raise ValueError("the lessons changed during the run")
        except Exception as e:
            self.retry_at = candidates + RETRY_CANDIDATES
            log(f"lesson consolidation not applied, lessons unchanged: {e}", self.agent.name)
            return False
        self.retry_at = 0
        try:
            self.apply(new_set, rows)
        except Exception as e:
            self.retry_at = candidates + RETRY_CANDIDATES
            log(f"lesson consolidation stopped part-way: {e}", self.agent.name)
            return False
        log(f"lessons consolidated: {len(rows)} -> {len(new_set)} active", self.agent.name)
        return True

    def _run(self, text, on_run):
        """One bare run, recorded in talos.db's runs. The reply text; raises when the run failed."""
        model, session = self.agent.model_default, str(uuid.uuid4())
        started = datetime.now().astimezone()
        run_id = run_log.start(self.agent.name, SUBJECT, None, model, session, False, run_log.IDEA,
                               started.isoformat(timespec="seconds"), summary="Lesson consolidation")
        result, run = None, None
        try:
            run = self.launcher.start(text, model, SYSTEM, new_session_id=session,
                                      label=f"{self.agent.name}-lessons", bare=True)
            on_run(run)
            result = next((e for e in run if e["type"] == "result"), None)
        finally:
            ended = datetime.now().astimezone()
            outcome = "failed" if result is None else result.get("subtype") if result["is_error"] else "replied"
            log_path = getattr(run, "log_path", None)
            cost = (result or {}).get("cost")
            session = (result or {}).get("session_id") or session     # agy names its own sessions
            run_log.finish(run_id, ended.isoformat(timespec="seconds"), round((ended - started).total_seconds(), 1),
                           outcome, "Lesson consolidation", cost, cost,
                           self.launcher.engine.usage(session, started),
                           log_path.name if log_path else None, session_id=session)
        if result is None or result["is_error"]:
            raise RuntimeError(f"the run failed ({(result or {}).get('subtype') or 'no result'})")
        return result.get("text") or ""

    def _update(self, lesson_id, **attrs):
        self.tool("update_agent_lesson", dict(attrs, lesson=lesson_id))

    def apply(self, new_set, rows):
        """Write the checked set: new lessons first (so a failure there leaves the old set as it was), then the
        kept ones, then retire what was merged or left out."""
        taken, retire = set(), {}
        for item in (i for i in new_set if "merges" in i):
            ref, *more = item["evidence"]
            new_id = self.tool("add_agent_lesson", {"agent": self.agent_id, "kind": item["kind"], "text": item["text"],
                                                    "subject_type": ref["type"], "subject_id": ref["id"]})["id"]
            for ref in more:   # the same text again adds each further reference as evidence
                self.tool("add_agent_lesson", {"agent": self.agent_id, "kind": item["kind"], "text": item["text"],
                                               "subject_type": ref["type"], "subject_id": ref["id"]})
            weight = sum(int(r.get("weight") or 0) for r in item["merges"]) + 1
            self._update(new_id, status="active", weight=weight)
            taken.add(new_id)
            retire.update({r["id"]: new_id for r in item["merges"] if r["id"] != new_id})
        for row in (i["keep"] for i in new_set if "keep" in i):
            self._update(row["id"], status="active", weight=int(row.get("weight") or 0) + 1)
            taken.add(row["id"])
        for lesson_id, into in retire.items():
            if lesson_id not in taken:
                self._update(lesson_id, status="retired", merged_into=into)
        for row in rows:
            if row["id"] not in taken and row["id"] not in retire:
                self._update(row["id"], status="retired")
