"""Report a test that newly fails on the base branch, or flakes on several branches, once: one Bug per test (adt-5596).

When dev breaks, every agent that meets the failure used to find out alone and block. `ai test` now files the Bug
itself, the first time a run sees it: a failure recorded in this base commit's baseline that the newest earlier
baseline of an ancestor commit passed (the first bad commit lies in between), or a test recorded flaky on the branch
(state/flaky-<repo>.json) on `flakyReportAfter` branches (config.json, default 3). The Bug goes in the repo's project,
milestone Claude-v1, assigned to the reviewer, and names the test, the commit range and the error.

One Bug per test: the reported bugs are kept per repo in state/basebugs-<repo>.json ({"<suite>::<name>": {issue, ref,
url, events}}), under a lock shared by parallel runs. A test with a record whose issue is still open, or an open issue
in the project whose subject names the test, gets a comment instead of a new issue; each event (a base commit, a
branch) is posted once. The FAIL line names the bug, so the blocked issue's comment links it instead of describing
the failure again.
"""

import html
import json
import re

from . import issuelinks
from .common import STATE_DIR, PROJECT_FOR_REPO, AiError, config, say, state_locked, tracker_call

DEFAULT_FLAKY_AFTER = 3
EXCERPT_LINES = 15
KEEP_EVENTS = 50
MAX_PER_RUN = 5                             # new base failures reported per run: a broken dev fails many at once
SEARCH_LIMIT = 100
SEARCHABLE = re.compile(r"[\w.,:#/-]+")     # what gaia-mcp's list_issues search lets through


def flaky_after():
    """On how many branches a test must have been flaky before it is reported (config.json `flakyReportAfter`)."""
    value = config().get("flakyReportAfter", DEFAULT_FLAKY_AFTER)
    ok = isinstance(value, int) and not isinstance(value, bool) and value >= 1
    return value if ok else DEFAULT_FLAKY_AFTER


def new_on_base(failing, on_base, previous, known):
    """The names in `failing` (this run) that fail on the base commit (`on_base`) but not on the earlier one
    (`previous`, None when there is no earlier one) and aren't excused by name (`known`)."""
    if previous is None:
        return []
    return sorted((set(failing) & set(on_base)) - set(previous) - set(known))


def repeat_offenders(entries, found, threshold):
    """{(suite, name): sorted branches} for the tests in `found` ({suite: names}) that the flaky records `entries`
    (branchflaky.load) name on at least `threshold` distinct branches."""
    out = {}
    for suite, names in found.items():
        for name in names:
            branches = sorted({e.get("branch") or "?" for e in entries
                               if e.get("suite") == suite and e.get("name") == name})
            if len(branches) >= threshold:
                out[(suite, name)] = branches
    return out


def excerpt(log_text, name, limit=EXCERPT_LINES):
    """The run log's lines from the first one naming the test, at most `limit`; empty when the log doesn't name it."""
    lines = (log_text or "").splitlines()
    for i, line in enumerate(lines):
        if name in line:
            return "\n".join(lines[i:i + limit]).strip()
    return ""


def search_term(name):
    """The longest part of the test name that the tracker's subject search keeps as it is."""
    return max(SEARCHABLE.findall(name), key=len, default="")


def find_open(issues, name):
    """The first open issue in `issues` (list_issues summaries) whose subject names the test."""
    for issue in issues:
        if _names(issue.get("subject") or "", name) and issuelinks.is_open(issue):
            return issue
    return None


def _names(subject, name):
    """Whether `subject` names the test as a whole: `testFoo` doesn't match `testFooBar`."""
    return re.search(rf"(?<!\w){re.escape(name)}(?!\w)", subject) is not None


def key_of(suite, name):
    return f"{suite}::{name}"


def _file(repo):
    return STATE_DIR / f"basebugs-{repo}.json"


def load(repo):
    """{"<suite>::<name>": record} of the repo's reported bugs; none when unreadable."""
    try:
        data = json.loads(_file(repo).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}


def _save(repo, bugs):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = _file(repo).with_suffix(".json.tmp")
    tmp.write_text(json.dumps(bugs, indent=2), encoding="utf-8")
    tmp.replace(_file(repo))


class GaiaBugs:
    """The tracker calls a report makes, through gaia-mcp."""

    def is_open(self, number):
        return issuelinks.is_open(tracker_call("get_issue", issue_number=number))

    def find(self, project, term):
        return tracker_call("list_issues", project=project, search=term, limit=SEARCH_LIMIT).get("issues") or []

    def create(self, **fields):
        return tracker_call("create_issue", **fields)["created"]

    def comment(self, number, text):
        tracker_call("add_comment", issue_number=number, comment=text)


def _record(issue, events):
    number = issue.get("issueNumber")
    code = issue.get("projectShortcode")
    return {"issue": number, "ref": f"{code}-{number}" if code else f"#{number}", "url": issue.get("url"),
            "events": events[-KEEP_EVENTS:]}


