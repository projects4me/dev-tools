"""`ai ship`: finish an issue in one call from a single JSON file.

The agent writes what only it knows (title, summary, decisions, the file list); this does the rest in a
fixed order: pre-flight → test gate → commit + push → PR → tracker notes with the PR link, time, in_review.

Each finished step is recorded in dev-tools/ai/state/ship-<repo>-<issue>.json, so after a failure (network,
GitHub, tracker) running the same command again resumes at the failed step instead of repeating or
refusing earlier ones. The record is removed when the hand-off is done.

ship.json:
{
  "title":      "feat(settings): ...",             commit subject and PR title (required)
  "body":       "commit body, plain text",         optional
  "files":      ["path", ...],                     exactly the files to commit (required)
  "what":       "markdown",                        PR "What" (required)
  "why":        "markdown",                        PR "Why" (required)
  "howTested":  "markdown",                        optional, added under the recorded test result
  "contract":   "markdown",                        optional, default "None"
  "migration":  "markdown",                        optional, default "None"
  "outOfScope": "markdown",                        optional
  "notes":      "<p>html</p>",                     tracker notes: decisions, deviations, follow-ups
  "timeNote":   "what the last stretch covered",   optional
  "sizeReason": "why this can't be split",         required over 15 hand-written files
  "noScreenshots": "why no route shows this"       prometheus .hbs/.scss changes without a recorded `ai look`
}
"""

import html
import json
from pathlib import Path

from . import cost, gaiabase, gaiapack, results, reviewrecord, sizecheck, uishots, workflow
from .common import (AiError, PROJECT_FOR_REPO, REPOS, STATE_DIR, announce_checkout, base_branch, config, git, ody,
                     require_matching_workspace, say, tracker_call)

SHORTCODE = {"A Gaia": "agaia", "A Prometheus": "aprom", "A Hermes": "ah", "A Ares": "aa", "A Dev Tool": "adt",
             "A Deltos": "ad", "A Mnemosyne": "am"}
REQUIRED = ("title", "files", "what", "why")


def gaia_dev_gate(repo):
    """Run the gaia-dev check set for a Gaia PR. A check failing the same way on the base is reported and returned
    (for the tracker notes); any other failure stops the ship; an unavailable check is reported."""
    checks = gaiapack.run_checks(repo)
    failing = {name: out for name, ok, out in checks if ok is False}
    on_base = set(gaiabase.known_failures(repo, failing))
    failed = []
    for name, ok, out in checks:
        if name in on_base:
            say(f"gaia-dev {name}: FAILED, the same on the base (known; not this branch's drift)")
            continue
        say(f"gaia-dev {name}: " + {True: "ok", False: "FAILED", None: "skipped (" + out + ")"}[ok])
        if ok is False:
            lines = [f"gaia-dev {name}", *out.splitlines()[-15:]]
            if hint := gaiapack.regenerate_hint(name):
                lines.append(hint)
            failed.append("\n".join(lines))
    if failed:
        raise AiError("\n".join(["gaia-dev checks failed; fix and re-run:", *failed]))
    return [name for name, _, _ in checks if name in on_base]


def known_checks_note(names):
    """Tracker note for gaia-dev checks that failed on the base as well, or ""."""
    if not names:
        return ""
    return ("<p><strong>gaia-dev</strong>: " + ", ".join(f"<code>{html.escape(n)}</code>" for n in names)
            + " failed on the base commit with the same output, so not this branch's drift (known; shipped anyway). "
            "Check <code>dev-tools/ai/ai doctor gaia</code> for a stale vendor volume.</p>")


def load_spec(path):
    spec = json.loads(Path(path).read_text(encoding="utf-8"))
    missing = [k for k in REQUIRED if not spec.get(k)]
    if missing:
        raise AiError(f"{path}: missing {', '.join(missing)}")
    if not isinstance(spec["files"], list):
        raise AiError(f"{path}: files must be a list of paths")
    return spec


def issue_ref(repo, issue):
    return f"{SHORTCODE.get(PROJECT_FOR_REPO.get(repo), 'agaia')}-{issue}"


