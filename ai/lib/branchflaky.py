"""Which branch failures are flaky on the branch itself: re-run them there to prove it (adt-5595).

flaky.py excuses a failure that failed on an earlier base commit. A test that flakes for the first time on a branch
is new to every baseline, so it blocked the ship. A full run's unexpected failures in tests the diff doesn't touch are
re-run on the branch, up to `flakyReruns` times (config.json, default 2): one that passes a re-run is flaky, named as
such in the result (and so in the PR and the hand-off) and recorded per repo in state/flaky-<repo>.json; one that fails
every re-run stays a failure. A failure in a test the diff touches is never re-run: the branch may have caused it.
"""

import json
import re
from datetime import datetime, timezone
from pathlib import Path

from .common import STATE_DIR, config, git, repo_dir, say, state_locked

DEFAULT_RERUNS = 2
KEEP_RECORDS = 200          # per repo, newest kept: enough for the red-base report (adt-5596) to find repeat offenders
PARAMS = re.compile(r"\[.*\]$")


def reruns():
    """How many times a failure is re-run on the branch (config.json `flakyReruns`; 0 turns the re-run off)."""
    value = config().get("flakyReruns", DEFAULT_RERUNS)
    ok = isinstance(value, int) and not isinstance(value, bool) and value >= 0
    return value if ok else DEFAULT_RERUNS


def _parts(name):
    """(texts, files) a failure name is made of, whatever the runner: texts the test's source would contain (its name,
    module or case id), files it lives in (a pytest path, a PHPUnit class)."""
    if "::" in name:                                   # pytest `path::Class::test[p]`, PHPUnit `Ns\\ClassTest::testX`
        where, _, rest = name.partition("::")
        return {PARAMS.sub("", rest.rsplit("::", 1)[-1])}, {where, where.rsplit("\\", 1)[-1]}
    m = re.match(r"^(?:[\w-]+:)?(\w+) \((\S+)\)$", name)    # dev-tools unittest `ai:test_x (module.Class.test_x)`
    if m:
        return {m.group(1)}, {m.group(2).split(".")[0]}
    if ": " in name:                                   # QUnit `Module | Name: test name`
        module, _, test = name.partition(": ")
        return {module, test}, set()
    return {name}, set()                               # api-tester case id, node --test name


def diff_of(repo, sha):
    """(added text, changed files) of the checkout against base commit `sha`: committed and uncommitted changes and
    untracked files, as ai ship tests the tree before committing it. None when git can't read the diff: an unknown diff
    must not make every failure look outside it."""
    try:
        diff = git(repo, "diff", "-U0", sha, "--")
        changed = git(repo, "diff", "--name-only", sha, "--").splitlines()
        untracked = git(repo, "ls-files", "-o", "--exclude-standard").splitlines()
    except Exception as e:
        say(f"can't read the diff against {sha[:8]} ({e}): failures are not re-run on the branch")
        return None
    added = [l[1:] for l in diff.splitlines() if l.startswith("+") and not l.startswith("+++")]
    for f in untracked:
        changed.append(f)
        try:
            added.append((Path(repo_dir(repo)) / f).read_text(encoding="utf-8", errors="replace"))
        except OSError:
            pass
    return "\n".join(added), [f for f in changed if f]


def in_diff(name, added, changed):
    """Whether the diff touches the failing test `name`: its name, module or case id is in the diff's added text, or it
    lives in a changed file. Errs towards yes, which only keeps a failure blocking, as before adt-5595."""
    texts, files = _parts(name)
    if any(t and t in added for t in texts):
        return True
    for f in changed:
        path = Path(f)
        if any(w and (f.endswith(w) or w.endswith(f) or path.stem == w) for w in files):
            return True
    return False


def _evidence(result, names):
    """Whether a re-run's result says anything about `names`: it ran at least that many tests and wasn't killed or cut
    short. A by-name filter that matched fewer tests than it named may have missed the failing one."""
    return bool(result and not result.skipped and not result.interrupted and result.ran >= len(names)
                and not result.summary.startswith("no summary"))


def confirm(runs, known_of, eligible, rerun, times):
    """{suite: names} of the failures in `runs` that are flaky on the branch. A failure not known (known_of(suite)) and
    eligible(name) (outside the diff) is re-run with rerun(suite, names), at most `times` times; rerun returns None for
    a suite it can't re-run. A name that passes a re-run that said something is flaky; one that fails every re-run is
    not."""
    found = {}
    for r in runs:
        if r.interrupted or r.summary.startswith("no summary"):
            continue
        pending = {f for f in r.failures if f not in known_of(r.suite) and eligible(f)}
        passed = set()
        for _ in range(times):
            if not pending:
                break
            try:
                result = rerun(r.suite, sorted(pending))
            except Exception as e:               # a re-run that breaks proves nothing: the failures stay unexpected
                say(f"{r.suite}: the re-run on the branch failed ({e}); its failures stay as they are")
                break
            if result is None:
                break
            if _evidence(result, pending):
                passed |= pending - set(result.failures)
                pending -= passed
        if passed:
            found[r.suite] = passed
            say(f"{r.suite}: {len(passed)} failure(s) passed on a re-run on the branch: flaky, not caused by the diff")
    return found


def _file(repo):
    return STATE_DIR / f"flaky-{repo}.json"


def load(repo):
    """The repo's flaky-test records, oldest first: [{suite, name, branch, base, at}]; none when unreadable."""
    try:
        data = json.loads(_file(repo).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [e for e in data if isinstance(e, dict)] if isinstance(data, list) else []


def record(repo, found, branch, base_sha, now=None):
    """Appends one record per flaky test in `found` ({suite: names}), keeping the newest KEEP_RECORDS."""
    at = (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")
    with state_locked(f"flaky-{repo}"):
        entries = load(repo) + [{"suite": suite, "name": name, "branch": branch, "base": base_sha, "at": at}
                                for suite, names in sorted(found.items()) for name in sorted(names)]
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = _file(repo).with_suffix(".json.tmp")
        tmp.write_text(json.dumps(entries[-KEEP_RECORDS:], indent=2), encoding="utf-8")
        tmp.replace(_file(repo))