def report(repo, suite, name, event, subject, description, comment, bugs_api=None):
    """The bug record for the test after reporting `event` on it: an open bug (recorded here, or found by subject)
    gets `comment`, else a Bug is filed with `subject` and `description`. An event already reported returns the
    record without calling the tracker. None, said, when it can't be reported (no reviewer, tracker error, the
    lock held too long by another run)."""
    try:
        with state_locked(f"basebugs-{repo}"):
            return _report(repo, suite, name, event, subject, description, comment, bugs_api)
    except AiError as e:                             # bookkeeping only: the run's verdict stands
        say(f"couldn't report {name} ({e})")
        return None


def _report(repo, suite, name, event, subject, description, comment, bugs_api):
    key = key_of(suite, name)
    bugs = load(repo)
    rec = bugs.get(key)
    if rec and event in (rec.get("events") or []):
        return rec
    reviewer = config().get("reviewer")
    if not reviewer:
        say(f"not reporting {name}: no reviewer configured (ai/config.local.json)")
        return None
    project = PROJECT_FOR_REPO.get(repo)
    if not project:
        say(f"not reporting {name}: no tracker project for {repo}")
        return None
    api = bugs_api or GaiaBugs()
    try:
        issue = None
        if rec and rec.get("issue") and api.is_open(rec["issue"]):
            issue = {"issueNumber": rec["issue"], "projectShortcode": (rec.get("ref") or "").rpartition("-")[0],
                     "url": rec.get("url")}
        if issue is None:
            issue = find_open(api.find(project, search_term(name)), name)
        if issue is not None:
            api.comment(issue["issueNumber"], comment)
            events = (rec.get("events") or []) if rec and rec.get("issue") == issue["issueNumber"] else []
            verb = "commented on"
        else:
            issue = api.create(project=project, subject=subject, description=description, type="Bug",
                               priority="high", assignee=reviewer, complexity="complex")
            events, verb = [], "filed"
    except Exception as e:                       # bookkeeping only: the run's verdict stands
        say(f"couldn't report {name} to the tracker ({e})")
        return None
    rec = _record(issue, events + [event])
    bugs[key] = rec
    try:
        _save(repo, bugs)
    except OSError as e:
        say(f"couldn't record the bug in state/basebugs-{repo}.json ({e})")
    say(f"{verb} {rec['ref']} for {name}" + (f": {rec['url']}" if rec.get("url") else ""))
    return rec


def _pre(text):
    return f"<pre>{html.escape(text)}</pre>" if text else "<p>(the run log doesn't name the test)</p>"


def report_base_failure(repo, suite, name, base_branch, previous, sha, branch, error, bugs_api=None):
    """Report `name` failing on base commit `sha` after passing on `previous`."""
    test, rng = html.escape(name), f"{previous[:8]}..{sha[:8]}"
    description = (f"<p>Filed by <code>ai test</code>: <code>{test}</code> ({html.escape(suite)}) fails on "
                   f"<code>{html.escape(base_branch)}</code> at {sha[:8]} and passed on {previous[:8]}, so the first "
                   f"bad commit is in <code>{rng}</code> (<code>git log {rng}</code>).</p>"
                   f"<p>First seen by branch <code>{html.escape(branch)}</code>. Error:</p>{_pre(error)}"
                   f"<p>Acceptance: the test passes on <code>{html.escape(base_branch)}</code>.</p>")
    comment = (f"<p>Fails on <code>{html.escape(base_branch)}</code> at {sha[:8]} too (passed on {previous[:8]}; "
               f"range <code>{rng}</code>), seen by branch <code>{html.escape(branch)}</code>.</p>{_pre(error)}")
    return report(repo, suite, name, f"base:{sha}", f"{suite}: {name} fails on {base_branch}", description,
                  comment, bugs_api)


def report_flaky(repo, suite, name, branches, branch, sha, error, bugs_api=None):
    """Report `name`, flaky on `branches` (now also on `branch`, based on `sha`)."""
    test, seen = html.escape(name), ", ".join(f"<code>{html.escape(b)}</code>" for b in branches)
    description = (f"<p>Filed by <code>ai test</code>: <code>{test}</code> ({html.escape(suite)}) failed and then "
                   f"passed on a re-run on {len(branches)} branches, in tests their diffs don't touch: {seen}. "
                   f"Latest on base commit {sha[:8]}. Error:</p>{_pre(error)}"
                   f"<p>Acceptance: the test no longer flakes (no new record in <code>state/flaky-{repo}.json</code>)."
                   f"</p>")
    comment = (f"<p>Flaky again on branch <code>{html.escape(branch)}</code> (base {sha[:8]}); "
               f"{len(branches)} branches so far.</p>{_pre(error)}")
    return report(repo, suite, name, f"flaky:{branch}", f"{suite}: {name} is flaky", description, comment, bugs_api)