def test_gate(repo):
    """The recorded test result lines, if a full, passing run covers exactly the current tree."""
    last = results.last(repo)
    if not last:
        raise AiError(f"no recorded test run: run `dev-tools/ai/ai test {repo}` on the final tree first")
    if last.get("stale"):
        raise AiError(f"the tree changed during the last test run: run `dev-tools/ai/ai test {repo}` again "
                      "and don't edit the repo while it runs")
    if last["fingerprint"] != results.tree_fingerprint(repo):
        raise AiError(f"the tree changed since the last test run: run `dev-tools/ai/ai test {repo}` again")
    if not last["full"]:
        raise AiError(f"the last run was targeted: run the full `dev-tools/ai/ai test {repo}` before shipping")
    if not last["ok"]:
        raise AiError("the last full test run failed (see its RESULT); fix or explain before shipping")
    return last["lines"]


def review_line(repo):
    """The design-review line for the PR body, or None. The line is advisory (the merge gate doesn't read it), so a
    missing, stale or unclean review doesn't stop the ship: the PR opens without the line."""
    line, why = reviewrecord.ship_line(repo)
    say(f"design review: {why}" + ("" if line else "; the PR opens without the design-review line"))
    return line


def commit_message(spec, ref):
    parts = [spec["title"].strip()]
    if spec.get("body"):
        parts.append(spec["body"].strip())
    parts.append(f"Refs {ref}")
    return "\n\n".join(parts)


def pr_body(spec, ref, test_lines, review=None, screenshots=None):
    sections = [("What", spec["what"]), ("Why", spec["why"]),
                ("How tested", "```\n" + "\n".join(test_lines + ([review] if review else [])) + "\n```"
                 + (f"\n\n{spec['howTested'].strip()}" if spec.get("howTested") else "")),
                ("Contract impact", spec.get("contract") or "None"),
                ("Migration impact", spec.get("migration") or "None")]
    if spec.get("outOfScope"):
        sections.append(("Out of scope", spec["outOfScope"]))
    text = "\n\n".join(f"## {t}\n{b.strip()}" for t, b in sections)
    shots = uishots.pr_section(screenshots)
    return text + (f"\n\n{shots}" if shots else "") + f"\n\nRefs {ref}"


def notes_html(spec, test_lines):
    tested = "<p><strong>Tests</strong></p><pre>" + html.escape("\n".join(test_lines)) + "</pre>"
    return (spec.get("notes") or "") + tested


# --- progress ------------------------------------------------------------------------------------

def _progress_file(repo, issue):
    return STATE_DIR / f"ship-{repo}-{issue}.json"


def load_progress(repo, issue):
    p = _progress_file(repo, issue)
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def save_progress(repo, issue, progress):
    STATE_DIR.mkdir(exist_ok=True)
    _progress_file(repo, issue).write_text(json.dumps(progress, indent=2), encoding="utf-8")


def existing_pr(repo, issue):
    out = ody(repo, "gh", "pr", "list", "--repo", REPOS[repo], "--head", workflow.branch_name(issue),
              "--state", "open", "--json", "url", "--jq", ".[0].url // empty", check=False)
    return out.strip() or None


# --- command -------------------------------------------------------------------------------------

def cost_note(issue):
    """The issue's token cost as a tracker line; never blocks a ship."""
    try:
        line = cost.cost_comment(issue)
    except Exception:  # noqa: BLE001 - accounting is best effort
        return ""
    return f"<p>{html.escape(line)}</p>" if line else ""


def cost_warning(repo, issue):
    """Warning line when the issue's cost is above the repo's rolling median; never blocks a ship."""
    try:
        return cost.regression_warning(issue, repo)
    except Exception:  # noqa: BLE001 - accounting is best effort
        return None


def size_result(repo, issue, spec):
    """The size gate for the spec's files; the issue's "Estimated files: N" is shown when the tracker has it."""
    try:
        estimate = sizecheck.estimate_from(tracker_call("get_issue", issue_number=issue).get("description"))
    except Exception:  # noqa: BLE001 - the estimate is only shown, never required
        estimate = None
    result = sizecheck.check(spec["files"], spec.get("sizeReason"), estimate)
    say(result["warning"] or result["line"])
    return result


