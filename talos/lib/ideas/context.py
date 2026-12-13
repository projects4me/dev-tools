"""What a fresh Nestor session is told about an idea: the plans created from it and the conversation since the
latest of them, instead of the whole thread (the rest stays readable through gaia_get_idea)."""

from .plan import DECISION_CHARS, MAX_DECISIONS

HISTORY = 20                 # most earlier messages a fresh session is given (since the latest created plan)
MESSAGE_CHARS = 1500         # each of those messages is cut to this
SUMMARY_CHARS = 300          # a created plan's summary, in its line
SUBJECT_CHARS = 120          # each issue subject, in its plan's line


def fresh_context(before, plans, resolve):
    """The text a fresh session gets before the engineer's new messages. `before` is the thread up to them, `plans`
    the idea's plans, `resolve(body)` a message body with its image references made readable."""
    created = sorted((p for p in plans if p.get("status") == "created"), key=lambda p: p.get("version") or 0)
    earlier, anchored, cut = history_since(before, created)
    if not (earlier or created):
        return ""                                             # a new idea's first turn
    text = "This is a fresh session on this idea; your previous one was closed or is gone.\n\n"
    if created:
        text += ("Plans created from this idea so far (their issues exist in Gaia):\n"
                 + "\n".join(plan_line(p) for p in created) + "\n\n")
    if earlier:
        who = {"user": "Engineer", "agent": "You"}
        lines = [f"{who[m['role']]}: {resolve(m['body'])[:MESSAGE_CHARS]}" for m in earlier]
        since = f", from the request that led to plan v{created[-1]['version']}" if anchored else ""
        text += f"Earlier in this conversation{since}:\n\n" + "\n\n".join(lines) + "\n\n"
    if cut:
        text += "Anything older is in the idea's thread (gaia_get_idea); read it only if you need it.\n\n"
    return text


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
