"""What a fresh Nestor session is told about an idea: the plans created from it and the conversation since the
latest of them, instead of the whole thread (the rest stays readable through gaia_get_idea)."""

from .memory import STATE_CHARS
from .plan import DECISION_CHARS, MAX_DECISIONS

HISTORY = 20                 # most earlier messages a fresh session is given (since the latest created plan)
MESSAGE_CHARS = 1500         # each of those messages is cut to this
SUMMARY_CHARS = 300          # a created plan's summary, in its line
SUBJECT_CHARS = 120          # each issue subject, in its plan's line


def fresh_context(before, plans, resolve, state=None):
    """The text a fresh session gets before the engineer's new messages (contract section 4, parts 4 to 8).
    `before` is the thread up to them, `plans` the idea's plans, `resolve(body)` a message body with its image
    references made readable, `state` the idea's stored working state (or None)."""
    created = sorted((p for p in plans if p.get("status") == "created"), key=lambda p: p.get("version") or 0)
    earlier, anchored, cut = history_since(before, created)
    proposed = latest_proposed(plans, created)
    if not (earlier or created or state or proposed):
        return ""                                             # a new idea's first turn
    text = "This is a fresh session on this idea; your previous one was closed or is gone.\n\n"
    if state:
        text += state_text(state)
    if created:
        text += ("Plans created from this idea so far (their issues exist in Gaia):\n"
                 + "\n".join(plan_line(p) for p in created) + "\n\n")
    if proposed:
        text += ("The plan you proposed last, not yet created:\n" + proposed_line(proposed) + "\n\n")
    if earlier:
        who = {"user": "Engineer", "agent": "You"}
        lines = [f"{who[m['role']]}: {resolve(m['body'])[:MESSAGE_CHARS]}" for m in earlier]
        since = f", from the request that led to plan v{created[-1]['version']}" if anchored else ""
        text += f"Earlier in this conversation{since}:\n\n" + "\n\n".join(lines) + "\n\n"
    if cut:
        text += "Anything older is in the idea's thread (gaia_get_idea); read it only if you need it.\n\n"
    return text


def state_text(state):
    """Your working state on this idea (what you stored with your last reply) as four short lists: status,
    decisions, rejected options and what is open. "" when it is empty."""
    lines = []
    if str(state.get("status") or "").strip():
        lines.append(f"Status: {str(state['status']).strip()}")
    lines += [f"Decision: {t}" for t in state.get("decisions") or [] if isinstance(t, str)]
    rejected = [r for r in state.get("rejected") or [] if isinstance(r, dict)]
    lines += [f"Rejected: {r.get('option') or '?'} ({r.get('why') or 'no reason given'})" for r in rejected]
    lines += [f"Open: {t}" for t in state.get("open") or [] if isinstance(t, str)]
    body = "\n".join(lines)[:STATE_CHARS]
    return f"Your working state on this idea (you stored it with your last reply):\n{body}\n\n" if lines else ""


def latest_proposed(plans, created):
    """The newest plan still proposed (not created, approved or failed) and newer than the last created plan."""
    after = created[-1].get("version") or 0 if created else 0
    proposed = [p for p in plans if p.get("status") == "proposed" and (p.get("version") or 0) > after]
    return max(proposed, key=lambda p: p.get("version") or 0, default=None)


def proposed_line(plan):
    """A proposed plan: version, summary and its issue subjects."""
    body = plan.get("body") if isinstance(plan.get("body"), dict) else {}
    summary = body.get("summary") if isinstance(body.get("summary"), str) else ""
    subjects = "; ".join(str(i.get("subject"))[:SUBJECT_CHARS] for i in body.get("issues") or []
                         if isinstance(i, dict) and i.get("subject"))
    return f"- Plan v{plan.get('version')}: {summary.strip()[:SUMMARY_CHARS]} Issues: {subjects}"


def history_since(before, created):
    """The engineer/agent messages a fresh session is given: from the engineer's request that led to the latest
    created plan (found by the agent message that proposed it), at most HISTORY. Returns (messages, anchored: the
    proposal was found, cut: older messages were left out)."""
    talk = [(i, m) for i, m in enumerate(before) if m["role"] in ("user", "agent")]
    total = len(talk)
    ids = {p["id"] for p in created}
    proposed = max((i for i, m in talk if m.get("plan_id") in ids), default=None)
    if proposed is not None:
        asks = [i for i, m in talk if i < proposed and m["role"] == "user"]
        start = asks[-1] if asks else proposed
        talk = [(i, m) for i, m in talk if i >= start]
    kept = [m for _, m in talk][-HISTORY:]
    return kept, proposed is not None, len(kept) < total


def plan_line(plan):
    """One line for a created plan: version, summary and the issues it created (reference and subject)."""
    body = plan.get("body") if isinstance(plan.get("body"), dict) else {}
    subjects = {i.get("key"): i.get("subject") for i in body.get("issues") or [] if isinstance(i, dict)}
    def issue(i):
        subject = str(subjects.get(i.get("key")) or i.get("key"))[:SUBJECT_CHARS]
        return f"{i.get('project_code') or '?'}-{i.get('number')} {subject}"
    made = "; ".join(issue(i) for i in plan.get("issues") or [])
    summary = body.get("summary") if isinstance(body.get("summary"), str) else ""
    decisions = body.get("decisions") if isinstance(body.get("decisions"), list) else []
    decided = "; ".join(d.strip()[:DECISION_CHARS] for d in decisions[:MAX_DECISIONS] if isinstance(d, str) and d.strip())
    decided = f" Decisions: {decided}" if decided else ""
    return f"- Plan v{plan.get('version')}: {summary.strip()[:SUMMARY_CHARS]}{decided} Issues: {made}"
