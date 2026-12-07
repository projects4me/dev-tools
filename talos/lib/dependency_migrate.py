"""One-off migration: the "Depends on" lines of open issues become Gaia blocks links.

Talos stops reading dependencies from description text (adt-5456); until then these issues are gated by the text alone.
`plan` reads (never writes) and sorts every referenced issue into a link to create, a link that already exists or a
reference that can't be linked; `apply` creates the links. Uses parse_dependencies one last time."""

import re
from dataclasses import dataclass, field

from .config import TalosError
from .dependency_gate import parse_dependencies
from .tracker import LinkRefused
from .workspace_gc import FINISHED   # statuses of issues that need no gate (compared as _status_key gives them)


def _status_key(status):
    """The status name as bugs.py reads it: "Won't fix", "wont_fix" and "wontfix" are one status."""
    return re.sub(r"[\s'_]+", "", str(status or "").strip().lower())


@dataclass
class Plan:
    rows: list = field(default_factory=list)          # {"issue", "project", "blockers": [numbers to link]}
    skipped: list = field(default_factory=list)       # {"issue", "reference", "reason"}: never linked
    existing: int = 0                                 # references that already have a blocks link


def plan(tracker):
    """What the migration would link, from the tracker's open issues, their blocks links and the referenced issues."""
    result = Plan()
    linked = tracker.blocks_links()                   # {target number: {source numbers}}
    found = {}                                        # reference -> exists, asked once
    for issue in sorted(tracker.open_issues(), key=lambda i: i["number"]):
        if _status_key(issue.get("status")) in FINISHED:
            continue
        number, missing = issue["number"], []
        for ref in parse_dependencies(issue.get("description")):
            if ref == number:
                result.skipped.append({"issue": number, "reference": ref, "reason": "it names the issue itself"})
                continue
            if ref in linked.get(number, ()):
                result.existing += 1
                continue
            if ref not in found:
                found[ref] = tracker.issue_exists(ref)
            if not found[ref]:
                result.skipped.append({"issue": number, "reference": ref, "reason": "not found or not visible"})
                continue
            missing.append(ref)
        if missing:
            result.rows.append({"issue": number, "project": issue.get("project"), "blockers": missing})
    return result


def apply(tracker, result):
    """Create the planned links (the blocker blocks the issue). Returns (created count, [{"issue", "reference",
    "reason"}] Gaia refused); a refusal is reported, not retried. Gaia unreachable raises TalosError and stops."""
    created, refused = 0, []
    for row in result.rows:
        for ref in row["blockers"]:
            try:
                tracker.link_issues(ref, row["issue"], "blocks")
                created += 1
            except LinkRefused as e:
                refused.append({"issue": row["issue"], "reference": ref, "reason": str(e)})
            except TalosError as e:        # a reference vanished or Gaia went away: stop, keep what was written
                refused.append({"issue": row["issue"], "reference": ref, "reason": f"stopped: {e}"})
                return created, refused
    return created, refused


def report(result, refused=None, created=None):
    """The text for the reviewer: one row per issue with its proposed links, then what can't be linked."""
    lines = [f"{len(result.rows)} issue(s) with links to create, {sum(len(r['blockers']) for r in result.rows)} link(s); "
             f"{result.existing} reference(s) already linked"]
    for row in result.rows:
        blockers = ", ".join(f"#{n}" for n in row["blockers"])
        lines.append(f"  #{row['issue']} ({row['project'] or '?'}) is blocked by {blockers}")
    if result.skipped:
        lines.append("Not linked:")
        lines.extend(f"  #{s['issue']} names #{s['reference']}: {s['reason']}" for s in result.skipped)
    if created is not None:
        lines.append(f"Created {created} link(s).")
    if refused:
        lines.append("Gaia refused (not retried):")
        lines.extend(f"  #{r['reference']} blocks #{r['issue']}: {r['reason']}" for r in refused)
    return "\n".join(lines)
