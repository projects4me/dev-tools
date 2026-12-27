"""One agent's work queue: re-read the issue, run Claude, apply the outcome to the tracker."""

import html
import json
import queue
import shlex
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from . import (block_reports, engines, live_engines, live_limits, memory, policy, pr_handoff, pool, prices,
               prometheus_warmup, record_runs, runner, runtime_check, sessions, workspaces)
from .dependency_gate import DependencyGate
from .registry import Action, on_engine
from .usage_pause import UsagePauses
from .docker_pause import DockerPause
from . import docker_engine, drain
from . import runs as run_log
from .config import DEV_TOOLS, STATE_DIR, WORKSPACE, TalosError, log


def _now():
    return datetime.now().astimezone()


def _label(key):
    """An issue number as `#N` in log lines; a record key as it is."""
    return f"#{key}" if isinstance(key, int) else str(key)


def _iso(moment):
    return moment.isoformat(timespec="seconds")


def docker_hold_file(agent_name):
    """Where an agent's Docker hold is written, for `talos status`."""
    return STATE_DIR / agent_name / "docker_hold.json"


def lease_file(agent_name):
    """Where an agent's leases in flight are written, for `talos status`."""
    return STATE_DIR / agent_name / "leases.json"


def _runtime_copy():
    """The runtime copy Talos runs from (`p4m runtime`), or None when it runs from a checkout (P4M_RUNTIME=off)."""
    return DEV_TOOLS if DEV_TOOLS.name == workspaces.RUNTIME_NAME else None


SLOT_REPO = "gaia"      # the only repo whose test suites run in a slot


