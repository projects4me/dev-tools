"""Automatic merges: the PRs the worker's PR hand-off (pr_handoff.py) gave to the orchestrator are merged, or
handed to the reviewer with the reason. Separate from feeding the worker (worker.Orchestrator), which calls it once
per sweep."""

import html
from datetime import datetime

from .. import sessions
from ..config import TalosError, log
from . import policy
from .milestones import auto_merge_pool
from . import state as store


HELD = "held for the daily limit"
CI_FIX_ACTION = "ci_fix"    # the worker's one-off action for a PR whose CI stays red (agents/odysseus/agent.json)


def _now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


PERMISSION_MESSAGE = "Agamemnon's GitHub token can't re-run workflows: it needs Actions read and write"


def is_permission_error(error):
    """gh reports a 403 on a re-run as "cannot be rerun; its workflow file may be broken"; a token without Actions
    write says "Resource not accessible". A rate-limit 403 says neither and stays on the retry path."""
    return "Resource not accessible" in error or "cannot be rerun" in error


class MergeSweeper:
    """Merges as one orchestrator agent (kind orchestrator) for its worker (kind issues)."""

    def __init__(self, agent, worker, tracker, merger, my_id, owners, now=_now, dry_run=False,
                 worker_state=sessions.get, triage=None, is_held=None, milestones=None, worker_id=None,
                 update_worker_state=sessions.update):
        self.agent, self.worker, self.tracker = agent, worker, tracker
        self.settings = agent.orchestration
        self.merger = merger            # merge.Merger: find PRs, run the merge gate, merge
        self.my_id = str(my_id) if my_id else None   # the orchestrator's Gaia user: issues handed to it to merge
        self.owner = owners[0] if owners else None   # who gets an issue that isn't merged
        self.now, self.dry_run = now, dry_run
        self.worker_state = worker_state    # the worker's Talos state per issue (conflict_noted: the keeper gave up)
        self.update_worker_state = update_worker_state
        self.worker_id = str(worker_id) if worker_id else None   # the worker's Gaia user: CI fixes go to it
        self.projects = list(worker.projects)
        self.is_held = is_held or (lambda number: False)   # an issue Agamemnon holds is not merged yet
        self.triage = triage                # agamemnon.triage.Triage: looks before the owner does (None = off)
        # milestones() -> the auto-merge milestones now (milestones.live: reloaded when the config changes)
        self.milestones = milestones or (lambda: self.settings.auto_merge_milestones)

    def enabled(self, milestones=None):
        """Merging is on: auto-merge milestones (`milestones`, else read now), a merger and its Gaia user."""
        milestones = self.milestones() if milestones is None else milestones
        return bool(milestones and self.merger and self.my_id)

    def sweep(self, issues, skip_statuses, paused=False):
        """One pass over the issues handed to the orchestrator to merge. `issues` are the sweep's (the orchestrator
        reads its milestones once per sweep); an auto-merge milestone outside them is read here, leaving out
        skip_statuses. While paused nothing is merged: they go to the reviewer instead of waiting on a paused
        orchestrator. Returns a short note ("" when there were none)."""
        milestones = self.milestones()
        if not self.enabled(milestones):
            return ""
        pool = auto_merge_pool(self.tracker, self.projects, issues, milestones, self.settings.milestone_prefix,
                               skip_statuses)
        found = {}
        for issue in pool:
            if (policy.is_merge_candidate(issue, milestones, self.projects, self.my_id)
                    and not self.is_held(issue["number"])):
                found[issue["number"]] = issue
        notes = []
        for number in sorted(found):
            try:
                notes.append(f"#{number} {self._one(found[number], paused)}")
            except TalosError as e:     # GitHub, Gaia or ai failed: try again on the next sweep
                log(f"#{number} merge failed: {e}", self.agent.name)
                notes.append(f"#{number} error")
        return ", ".join(notes)

    def _one(self, issue, paused):
        number, s = issue["number"], self.settings
        repo = self.worker.repo_for(issue.get("project"))
        pr = self.merger.find_pr(repo, number) if repo else None
        if not pr:
            return self._hand_back(issue, None, f"no open PR from claude-issue-{number} in {repo}")
        if pr["merged"]:                # merged on an earlier pass whose bookkeeping failed, or by someone else
            return self._finish(issue, repo, pr["number"], pr.get("merge_sha") or "", None)
        if paused:
            return self._hand_back(issue, pr["number"], f"{self.agent.display_name} is paused", triage=False)
        record, waited = self._wait_record(number, repo, pr["number"])
        merged_today = len(store.merges_on(self.agent.name, self.now()[:10]))
        gate = self.merger.check(repo, pr["number"])
        # behind or conflicting only: the branch keeper brings it up to date or has it resolved, so wait for that,
        # unless it already gave up on a conflict at this head
        state = gate.get("state")
        if policy.only_ci_fails(gate):
            return self._ci_failed(issue, repo, pr["number"], gate, record)
        if policy.only_mergeability_fails(gate) and \
                self.worker_state(self.worker.name, number).get("conflict_noted") != gate.get("sha"):
            state = "pending"
        step, why = policy.merge_step(state, waited, s.auto_merge_wait_minutes, merged_today,
                                      s.max_auto_merges_per_day)
        if step == policy.WAIT and state == "ok":     # the gate passed but the daily limit holds it until tomorrow
            return self._hold_for_limit(issue, pr["number"], why, record)
        if step == policy.WAIT:
            return "waiting (" + failing(gate, "pending" if state == gate.get("state") else "fail") + ")"
        if step == policy.HAND_BACK:
            detail = why if gate.get("state") == "ok" else f"{why}: {failing(gate)}"
            return self._hand_back(issue, pr["number"], detail, record)
        if self.dry_run:
            log(f"#{number} dry run, would merge PR {repo}#{pr['number']}", self.agent.name)
            return "would merge (dry run)"
        result = self.merger.merge(repo, pr["number"])
        if not result.get("merged"):          # the gate changed between the check and the merge
            if result.get("state") == "pending":
                return "waiting (" + failing(result, "pending") + ")"
            return self._hand_back(issue, pr["number"], f"the merge gate failed at merge time: {failing(result)}",
                                   record)
        return self._finish(issue, repo, pr["number"], result["merged"], record, result.get("sha") or gate.get("sha"))

    def _hold_for_limit(self, issue, pr, why, record):
        """Over the day's allowance: the issue stays with the merger for the next day's sweep. Noted and commented
        once per record."""
        number = issue["number"]
        if self.dry_run or not record or HELD in (record.get("note") or ""):
            return f"held ({why})"
        store.note_merge(record["id"], HELD)
        log(f"#{number} PR {pr} held: {why}", self.agent.name)
        self._comment(number, f"{self.agent.display_name}: merge held until tomorrow",
                      f"<p>The merge gate passed, but {html.escape(why)}. {html.escape(self.agent.display_name)} "
                      f"keeps the issue and merges PR #{pr} on the next day's allowance.</p>")
        return f"held ({why})"

    def _ci_failed(self, issue, repo, pr, gate, record):
        """The gate failed only on CI: re-run the failed job(s), up to ciRerunAttempts times per PR head, waiting
        a grace period after each. Re-runs that error are counted too (ciRerunErrors per head). When the attempts
        or errors are used up, the issue goes to the owner with the failing job and its log link, or the error."""
        number, sha, s = issue["number"], gate.get("sha") or "", self.settings
        record = record or {}
        same = record.get("ci_rerun_sha") == sha
        count, errors = store.ci_reruns_at(record, sha)
        minutes = 0
        if same and record.get("ci_rerun_at"):
            minutes = (datetime.fromisoformat(self.now()) - datetime.fromisoformat(record["ci_rerun_at"])
                       ).total_seconds() / 60
        step = policy.ci_step(sha if same else None, count, minutes, sha, s.ci_rerun_attempts)
        if step == policy.WAIT:
            return "waiting (CI re-run)"
        jobs = self.merger.failed_jobs(repo, sha)
        listed = ", ".join(f"{j['name']} ({j['url']})" if j["url"] else j["name"] for j in jobs) or failing(gate)
        runs = [j["run"] for j in jobs if j["run"]]
        ci = ci_state(sha, jobs, count, s.ci_rerun_attempts, errors, record.get("ci_rerun_error"))
        if errors >= s.ci_rerun_errors:
            failures = self._failures(number, repo, runs)
            return self._hand_back(issue, pr, f"Re-running the failed CI failed {errors} times: "
                                   f"{record.get('ci_rerun_error') or 'no error text'}. Failed: {listed}"
                                   f"{failing_tests(failures)}", record, ci={**ci, **ci_failures(failures)})
        if step == policy.HAND_BACK or not runs:
            why = (f"CI failed again after {count} re-run{'s' if count != 1 else ''}" if step == policy.HAND_BACK
                   else "CI failed and has no job to re-run")
            failures = self._failures(number, repo, runs)
            return self._fix_or_hand_back(issue, pr, f"{why}: {listed}{failing_tests(failures)}", record,
                                          ci={**ci, **ci_failures(failures)})
        if self.dry_run:
            log(f"#{number} dry run, would re-run failed CI of PR {repo}#{pr}: {listed}", self.agent.name)
            return "would re-run CI (dry run)"
        try:
            self.merger.rerun(repo, runs)
        except TalosError as e:
            error = str(e)
            store.note_ci_rerun(record["id"], sha, self.now(), f"CI re-run on {sha[:7]} failed: {error}", error)
            log(f"#{number} re-running failed CI of PR {repo}#{pr} failed ({errors + 1} of "
                f"{s.ci_rerun_errors}): {error}", self.agent.name)
            permission = is_permission_error(error)      # a retry can't fix a token: don't spend the second attempt
            if permission or errors + 1 >= s.ci_rerun_errors:
                record = {**record, "ci_rerun_error": error}
                failures = self._failures(number, repo, runs)
                why = (f"{PERMISSION_MESSAGE}. Failed: {listed}. gh said: {error}" if permission else
                       f"Re-running the failed CI failed {errors + 1} times: {error}. Failed: {listed}")
                return self._hand_back(issue, pr, f"{why}{failing_tests(failures)}", record,
                                       ci={**ci, "rerunErrors": errors + 1, "lastRerunError": error,
                                           **ci_failures(failures)})
            return "CI re-run failed"
        attempt = count + 1
        store.note_ci_rerun(record["id"], sha, self.now(), f"re-ran failed CI on {sha[:7]}: {listed}")
        log(f"#{number} re-ran failed CI of PR {repo}#{pr} (attempt {attempt} of {s.ci_rerun_attempts}): {listed}",
            self.agent.name)
        self._comment(number, f"{self.agent.display_name}: re-running failed CI",
                      f"<p>The merge gate failed only on CI for <code>{html.escape(sha[:7])}</code>: "
                      f"{html.escape(listed)}. Re-ran the failed job(s), attempt {attempt} of "
                      f"{s.ci_rerun_attempts}; if they still fail after the last one the issue goes to the "
                      f"owner.</p>")
        return "re-ran failed CI"

    def _failures(self, number, repo, runs):
        """The failing tests `ai ci-failures` finds in the runs' whole logs (the log tail often misses them):
        {"failures", "total"}. An unreadable log is logged and the hand-back names the jobs alone."""
        found = self.merger.runs_failures(repo, runs)
        if found["error"]:
            log(f"#{number} failing tests unreadable: {found['error']}", self.agent.name)
        return found

    def _fix_or_hand_back(self, issue, pr, detail, record, ci=None):
        """CI stays red: the worker fixes it while it has CI-fix attempts left (maxCiFixAttempts per issue, cleared by
        `talos reset`), then the owner gets it as before."""
        number = issue["number"]
        attempts = int(self.worker_state(self.worker.name, number).get("ci_fix_attempts") or 0)
        if not self.worker_id or policy.ci_fix_step(attempts, self.settings.max_ci_fix_attempts) == policy.TELL:
            used = f" ({attempts} CI fix attempt{'s' if attempts != 1 else ''} used)" if attempts else ""
            return self._hand_back(issue, pr, detail + used, record, ci=ci)
        attempt = attempts + 1
        if self.dry_run:
            log(f"#{number} dry run, would hand PR #{pr} to {self.worker.display_name} to fix CI: {detail}",
                self.agent.name)
            return "would hand to the worker to fix CI (dry run)"
        # the action first: the assignment wakes the worker, which reads it for that run; undone if that fails, so
        # a Gaia error neither uses up the attempt nor leaves the action for a later, unrelated run
        self.update_worker_state(self.worker.name, number, next_action=CI_FIX_ACTION, ci_fix_attempts=attempt)
        try:
            self.tracker.assign(number, self.worker_id)
        except TalosError:
            self.update_worker_state(self.worker.name, number, next_action="", ci_fix_attempts=attempts)
            raise
        if record:
            store.close_merge(record["id"], self.now(), "ci_fix", detail=detail)
        log(f"#{number} PR #{pr}: {detail}; handed to {self.worker.display_name} to fix (attempt {attempt} of "
            f"{self.settings.max_ci_fix_attempts})", self.agent.name)
        self._comment(number, f"{self.agent.display_name}: CI failing, handed to {self.worker.display_name}",
                      f"<p>{html.escape(detail)}.</p><p>{html.escape(self.worker.display_name)} fixes it on the PR "
                      f"branch, runs the suite and pushes; the PR then comes back here to be "
                      f"merged (attempt {attempt} of {self.settings.max_ci_fix_attempts}).</p>")
        return f"handed to {self.worker.display_name} to fix CI"

    def _wait_record(self, number, repo, pr):
        """(the open auto_merges record or None, minutes it has waited). A dry run reads it without creating one, so
        it never starts the wait clock of the real run."""
        record = store.find_open_merge(self.agent.name, number, pr) if self.dry_run else \
            store.open_merge(self.agent.name, number, repo, pr, self.now())
        if not record:
            return None, 0
        started = datetime.fromisoformat(record["first_seen_at"])
        return record, (datetime.fromisoformat(self.now()) - started).total_seconds() / 60

    def _finish(self, issue, repo, pr, merge_sha, record, head_sha=None):
        """The PR is merged: close the record, set the issue done and say so (each step safe to repeat)."""
        number = issue["number"]
        if self.dry_run:
            log(f"#{number} dry run, PR {repo}#{pr} is merged: would set done", self.agent.name)
            return "would set done (dry run)"
        record = record or store.find_open_merge(self.agent.name, number, pr)
        if record:
            store.close_merge(record["id"], self.now(), "merged", merge_sha=merge_sha)
        self.tracker.set_status(number, "done")
        log(f"#{number} PR {repo}#{pr} merged as {merge_sha[:7]}; set done", self.agent.name)
        gate = f" and the merge gate passed on <code>{html.escape(head_sha[:7])}</code>" if head_sha else ""
        self._comment(number, f"{self.agent.display_name}: merged automatically",
                      f"<p>CI and the recorded test run passed{gate}, so {html.escape(self.agent.display_name)} "
                      f"approved and merged PR {html.escape(repo)}#{pr} (merge commit "
                      f"<code>{html.escape(merge_sha[:7])}</code>). Milestone "
                      f"{html.escape(str(issue.get('milestone') or ''))} merges PRs whose merge gate passes without a "
                      f"human review; revert the merge commit if this needs another look.</p>")
        return f"merged PR {repo}#{pr}"

    def _hand_back(self, issue, pr, detail, record=None, triage=True, ci=None):
        """The owner reviews it as usual: in_review, assigned to them, with the reason; first a triage session when
        the incident is in Agamemnon's premise (the merge record stays open meanwhile). ci: the CI state for the
        triage packet on a CI handback (ci_state)."""
        number = issue["number"]
        if triage and self.triage and self.triage.enabled():
            decision = self.triage.offer(number, "merge", None, detail, pr=pr, ci=ci)
            if decision.taken:
                return decision.note
            detail += f" (no triage: {decision.note})" if decision.note else ""
        if self.dry_run:
            log(f"#{number} dry run, would hand to the owner: {detail}", self.agent.name)
            return "would hand to the owner (dry run)"
        if record:
            store.close_merge(record["id"], self.now(), "handed_back", detail=detail)
        self.tracker.hand_off(number, policy.REVIEW_STATUS, self.owner)
        log(f"#{number} handed to the owner, not merged: {detail}", self.agent.name)
        self._comment(number, f"{self.agent.display_name}: not merged automatically, please review",
                      f"<p>{html.escape(detail)}.</p>" + (f"<p>PR #{pr}</p>" if pr else ""))
        return "handed to the owner"

    def _comment(self, number, title, body):
        try:
            self.tracker.comment(number, title, body)
        except TalosError as e:
            log(f"#{number} comment failed: {e}", self.agent.name)