def cmd_ship(args):
    repo, issue = args.repo, args.issue
    require_matching_workspace()
    announce_checkout(repo)
    spec = load_spec(args.file)
    size = size_result(repo, issue, spec)
    ref = issue_ref(repo, issue)
    if not config().get("reviewer"):            # before anything is posted
        raise AiError("no reviewer configured: run `dev-tools/installer/p4m configure` (sets ai/config.local.json)")
    progress = load_progress(repo, issue)
    head = git(repo, "rev-parse", "HEAD")
    committed = progress.get("commit") == head

    if committed:
        test_lines, review = progress["testLines"], progress.get("reviewLine")
        screenshots = progress.get("screenshots")
        say(f"resuming: {head[:8]} already committed and pushed")
    else:
        if workflow.bring_up_to_date(repo, issue) and not args.no_tests:
            raise AiError(f"updated the branch to origin/{base_branch(repo)}, so the tree changed: run the full "
                          f"`dev-tools/ai/ai test {repo}` again, then ship")
        screenshots = uishots.gate(repo, f"origin/{base_branch(repo)}", spec.get("noScreenshots"))   # cheap: before the suite
        test_lines = (["(tests not applicable: " + args.no_tests + ")"] if args.no_tests else test_gate(repo))
        review = review_line(repo)            # before the commit, which changes the tree fingerprint
    warning = cost_warning(repo, issue)
    message, notes = commit_message(spec, ref), notes_html(spec, test_lines) + uishots.notes_html(screenshots)
    body = pr_body(spec, ref, test_lines, review, screenshots)
    if warning:
        body += "\n\n" + warning

    if committed:
        known = progress.get("knownChecks", [])
    elif repo == "gaia":
        known = gaia_dev_gate(repo)
    else:
        known = []
    notes += known_checks_note(known)
    if known:
        body += ("\n\ngaia-dev: " + ", ".join(f"`{n}`" for n in known)
                 + " failed on the base commit with the same output (known; not this branch's drift).")

    if args.dry_run:
        say("--- commit message ---\n" + message + "\n--- files ---\n" + "\n".join(spec["files"]))
        say("--- PR: " + spec["title"] + " ---\n" + body + "\n--- tracker notes ---\n" + notes)
        if not committed:
            workflow.check_commit(repo, issue, spec["files"])
        say("\n[dry-run] checks passed; nothing committed")
        return 0

    if not committed:
        workflow.commit_files(repo, issue, message, spec["files"], push=True)
        progress = {"commit": git(repo, "rev-parse", "HEAD"), "testLines": test_lines, "reviewLine": review,
                    "knownChecks": known, "screenshots": screenshots}
        save_progress(repo, issue, progress)
    elif not progress.get("pr"):
        ody(repo, "git", "push", "-q", "-u", "odysseus", workflow.branch_name(issue))   # in case the push failed
    if not progress.get("pr"):
        progress["pr"] = existing_pr(repo, issue) or workflow.open_pr(repo, issue, spec["title"], body)
        save_progress(repo, issue, progress)
    attached = progress.setdefault("shotsAttached", [])

    def attached_one(name):
        attached.append(name)
        save_progress(repo, issue, progress)
    uishots.attach(screenshots, issue, lambda **a: tracker_call("attach_file", **a), attached, attached_one)
    notes += sizecheck.tracker_note(size) + cost_note(issue) + (f"<p>{html.escape(warning)}</p>" if warning else "")
    workflow.pr_hand_off(issue, progress["pr"], git(repo, "rev-parse", "--short", "HEAD"),
                         git(repo, "rev-parse", "--short", f"origin/{base_branch(repo)}"),
                         spec.get("timeNote") or f"commit and PR ({spec['title']})", notes_html=notes,
                         defer=repo if args.defer_handoff else None)
    _progress_file(repo, issue).unlink(missing_ok=True)
    return 0
