"""Which branch failures are flaky on the base: re-run on the base commit to prove it (adt-5492).

The baseline runs each base commit once, so a test that is flaky on the base may pass that one run and then look new
on every branch that meets it. A failure that failed on an earlier base commit is re-run on this one; if it fails
there again it is recorded in this commit's baseline. A test fixed on the base and broken again by the branch passes
the re-run, so it still fails.
"""

from . import baseline
from .common import say, state_locked


def confirm(repo, sha, runs, known_of, rerun):
    """The failures in `runs` that are flaky on the base, recorded as such in base commit `sha`'s baseline (written
    here). A failure not known for `sha` (known_of(suite)) that failed on an earlier base commit is re-run on `sha`
    with rerun(suite, src, names), or skipped when rerun returns None for that suite; those that fail there again are
    flaky on the base, not caused by the branch. A test fixed on the base and broken again by the branch passes the
    re-run, so it still fails (adt-5492)."""
    found = set()
    for r in runs:
        earlier = baseline.recent_failures(repo, r.suite, exclude=sha)
        names = sorted(f for f in r.failures if f not in known_of(r.suite) and f in earlier)
        if names:
            found |= _rerun(repo, sha, r.suite, names, rerun)
    return found


def _rerun(repo, sha, suite, names, rerun):
    """Records in `sha`'s baseline, and returns, those of `names` that fail again on a re-run of `sha`; nothing when
    the suite can't re-run them (rerun returns None) or the re-run gave no summary."""
    with state_locked(f"baseline-{repo}", wait_seconds=baseline.LOCK_WAIT,
                      waiting=f"waiting for another run's {repo} baseline"):
        src = baseline.worktree(repo, sha)
        try:
            result = rerun(suite, src, names)
        finally:
            baseline.drop_container(repo)
        if result is None or result.summary.startswith("no summary"):
            return set()
        failing = set(names) & set(result.failures)     # a substring filter may run more: only the names count
        if failing:
            baseline.save(repo, sha, suite, set(baseline.load(repo, sha).get(suite, [])) | failing)
        say(f"baseline {suite}: {len(failing)} of {len(names)} earlier base failure(s) fail again on {sha[:8]}")
        return failing