FAILING_SHOWN = 5


def failing_tests(found, shown=FAILING_SHOWN):
    """'; failing: <name>, <name> (+N more)' naming the failing tests `ai ci-failures` found ({"failures", "total"}),
    or '' for none. N counts the names not shown and the failures `ai` didn't return."""
    names = list(dict.fromkeys(f["name"] for f in found["failures"]))
    if not names:
        return ""
    hidden = max(len(names) - shown, 0) + max(found["total"] - len(found["failures"]), 0)
    return "; failing: " + ", ".join(names[:shown]) + (f" (+{hidden} more)" if hidden else "")


def ci_failures(found):
    """The triage packet's part of the failing tests: the ones `ai ci-failures` returned and how many it found."""
    return {"failures": found["failures"], "failuresTotal": found["total"]}


def ci_state(head, jobs, reruns, attempts, errors, error):
    """The CI part of a triage packet: the PR head, its failed jobs ({"name", "url"}) and the re-runs spent on it. A
    hand-back adds "failures", the failing tests `ai ci-failures` found in the whole logs."""
    return {"head": head, "failedJobs": [{"name": j["name"], "url": j.get("url") or ""} for j in jobs],
            "reruns": reruns, "rerunAttempts": attempts, "rerunErrors": errors, "lastRerunError": error or None}


def failing(gate, state="fail"):
    """The gate's checks in `state` as 'name: detail; …' (all not-ok checks when none is in that state)."""
    checks = gate.get("checks") or []
    picked = [c for c in checks if c.get("state") == state] or [c for c in checks if c.get("state") != "ok"]
    return "; ".join(f"{c['name']}: {c['detail']}" for c in picked) or gate.get("state") or "no result"