class Dispatcher:
    """Worker pool for one agent: `maxParallel` threads, each issue in its own workspace (or container) and test
    slot."""

    def __init__(self, agent, tracker, claude, dry_run=False, mcp=None, collector=None, merge_route=None,
                 docker_free=None, idle_free=None, docker_pause=None, docker_resume=None, repo_settings=None,
                 binaries=None, engine=None, reporter=None):
        self.agent = agent
        self.reporter = reporter        # block_reports.Reporter: blocks and hand-offs go to Gaia too (None = not)
        self.tracker = tracker
        self.claude = claude
        self.binaries = binaries or engines.Binaries({}, claude)    # engine -> its binary (claudeBin, agyBin)
        self.engine_name = engine           # every run on this engine (`talos dispatch --engine`); None = the agent's
        self._engines = live_engines.LiveEngines(agent)    # _engines() -> the agent's engine settings now (live)
        self.dry_run = dry_run
        self.repo_settings = repo_settings or {}    # config `repoSettings`: repo -> extra Claude settings
        self.mcp = mcp          # the agent's MCP config file (mcp.mcp_config)
        self.collector = collector      # collector(issue or None): gc of finished issues, run by the release worker
        self.idle_free = idle_free      # idle_free(): stops idle test containers (docker_free idle rule)
        self._idle_due = 0.0            # time.monotonic() of the next idle sweep
        self.runner = runner.for_agent(agent)
        self.user_id = tracker.user_id()
        self._queue = pool.RunQueue()
        self.leases = pool.LeaseFile(lease_file(agent.name))
        self._live = live_limits.LiveLimits(agent)      # _live() -> the agent's pool.Limits now (live)
        self._applied = live_limits.of(agent)           # the limits the gate and the workers follow
        self._limit_watchers = []                       # called with new limits (the step runner's threads)
        self._apply_lock = threading.Lock()
        self._gate = pool.Gate(on_change=self.leases.write, slot_repos={SLOT_REPO})   # only gaia suites use slots
        self._gate.set_limits(self._applied)
        self._workers = pool.Workers(f"worker-{agent.name}", self._loop)
        self._stopped = threading.Event()
        self._pending = set()
        self._lock = threading.Lock()
        self._pauses = UsagePauses()    # per engine: no dispatching on it while its usage limit holds
        self._docker = DockerPause(     # no dispatching while Docker is down or full
            high=agent.docker_memory_high_percent, low=agent.docker_memory_ok_percent,
            check_seconds=agent.docker_check_seconds, auto_start=agent.docker_auto_start,
            start=lambda: log(docker_engine.describe(docker_engine.for_agent(agent, "start")), agent.name),
            on_change=self._write_docker_hold, free=docker_free,
            pause_one=docker_pause, resume=docker_resume, max_containers=agent.docker_max_test_containers, log=lambda text: log(text, agent.name))
        self._deps = DependencyGate(agent.dependency_done_statuses, agent.name)   # issues waiting on their blocking issues
        self._releases = queue.Queue()      # changed issue numbers (None = unknown) for the release worker
        # hands on a shipped PR; merge_route(issue) names an orchestrator that merges the issue's milestone itself
        # (or None: the reviewer)
        self.pr_handoff = pr_handoff.Router(agent.name, tracker, route=merge_route,
                                            find_pr=getattr(merge_route, "find_pr", None))

    # -- queueing ----------------------------------------------------------------------------

    def on_event(self, envelope):
        """An issue assignment from Hermes: work it when it hands this agent work from an allowed user. A status change
        is only handed to the release worker: this runs on the listener thread, which must not wait on Gaia."""
        if policy.is_status_event(envelope):
            if self._deps.any_held() or self._collects() or sessions.pending_handoffs(self.agent.name):
                self._releases.put(policy.event_issue_number(envelope))
            return
        number = policy.event_issue(envelope, self.agent, self.user_id)
        if number is not None:
            self.submit(number, f"assigned by user {envelope.get('actorId')}")

    def _release_loop(self):
        while True:
            try:
                changed = self._releases.get(timeout=self.RETRY_SECONDS)
            except queue.Empty:       # nothing changed: still retry the handbacks Gaia refused
                self._retry_handoffs("timer")
                self.free_idle()
                continue
            self._retry_handoffs("status changed or reconnect")
            try:
                self.release_held("status changed", changed)
            except Exception as e:  # never let one re-check stop the release worker
                log(f"held re-check failed: {e}", self.agent.name)
            self.collect_finished(changed)
            self.free_idle()

    RETRY_SECONDS = 300
    IDLE_SWEEP_SECONDS = 300

    def free_idle(self, now=None):
        """At most every IDLE_SWEEP_SECONDS, stop the test containers of issues idle past docker.idleTestContainerMinutes
        (the release worker runs it after each wake-up, so a busy event stream doesn't starve it)."""
        if self.idle_free is None or self.dry_run:
            return
        now = time.monotonic() if now is None else now
        if now < self._idle_due:
            return
        self._idle_due = now + self.IDLE_SWEEP_SECONDS
        try:
            self.idle_free()
        except Exception as e:      # housekeeping never stops the release worker
            log(f"idle container sweep failed: {e}", self.agent.name)

    def _retry_handoffs(self, source):
        if self.dry_run:
            return
        try:
            self.retry_handoffs(source)
        except Exception as e:      # never let a retry stop the release worker
            log(f"hand-off retry failed: {e}", self.agent.name)

    def _collects(self):
        return self.collector is not None and not self.dry_run

    def collect_finished(self, issue=None):
        """Remove the workspace and container leftovers of the issue that just changed status (all of them when it
        is None), if it is finished; a run in flight is never touched."""
        if not self._collects():
            return
        try:
            for number, action, reason in self.collector(issue):
                if action == "removed":
                    log(f"gc: removed #{number} ({reason})", self.agent.name)
        except Exception as e:      # housekeeping never stops the release worker
            log(f"gc failed: {e}", self.agent.name)

    def _recheck(self, dependencies):
        """A dependency may have turned done between reading its status and holding the issue; that status event found
        nothing held, so look again now that it is."""
        for dependency in dependencies:
            self._releases.put(dependency)

    def release_held(self, source, changed=None):
        """Queue held issues whose dependencies are now done; the rest stay held. Only the held issues that depend on
        `changed` (and those whose dependencies could not be read) are re-checked; all of them when it is None."""
        for number, reconcile, dependencies in self._deps.candidates(changed):
            try:
                waiting = self._deps.unmet(dependencies, self.tracker.statuses_of(dependencies))
            except TalosError as e:
                log(f"#{number} held re-check failed: {e}", self.agent.name)
                continue
            if not waiting:                 # handle() takes it out of the held set, and says if it isn't actionable
                self.submit(number, f"released ({source})", reconcile=reconcile)

    def submit(self, number, source, reconcile=False):
        """Queue an issue once; repeats while it is queued or running are dropped."""
        return self._submit(number, source, reconcile)

    def retry_block(self, number, block_id, source):
        """Gaia asked to retry a block on the issue (agent.retry.requested, block_retries.py): queue the issue as an
        assignment would be, the block stored with it so the run's hand-on resolves it in Gaia. False when the issue is
        already queued or running: that run is not the retry, so nothing is stored or queued."""
        return self._submit(number, source, False, before=lambda: sessions.update(
            self.agent.name, number, gaia_block=str(block_id), gaia_retrying=True))

    def _submit(self, number, source, reconcile, before=None):
        with self._lock:
            if number in self._pending:
                log(f"#{number} already queued or running ({source})", self.agent.name)
                return False
            self._pending.add(number)
        if before:
            before()
        self._queue.put(None, (number, source, reconcile))      # ranked when a worker takes it, see _rank
        log(f"#{number} queued ({source})", self.agent.name)
        return True

    def _rank(self, job):
        """Where a queued job stands when a worker takes one: resumptions first, then by the issue's priority as it is
        now (see pool.order_key)."""
        number = job[0]
        try:
            issue = self.tracker.issue(number)
        except Exception:       # runs outside the worker's guard: an unreadable issue is ranked as new work
            return pool.order_key(False, None)
        action = self.agent.action_for(issue["status"])
        return pool.order_key(bool(action and action.resume), issue.get("priority"))

    def reserve(self, number):
        """Mark an issue as running outside the queue (a workflow step); False when it is queued or running."""
        with self._lock:
            if number in self._pending:
                return False
            self._pending.add(number)
            return True

    def release(self, number):
        with self._lock:
            self._pending.discard(number)

    def wait_for_usage(self):
        """Block while a usage-limit pause holds on the engine (and fallback engine) runs would use; False when
        Talos is stopping instead."""
        self._pauses.wait(*self._choice()[:2])
        return not self._pauses.stopped

    def _write_docker_hold(self, verdict, since):
        """Record the hold for `talos status`, a separate process; no file means no hold."""
        path = docker_hold_file(self.agent.name)
        if since is None:
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"verdict": verdict, "since": since}), encoding="utf-8")

    def held_leases(self):
        """The runs holding a lease now (the health report reads the ones with a test slot)."""
        return self._gate.held()

    def stop(self):
        """Release workers waiting out a usage-limit or Docker hold."""
        self._stopped.set()
        self._pauses.stop()
        self._docker.stop()

    def start(self):
        self._workers.resize(self.current_limits().max_parallel)
        threading.Thread(target=self._release_loop, name=f"release-{self.agent.name}", daemon=True).start()
        threading.Thread(target=self._limits_loop, name=f"limits-{self.agent.name}", daemon=True).start()

    # -- live limits -------------------------------------------------------------------------

    LIMITS_CHECK_SECONDS = 15   # how often the config files are checked for new limits
    IDLE_CHECK_SECONDS = pool.IDLE_CHECK_SECONDS

    def watch_limits(self, watcher):
        """watcher(limits) is called with each new pool.Limits (after the dispatcher's own workers follow them)."""
        self._limit_watchers.append(watcher)

    def apply_limits(self):
        """Take the limits the config files hold now: the gate's caps change at once (a raised one starts waiting
        runs, a lowered one only holds new ones), and the worker threads grow or, when idle, shrink to maxParallel."""
        with self._apply_lock:      # one apply at a time, so older limits are never applied last
            limits = self._live()
            if self._stopped.is_set() or limits == self.current_limits():
                return
            self._gate.set_limits(limits)
            self._workers.resize(limits.max_parallel)
            for watcher in self._limit_watchers:
                watcher(limits)
            with self._lock:        # only once applied: a failed apply is retried on the next check
                self._applied = limits

    def current_limits(self):
        """The pool.Limits the gate and the workers follow now."""
        with self._lock:
            return self._applied

    def _limits_loop(self):
        while not self._stopped.wait(self.LIMITS_CHECK_SECONDS):
            try:
                self.apply_limits()
            except Exception as e:      # never let a bad read stop the watch
                log(f"limits check failed: {e}", self.agent.name)

    def _loop(self):
        while True:
            if self._workers.retire():      # maxParallel was lowered: this idle thread is one too many
                return
            job = self._queue.get(self._rank, timeout=self.IDLE_CHECK_SECONDS)
            if job is None:
                continue
            number, source, reconcile = job
            requeue = False
            try:
                if self._pauses.wait(*self._choice()[:2]):
                    log("usage-limit pause over, dispatching resumes", self.agent.name)
                self._docker.wait()     # a run already in flight is not touched
                if self._docker.stopped:
                    return
                with drain.GATE.job():      # a drain holds the job here until Talos restarts or it is cancelled
                    requeue = self.handle(number, reconcile) == policy.LIMITED
            except Exception as e:  # never let one issue stop the worker
                log(f"#{number} failed in Talos: {e}", self.agent.name)
            finally:
                if requeue:       # a usage limit stopped the run: it runs first once the pause is over
                    self._queue.put(None, job, front=True)
                else:
                    with self._lock:
                        self._pending.discard(number)

    # -- one job -----------------------------------------------------------------------------

    def handle(self, number, reconcile=False):
        if reconcile and self._waits_for_gaia(number):
            return None
        issue = self.tracker.issue(number)
        dependencies = issue.get("dependsOn") or []
        try:
            statuses = self.tracker.statuses_of(dependencies)
        except TalosError as e:       # Gaia failed: that says nothing about the dependencies, so no comment
            self._deps.hold(number, reconcile, dependencies)
            self._recheck(dependencies)
            log(f"#{number} held: dependency status unreadable, retrying on the next status change ({e})",
                self.agent.name)
            return "held"
        override = sessions.get(self.agent.name, number).get("next_action") or None
        decision = policy.decide(issue, self.agent, self.user_id, require_allowed_modifier=reconcile and not self._deps.is_held(number),
                                 dependency_statuses=statuses, done_statuses=self._deps.done_statuses,
                                 action_override=override)
        if decision.waiting_on:
            return self._hold(number, decision, reconcile, dependencies)
        was_held = self._deps.clear(number)
        if override:            # an orchestrator's one-off choice (e.g. merge_conflict): this run or none, never a
            sessions.update(self.agent.name, number, next_action="")    # later, unrelated one
        if not decision.run:
            log(f"#{number} skipped: {decision.reason}" + (" (left the held set)" if was_held else ""),
                self.agent.name)
            return None
        return self._work(number, issue, decision, decision.action)

    def _work(self, number, issue, decision, action):
        """Prepare the workspace and run the action."""
        state = sessions.get(self.agent.name, number)
        pick = self._pick_engine(number)
        engine, agent = self._on(pick, self.agent)
        session_id, why = policy.resume_session(action, state, _now(), self.agent.resume_max_idle_minutes)
        session_id, why = self._resumable(engine, state, session_id, why)
        model = policy.choose_model(agent, issue, escalated=bool(state.get("escalated")))
        prompt = policy.render_prompt(action, issue, decision.repo, reviewer=self.agent.reviewer_name)
        if action.resume and state.get("session_id") and not session_id:
            prompt += self._catch_up(number, decision.repo, state, engine)
        return self._start(issue, decision.repo, prompt, model, session_id, why, pick=pick)

    def run_step(self, issue, repo, prompt, resume, model, step):
        """A workflow 'Run agent' step on the issue (workflow_steps.py): the step's prompt, session and model. The
        workflow decides what happens next, so hand-offs are recorded on `step` instead of written to the tracker."""
        state = sessions.get(self.agent.name, issue["number"])
        session_id, why = policy.resume_session(Action(prompt, resume=resume), state, _now(),
                                                self.agent.resume_max_idle_minutes)
        pick = self._pick_engine(issue["number"])
        engine, agent = self._on(pick, step.agent)
        session_id, why = self._resumable(engine, state, session_id, why)
        if resume and state.get("session_id") and not session_id:
            prompt += self._catch_up(issue["number"], repo, state, engine)
        model = model or policy.choose_model(agent, issue, escalated=bool(state.get("escalated")))
        return self._start(issue, repo, prompt, model, session_id, why, step=step, pick=pick)

    def run_record(self, record, prompt, resume, model, step):
        """A workflow 'Run agent' step on a record that isn't an issue (record_runs.py): Claude in the record's
        scratch folder on this machine, the context block on a fresh session, no repo, branch, PR or test slot. The
        report is recorded on `step`; returns Claude's outcome (policy.LIMITED: run the step again after the pause)."""
        pick = self._pick_engine(record.key)
        engine, agent = self._on(pick, step.agent)
        state = record_runs.session(self.agent.name, record)
        session_id, why = policy.resume_session(Action(prompt, resume=resume), state, _now(),
                                                self.agent.resume_max_idle_minutes)
        session_id, why = self._resumable(engine, state, session_id, why)
        if not session_id:                  # a resumed session has the context already
            if resume and state.get("session_id") and self._made_by(state) != engine.name:
                prompt += policy.engine_switch_note(self._made_by(state), engine.name,
                                                    run_log.last_finished(self.agent.name, record.key))
            prompt = record_runs.with_context(prompt, record)
        model = engine.model(model or agent.model_default)
        live_id = session_id or str(uuid.uuid4())
        limits = policy.run_limits(agent, model)
        if step.max_turns:
            limits = limits._replace(max_turns=step.max_turns)
        binary = self.runner.claude_bin(self.binaries(engine))
        cmd = engine.command(binary, agent, model, session_id,
                             new_session_id=None if session_id else live_id, limits=limits, mcp=self.mcp,
                             guard=_runtime_copy())
        folder = record_runs.folder(self.agent.name, record)
        launch = engine.launch(binary, agent, limits, session_id, workspace=folder)
        log(f"{record.key} on {model} ({why}; {engine.describe_limits(limits)})", self.agent.name)
        if self.dry_run:
            log(f"{record.key} dry run, not starting {engine.name}: {shlex.join(cmd)}", self.agent.name)
            log(f"{record.key} dry run prompt: {prompt}", self.agent.name)
            return "dry_run"

        lease = self._gate.acquire(record.key, None, model)     # the agent's caps; no repo, so no test slot
        try:
            started = _now()
            run_id = run_log.start(self.agent.name, record.key, 1, model, live_id, bool(session_id), run_log.RECORD,
                                   _iso(started), engine=engine.name)
            try:
                engine.prepare(folder, agent, self.mcp, _runtime_copy())
                result, log_path = runner.run(cmd, {**self.tracker.child_env(), **self.agent.env}, self.agent.name,
                                              record.slug, prompt, cwd=folder,
                                              **({"launch": launch} if launch else {}))
            except Exception as e:  # e.g. the Claude binary vanished: close the run and report it failed
                result, log_path = {"is_error": True, "subtype": "talos error", "result": str(e)}, None
        finally:
            self._gate.release(lease)
        result = engine.result(result) or {}
        ended = _now()
        try:                                # a failure in the bookkeeping still closes the run row
            outcome, summary, comment, _, reset_at, _ = policy.read_outcome(result, ended, limit=engine.read_limit,
                                                                          who=engine.label)
            new_session = result.get("session_id") or live_id
            reported = result.get("total_cost_usd")
            previous = state.get("session_cost_usd") if session_id and state.get("session_id") == session_id else 0
            cost = run_log.incremental_cost(reported, previous, bool(session_id))
            stats = engine.usage(new_session, started)
            priced = prices.run_cost(cost, engine, model, stats)
            record_runs.save_session(self.agent.name, record, new_session, reported, _iso(ended), engine.name)
            run_log.finish(run_id, _iso(ended), round((ended - started).total_seconds(), 1), outcome, summary,
                           priced.usd, reported, stats, log_path.name if log_path else None, session_id=new_session)
        except Exception:
            run_log.close_unfinished(self.agent.name, record.key, _iso(ended), "talos error")
            raise
        log(f"{record.key} {outcome}: {summary} ({priced.text}, {stats['turns']} turns, "
            f"log {log_path.name if log_path else 'none'})", self.agent.name)
        if outcome == policy.LIMITED:
            self._pause_for_limit(record.key, reset_at, engine, pick)
            return outcome
        self._pauses.of(engine.name).succeeded()
        step.summary = summary
        step.outcome, step.comment = record_runs.report(outcome, summary, comment)
        return outcome

    def _resumable(self, engine, state, session_id, why):
        """(session id, why) with the session dropped when the runner keeps none or another engine made it (a run
        switched with --engine, by the agent's settings or to its fallback engine): neither CLI can resume the
        other's session."""
        if not session_id:
            return session_id, why
        if not self.runner.resumable:
            return None, "new session (the runner keeps no sessions)"
        made_by = self._made_by(state)
        if made_by != engine.name:
            return None, f"new session (the previous one is {made_by}'s, this run is {engine.name})"
        return session_id, why

    @staticmethod
    def _made_by(state):
        """The engine that made the stored session: as recorded, else the one that owns its model (older rows)."""
        return state.get("engine") or engines.owner(state.get("last_model"))

    def _catch_up(self, number, repo, state, engine):
        """What a resumable action's fresh session is told: the cache-cold catch-up, or when the previous session was
        another engine's, the switch and how that session's last run ended (the hand-off), then the catch-up."""
        how = policy.CATCH_UP_HOW.format(issue=number, repo=repo)
        made_by = self._made_by(state)
        if made_by == engine.name:
            return policy.CATCH_UP.format(issue=number, repo=repo)
        return policy.engine_switch_note(made_by, engine.name, run_log.last_finished(self.agent.name, number)) + how

    def _choice(self):
        """The engine settings runs pick from, read once: the agent's live settings, with `talos dispatch --engine`
        as the only engine when given."""
        choice = self._engines()
        return choice._replace(engine=self.engine_name, fallback="") if self.engine_name else choice

    def _pick_engine(self, key):
        """(engine name, settings snapshot) of the next run: the agent's engine, or its fallbackEngine while the
        agent's is paused on a usage limit and the fallback isn't. The whole run uses this one snapshot."""
        choice = self._choice()
        picked = self._pauses.pick(choice.engine, choice.fallback)
        if picked != choice.engine:
            log(f"{_label(key)} on the fallback engine {picked}: {choice.engine} is paused on a usage limit",
                self.agent.name)
        return picked, choice

    @staticmethod
    def _on(pick, agent):
        """(the picked engine, `agent` as its runs on it see it: that engine's model settings in the snapshot)."""
        name, choice = pick
        return engines.get(name), on_engine(agent, name, choice.settings)

    def _start(self, issue, repo, prompt, model, session_id, why, step=None, pick=None):
        """Prepare the issue's workspace (and a Prometheus checkout's test deps), add the repo's context pack to a fresh
        session's prompt, and run."""
        number = issue["number"]
        folder = workspace_error = None
        if not self.dry_run:                  # the workspace first: the pack is built from it
            try:
                folder = self.runner.prepare(number, repo)
            except workspaces.BranchCheckedOut as e:
                return self._branch_checked_out(number, e, repo, step)
            except workspaces.WorkspaceError as e:     # the run itself reports it as a failed run
                log(f"#{number} workspace not ready before the run: {e}", self.agent.name)
                workspace_error = str(e)
        if folder and repo == prometheus_warmup.REPO:     # a cold test env would eat the agent's first `ai test`
            prometheus_warmup.warm(number, Path(folder) / workspaces.REPO_PATH.get(repo, repo),
                                   lambda text: log(text, self.agent.name))
        if folder and not session_id:         # a resumed session already has it; no folder, no branch to describe
            prompt = policy.with_pack(prompt, runner.context_pack(number, repo, folder))
        return self._run(issue, prompt, model, session_id, why=why, repo=repo, workspace_error=workspace_error,
                         step=step, pick=pick)

    def _branch_checked_out(self, number, error, repo, step=None):
        """The issue's branch is checked out in another folder, so no worktree can be made. A person has to free it;
        no run started, so no iteration is counted."""
        log(f"#{number} not started: {error}", self.agent.name)
        folder = html.escape(str(error.folder))
        self._hand_off(number, "needs_input", f"{self.agent.display_name}: branch is checked out elsewhere",
                       f"<p>Talos could not start this issue: <code>{html.escape(error.branch)}</code> is checked "
                       f"out in <code>{folder}</code>, and git allows a branch in one folder only.</p>"
                       f"<p>To free it, commit or stash what is there and switch that folder to another branch "
                       f"(<code>git -C {folder} switch {html.escape(workspaces.base_branch(repo))}</code>), then assign the issue back. "
                       f"This did not count as an iteration.</p>", escaped=True, reason="branch_checked_out",
                       detail={"branch": error.branch, "folder": str(error.folder), "repo": repo}, step=step)
        return "needs_input"

    def _hold(self, number, decision, reconcile, dependencies):
        """Keep the issue out of the queue until its dependencies are done; comment once per waiting set.
        Held time is not a run, so it counts toward neither iterations nor runs."""
        first = self._deps.hold(number, reconcile, dependencies, decision.waiting_on)
        self._recheck(dependencies)
        log(f"#{number} held: {decision.reason}", self.agent.name)
        if first and not self.dry_run:
            try:
                self._comment(number, f"{self.agent.display_name}: {decision.reason}",
                              "<p>This issue is blocked by " + ", ".join(f"#{n}" for n in decision.waiting_on) +
                              " (a blocks link), which is not done yet. Talos will start it once that is done; nothing is "
                              "needed from you.</p>", escaped=True)
            except TalosError as e:
                log(f"#{number} waiting comment failed: {e}", self.agent.name)
        return "held"

    def _run(self, issue, prompt, model, session_id, escalated=False, why=None, repo=None, shipping=False,
             workspace_error=None, step=None, pick=None):
        """One run and what follows from its outcome. With a workflow `step` the run uses the step's agent (its spec
        applied) and turn cap, and leaves the issue's status and assignee to the workflow. `pick` is the caller's
        _pick_engine (None: pick now); that engine's model settings apply."""
        number = issue["number"]
        agent = step.agent if step else self.agent
        state = sessions.get(self.agent.name, number)
        done_runs = state.get("runs") or 0
        left = policy.iterations_left(agent, done_runs)
        if left == 0:
            return self._iteration_limit(number, done_runs, step)
        pick = pick or self._pick_engine(number)
        engine, agent = self._on(pick, agent)
        requested, model = model, engine.model(model)   # caps are keyed by the agent's model settings
        live_id = session_id or str(uuid.uuid4())
        limits = policy.run_limits(agent, requested)
        if step and step.max_turns:
            limits = limits._replace(max_turns=step.max_turns)
        guard = self.runner.runtime_guard(_runtime_copy())   # the copy the hook and the post-run check guard
        binary = self.runner.claude_bin(self.binaries(engine))
        mcp_file = self.runner.mcp_config(self.mcp)
        cmd = engine.command(binary, agent, model, session_id,
                             new_session_id=None if session_id else live_id, limits=limits,
                             mcp=mcp_file,
                             memory=self.runner.memory_dir(memory.folder(WORKSPACE)),
                             guard=guard, extra_settings=self.repo_settings.get(repo) if repo else None)
        announced = {}

        def on_session(found):              # talos status follows the run by this id
            announced["id"] = found
            sessions.update(self.agent.name, number, live_session_id=found)

        folder = self.runner.run_folder(number, repo)
        launch = engine.launch(binary, agent, limits, session_id, on_session=on_session, workspace=folder)
        mode = why or (f"resume {session_id[:8]}" if session_id else "new session")
        if not session_id:
            mode += f", session {live_id[:8]}"
        limit = f"{done_runs + 1}/{agent.max_iterations}" if left is not None else f"{done_runs + 1}"
        log(f"#{number} iteration {limit} on {model} ({mode}; {engine.describe_limits(limits)}; status "
            f"'{issue['status']}', complexity {issue.get('complexity') or 'not set'})", self.agent.name)
        if self.dry_run:
            log(f"#{number} dry run, not starting {engine.name}: {shlex.join(cmd)}", self.agent.name)
            log(f"#{number} dry run prompt: {prompt}", self.agent.name)
            return "dry_run"

        lease = self._gate.acquire(number, repo, requested)  # waits for the caps and a free test slot
        try:                                                  # the lease is released even if the bookkeeping raises
            started = _now()
            run_id = run_log.start(self.agent.name, number, done_runs + 1, model, live_id, bool(session_id),
                                   issue["status"], _iso(started), engine=engine.name)
            # another engine's stored session can't be resumed by this one: drop it with the relabel, so a run that
            # dies before storing its own session leaves no session under the wrong engine
            switched = {} if self._made_by(state) == engine.name else {"session_id": ""}
            sessions.update(self.agent.name, number, running=True, runs=done_runs + 1, last_model=model,
                            engine=engine.name, live_session_id=live_id, started_at=_iso(started), **switched)
            if not step:                    # a workflow sets the status itself
                self._mark_picked_up(issue)
            runtime_before = self._runtime_snapshot(number, guard)
            try:
                env = {**self.tracker.child_env(), **self.agent.env}
                if lease.slot:
                    env["P4M_TEST_SLOT"] = str(lease.slot)        # `ai test` runs gaia suites in this slot
                result, log_path = self.runner.execute(runner.Job(
                    self.agent.name, number, repo, cmd, env, prompt, launch,
                    prepare=lambda where: engine.prepare(where, agent, mcp_file, guard)))
            except Exception as e:  # e.g. the Claude binary or Docker vanished, or no worktree; close the run, hand off
                result, log_path = {"is_error": True, "subtype": "talos error", "result": str(e)}, None
        finally:
            self._gate.release(lease)
        result = engine.result(result) or {}
        ended = _now()
        # an engine that names its own sessions never saw live_id: keep the session it announced, or the old one
        new_session = result.get("session_id") or announced.get("id") or (
            session_id if engine.names_sessions else live_id)
        reported = result.get("total_cost_usd")
        previous = state.get("session_cost_usd") if session_id and state.get("session_id") == session_id else 0
        cost = run_log.incremental_cost(reported, previous, bool(session_id))
        stats = engine.usage(new_session, started)
        priced = prices.run_cost(cost, engine, model, stats)
        sessions.update(self.agent.name, number, running=False, last_ended_at=_iso(ended),
                        session_id=new_session, session_cost_usd=reported)
        outcome, summary, comment, handoff, reset_at, reason = policy.read_outcome(result, ended,
                                                                                    limit=engine.read_limit,
                                                                                    who=engine.label)
        if workspace_error and reason == "run_error":      # the run failed because no workspace was ready
            reason = "talos_error"
        if step:
            step.summary = summary
        if outcome != policy.LIMITED:
            self._pauses.of(engine.name).succeeded()
        log_name = log_path.name if log_path else "none"
        run_log.finish(run_id, _iso(ended), round((ended - started).total_seconds(), 1), outcome, summary,
                       priced.usd, reported, stats, log_path.name if log_path else None, session_id=new_session)
        log(f"#{number} {outcome}: {summary} ({priced.text}, {stats['turns']} turns, "
            f"peak context {stats['peak_context_tokens'] // 1000}K, log {log_name})", self.agent.name)
        refused = block_reports.refused_commands(result)
        if refused and not step:
            log(f"#{number} permission refused: {'; '.join(refused)}", self.agent.name)
            if outcome not in ("blocked", "escalate"):    # a blocked run reports one block, with the refusal in it
                self._report_block(issue, block_reports.refusal_reason(refused), log_path)
        changed, diff_log = self._runtime_changes(number, guard, runtime_before, log_path)
        if changed:
            if outcome == policy.LIMITED:
                self._pause_for_limit(number, reset_at, engine, pick)   # the usage limit still holds for the other issues
            return self._runtime_changed(issue, changed, diff_log.name, step)

        if outcome == policy.LIMITED:
            sessions.update(self.agent.name, number, runs=done_runs)   # a limited run is not an iteration
            self._pause_for_limit(number, reset_at, engine, pick)
            return policy.LIMITED

        if outcome == "escalate" and model != engine.model(agent.model_escalate) and not escalated:
            sessions.update(self.agent.name, number, escalated=True)
            reason = comment or summary
            self._comment(number, f"{self.agent.display_name}: escalating to {agent.model_escalate}", reason)
            follow_up = (f"You are continuing issue #{number} on a stronger model because the previous run "
                         f"escalated. Re-check where the work stands, then carry on. "
                         f"End with the same structured outcome.")
            return self._run(issue, follow_up, agent.model_escalate,
                             (result or {}).get("session_id"), escalated=True, repo=repo, shipping=shipping,
                             step=step, pick=pick)
        if outcome == "escalate":
            outcome = "needs_input"
            comment = comment or f"<p>Escalation was requested on {model}, which is already the top model.</p>"

        if outcome == "ready_to_ship" and agent.ship_prompt and repo and not shipping:
            # Ship in a fresh session: the implementing session's context would be re-read on every ship call.
            log(f"#{number} ready to ship, starting a fresh ship session", self.agent.name)
            return self._run(issue, policy.render_ship_prompt(agent, issue, repo, handoff), requested, None,
                             escalated=escalated, why="fresh ship session", repo=repo, shipping=True, step=step,
                             pick=pick)
        if outcome == "ready_to_ship":
            outcome = "failed"
            summary = f"reported ready_to_ship where it can't be used: {summary}"

        if outcome == policy.PR_OPENED:
            pr = policy.read_pr(result)
            if pr and repo:
                routed = self._route_pr(issue, repo, pr)
                if routed == policy.PR_OPENED:
                    self._report_retry_handed_on(issue)
                return routed
            outcome, summary = "failed", f"reported pr_opened without a PR number: {summary}"

        if outcome == "done":
            review_run = issue.get("status_before_pickup") == "in_review" and not step   # a reviewer's changes
            if review_run:
                self._hand_back_after_review(number)
            if not step:
                self._report_retry_handed_on(issue)
            self._check_handed_back(number, log_name, step)
            if review_run:
                self._back_to_merge_loop(issue, repo)
        elif outcome in ("needs_input", "blocked"):
            title = "needs your input" if outcome == "needs_input" else "is blocked"
            block = None
            if outcome == "blocked" and not step:
                block = self._report_block(issue, (block_reports.refusal_reason(refused) if refused
                                                   else reason or "agent_blocked"), log_path)
            if block and block.retried_by_gaia:
                return self._leave_for_gaia_retry(issue, block, comment or summary)
            block_id = block.id if block else None
            self._hand_off(number, outcome, f"{self.agent.display_name} {title}", comment or summary,
                           reason=reason or ("agent_needs_input" if outcome == "needs_input" else "agent_blocked"),
                           detail=policy.handback_detail(result), step=step, report=(issue, block_id))
        else:  # failed
            body = (f"<p>{html.escape(summary)}</p>"
                    f"<p>Talos log: <code>dev-tools/talos/state/logs/{html.escape(log_name)}</code></p>")
            if comment:
                body += f"<pre>{html.escape(comment)}</pre>"
            self._hand_off(number, "failed", f"{self.agent.display_name}: run failed", body, escaped=True,
                           reason=reason or "run_error", step=step, report=(issue, None))
        return outcome

    # -- the runtime copy (runtime_check.py) -----------------------------------------------------

    def _runtime_snapshot(self, number, guard):
        """The guarded runtime copy's state before a run, or None when there is none or it can't be read."""
        if not guard:
            return None
        try:
            return runtime_check.snapshot(guard)
        except runtime_check.RuntimeCheckError as e:
            log(f"#{number} runtime copy not checked: {e}", self.agent.name)
            return None

    def _runtime_changes(self, number, guard, before, log_path):
        """(what the run changed in the runtime copy, the log the diff went to); ([], None) for nothing."""
        if before is None:
            return [], None
        log_path = log_path or runner.new_log(self.agent.name, number)
        try:
            found, left = runtime_check.after_run(guard, before, log_path)
        except runtime_check.RuntimeCheckError as e:
            log(f"#{number} runtime copy not checked or restored after the run: {e}", self.agent.name)
            return [], None
        if found:
            log(f"#{number} changed the runtime copy ({'; '.join(found)}); "
                + (f"not fully restored: {'; '.join(left)}" if left else "restored"), self.agent.name)
        return found, log_path

    def _runtime_changed(self, issue, found, log_name, step=None):
        """The run changed the tooling it ran on: whatever it reported, the issue goes to a person as blocked."""
        number = issue["number"]
        items = "".join(f"<li><code>{html.escape(line)}</code></li>" for line in found)
        block = None if step else self._report_block(issue, "runtime_changed", runner.LOG_DIR / log_name)
        self._hand_off(number, "blocked", f"{self.agent.display_name}: changed the tooling in place",
                       f"<p>The run changed the runtime copy of dev-tools (<code>{workspaces.RUNTIME_NAME}</code>), "
                       f"the tooling Talos and its agents run on:</p><ul>{items}</ul>"
                       f"<p>Talos restored the copy and saved the diff in "
                       f"<code>dev-tools/talos/state/logs/{html.escape(log_name)}</code>. Tooling must not be edited "
                       f"or have branches checked out in place: it only changes through <code>p4m runtime "
                       f"update</code>, and a fault in dev-tools becomes a dev-tools issue. Runs in parallel share "
                       f"the copy, so check the diff belongs to this issue.</p>", escaped=True, step=step,
                       report=(issue, block.id if block else None))
        return "blocked"

    def _leave_for_gaia_retry(self, issue, block, body):
        """A block Gaia retries on time (contention, service_down; Agent runtime D-004): the issue stays with the agent
        in its status, so Gaia's timer may retry it (agent.retry.requested) or escalate it to the agent's sponsor.
        Talos neither hands it off nor retries it itself; the comment says what happens next."""
        number = issue["number"]
        log(f"#{number} blocked ({block.block_class}): left with the agent, Gaia retries block {block.id}",
            self.agent.name)
        sessions.update(self.agent.name, number, gaia_block=str(block.id), gaia_retrying=False)
        try:
            self._comment(number, f"{self.agent.display_name} is blocked ({block.block_class}), Gaia retries it",
                          f"<p>{html.escape(str(body or ''))}</p><p>The block is a {html.escape(block.block_class)} "
                          f"block, so the issue stays with {html.escape(self.agent.display_name)}: Gaia retries it "
                          f"on time and hands it to the agent's sponsor when the retries run out. Nothing is needed "
                          f"from you.</p>", escaped=True)
        except TalosError as e:
            log(f"#{number} block comment failed: {e}", self.agent.name)
        return "blocked"

    def _waits_for_gaia(self, number):
        """The issue was left for Gaia to retry its block and Gaia has not asked yet: a reconcile does not run it
        (only retry_block does, or a person's change to the issue)."""
        state = sessions.get(self.agent.name, number)
        if state.get("gaia_block") and not state.get("gaia_retrying"):
            log(f"#{number} skipped: left for Gaia to retry block {state['gaia_block']}", self.agent.name)
            return True
        return False

    def _report_retry_handed_on(self, issue):
        """A run that retried a Gaia block (retry_block) and handed the issue on resolves the block: the hand-off
        event names it. Other runs' successful hand-ons are not reported."""
        state = sessions.get(self.agent.name, issue["number"])
        if state.get("gaia_block") and state.get("gaia_retrying"):
            self._report_handoff(issue, state["gaia_block"])
        self._forget_gaia_block(issue["number"])

    def _forget_gaia_block(self, number):
        """The issue left the agent: no block of it is Gaia's to retry any more."""
        sessions.update(self.agent.name, number, gaia_block="", gaia_retrying=False)

    def _route_pr(self, issue, repo, pr):
        """The PR is open with the hand-off deferred: hand the issue to its merger (auto-merge milestones) or the
        reviewer. A failed hand-off is a failed run, handed to a person."""
        number = issue["number"]
        try:
            self.pr_handoff.route_pr(issue, repo, pr)
        except TalosError as e:
            log(f"#{number} {repo} PR {pr} not handed on: {e}", self.agent.name)
            self._hand_off(number, "failed", f"{self.agent.display_name}: PR opened, hand-off failed",
                           f"<p>PR {pr} in {html.escape(repo)} is open, but handing the issue on failed: "
                           f"{html.escape(str(e))}</p>", escaped=True, reason="handoff_failed")
            return "failed"
        return policy.PR_OPENED

    def _pause_for_limit(self, number, reset_at, engine, pick):
        """Stop dispatching on the engine until its limit resets (or an exponential backoff); comment once if it is
        long. Workers that hit the same limit together find the pause already running and add nothing. Runs go to
        the agent's fallbackEngine meanwhile, when it has one that isn't paused."""
        until = self._pauses.of(engine.name).hit(reset_at)
        what = f"{_label(number)} hit a {engine.label} usage limit"
        if until is None:
            log(f"{what}: {engine.name} already paused; re-queued without counting an iteration", self.agent.name)
            return
        seconds = (until - _now()).total_seconds()
        until_text = until.strftime("%Y-%m-%d %H:%M")
        log(f"{what}: {engine.name} paused until {until_text}; re-queued without counting an iteration",
            self.agent.name)
        choice = pick[1]
        other = {choice.engine: choice.fallback, choice.fallback: choice.engine}.get(engine.name, "")
        if other and not self._pauses.of(other).active:
            return                          # the issue runs again at once, on the agent's other engine
        if seconds > self.agent.limit_comment_hours * 3600 and not self.dry_run and isinstance(number, int):
            try:
                self._comment(number, f"{self.agent.display_name}: paused on {engine.label} usage limit",
                              f"<p>{engine.label}'s usage limit was reached. Talos is paused until about {until_text} "
                              f"and will then run this issue again; nothing is needed from you.</p>", escaped=True)
            except TalosError as e:
                log(f"#{number} limit comment failed: {e}", self.agent.name)

    def _mark_picked_up(self, issue):
        """Show on the board that the agent is working it, before Claude starts."""
        status = self.agent.pickup_status
        issue.setdefault("status_before_pickup", issue["status"])     # the post-run routing needs it
        if not status or issue["status"] == status:
            return
        try:
            self.tracker.set_status(issue["number"], status)
            log(f"#{issue['number']} status '{issue['status']}' -> '{status}'", self.agent.name)
            issue["status"] = status
        except TalosError as e:
            log(f"#{issue['number']} could not set status '{status}': {e}", self.agent.name)

    def _iteration_limit(self, number, runs, step=None):
        """Out of iterations: a human has to look before the agent spends more runs on it."""
        cap = (step.agent if step else self.agent).max_iterations
        log(f"#{number} iteration limit reached ({runs}/{cap})", self.agent.name)
        self._hand_off(number, "limit", f"{self.agent.display_name}: needs manual intervention",
                       f"<p>{self.agent.display_name} has had {runs} runs on this issue, the limit is "
                       f"{cap}. It needs a human look before more agent work. To give it "
                       f"another {cap}, run <code>dev-tools/talos/talos reset "
                       f"{html.escape(self.agent.name)} {number}</code> and assign the issue back.</p>",
                       escaped=True, reason="iteration_limit", step=step)
        return "limit"

    # -- tracker side effects ------------------------------------------------------------------

    def _comment(self, number, title, body, escaped=False):
        self.tracker.comment(number, title, body if escaped or body.lstrip().startswith("<")
                             else f"<p>{html.escape(body)}</p>")

    def _reporting(self):
        return bool(self.reporter and not self.dry_run and self.agent.gaia_agent_id)

    def _report_block(self, issue, reason, log_path):
        """Report a blocked run to Gaia's agentblock; returns the block_reports.ReportedBlock, or None (not reported)."""
        if not self._reporting():
            return None
        step = "review_fix" if issue.get("status_before_pickup") == "in_review" else "implement"
        return self.reporter.block(issue, self.agent.gaia_agent_id, step, reason, block_reports.log_tail(log_path))

    def _report_handoff(self, issue, block_id=None):
        if self._reporting():
            self.reporter.handed_off(issue, self.agent.gaia_agent_id, block_id)

    def _hand_off(self, number, outcome, title, body, escaped=False, reason=None, detail=None, step=None,
                  report=None):
        """Comment, set the status and assignee, and store the reason code (and its detail) of the handback. For a
        workflow step only the outcome and the comment are kept, for its report: the workflow hands the issue on.
        `report` is (issue, block id): the hand-off is reported to Gaia too, also when it goes through on a retry."""
        if step:
            step.outcome = outcome
            step.comment = f"<p><strong>{html.escape(title)}</strong></p>" + (
                body if escaped or body.lstrip().startswith("<") else f"<p>{html.escape(body)}</p>")
            log(f"#{number} step {step.step_id} ends {outcome}: {title}", self.agent.name)
            return
        status = self.agent.statuses[outcome]
        if self.dry_run:
            log(f"#{number} dry run, would hand off: status '{status}', assign {self.agent.handoff_to}",
                self.agent.name)
            return
        state = sessions.update(self.agent.name, number, handoff_reason=reason, handoff_at=_iso(_now()),
                                handoff_detail=json.dumps(detail) if detail else None)
        if report and not report[1] and state.get("gaia_block") and state.get("gaia_retrying"):
            report = (report[0], state["gaia_block"])       # a retry run handed on: its block is resolved too
        self._forget_gaia_block(number)
        try:
            self._comment(number, title, body, escaped)
            self.tracker.hand_off(number, status, self.agent.handoff_to)
            log(f"#{number} handed off: status '{status}', assigned to {self.agent.handoff_to}", self.agent.name)
            if report:
                self._report_handoff(*report)
        except TalosError as e:
            log(f"#{number} hand-off failed: {e}; recorded, retrying until it succeeds", self.agent.name)
            sessions.update(self.agent.name, number, pending_status=status, pending_assignee=self.agent.handoff_to,
                            pending_tries=0, handoff_reason="handoff_failed",
                            handoff_detail=json.dumps({"reason": reason, "detail": detail, "error": str(e),
                                                       "report": report and {"issue": {"id": report[0].get("id"),
                                                                                       "number": number},
                                                                             "block_id": report[1]}}))

    def retry_handoffs(self, source):
        """Try again every handback Gaia refused; one that goes through is cleared. Returns how many succeeded."""
        done = 0
        for number, entry in sessions.pending_handoffs(self.agent.name).items():
            status, assignee = entry["pending_status"], entry["pending_assignee"]
            tries = int(entry.get("pending_tries") or 0) + 1
            try:
                self.tracker.hand_off(number, status, assignee)
            except TalosError as e:
                sessions.update(self.agent.name, number, pending_tries=tries)
                log(f"#{number} hand-off retry {tries} failed ({source}): {e}", self.agent.name)
                continue
            try:
                stored = json.loads(entry.get("handoff_detail") or "{}") or {}
            except ValueError:
                stored = {}
            original = stored.get("reason")
            if stored.get("report"):
                self._report_handoff(stored["report"]["issue"], stored["report"]["block_id"])
            sessions.clear_pending(self.agent.name, number)
            sessions.update(self.agent.name, number, handoff_reason=original or "handed_off", handoff_detail="")
            log(f"#{number} handed off after {tries} retries ({source}): status '{status}', assigned to {assignee}",
                self.agent.name)
            done += 1
        return done

    def _hand_back_after_review(self, number):
        """An address-review run doesn't set the status itself: if the issue is still with the agent, hand it back
        with `ai handoff` (in_review, the reviewer), as a deferred ship does."""
        try:
            if self.tracker.issue(number)["assignee"] == self.user_id:
                self.pr_handoff.handoff(number)
        except TalosError as e:     # _check_handed_back then reports the issue as not handed back
            log(f"#{number} hand-back after the review run failed: {e}", self.agent.name)

    def _back_to_merge_loop(self, issue, repo):
        """After an address-review run: an issue in an auto-merge milestone whose PR is still open goes on to the
        orchestrator instead of waiting for the reviewer."""
        number = issue["number"]
        try:
            if self.tracker.issue(number)["assignee"] != self.user_id:
                self.pr_handoff.route_after_review(issue, repo)
        except TalosError as e:     # GitHub or Gaia failed: it stays with the reviewer, as before
            log(f"#{number} not routed to the merge loop: {e}", self.agent.name)

    def _check_handed_back(self, number, log_name, step=None):
        """'done' must leave the issue with someone else; otherwise the baton is lost. A workflow step leaves that
        to the workflow, which goes on by the outcome."""
        if step:
            return
        issue = self.tracker.issue(number)
        if issue["assignee"] == self.user_id or issue["status"] == self.agent.pickup_status:
            self._hand_off(number, "failed", f"{self.agent.display_name}: finished but did not hand back",
                           f"<p>The run reported done but left the issue assigned to the agent "
                           f"(status '{html.escape(str(issue['status']))}'). Please check it. "
                           f"Talos log: <code>{html.escape(log_name)}</code></p>", escaped=True,
                           reason="not_handed_back")

    # -- startup -------------------------------------------------------------------------------

    def recover_interrupted(self):
        """Runs cut off by a Talos restart go back to the human, not silently restarted."""
        self.leases.write([])                      # nothing is in flight after a restart
        for number in sessions.interrupted(self.agent.name):
            sessions.update(self.agent.name, number, running=False, last_ended_at=_iso(_now()))
            run_log.close_unfinished(self.agent.name, number, _iso(_now()))
            log(f"#{number} was interrupted by a Talos restart", self.agent.name)
            self._hand_off(number, "failed", f"{self.agent.display_name}: run interrupted",
                           "<p>Talos stopped while this issue was being worked on. Check the branch, "
                           "then assign it back to resume.</p>", escaped=True, reason="interrupted")

    def reconcile(self, project_ids):
        """Pick up issues assigned while the listener was down (Hermes keeps no history)."""
        for name, pid in project_ids.items():
            for number in self.tracker.assigned_issue_numbers(pid, self.user_id):
                self.submit(number, f"reconcile {name}", reconcile=True)
        self.resync()

    def resync(self):
        """Status changes may have been missed while the listener was down: re-check held issues, hand-offs and gc."""
        self._releases.put(None)
