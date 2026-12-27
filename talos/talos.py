"""Talos: listens to Hermes and dispatches Projects4Me issues to headless Claude Code agents.

Run `dev-tools/talos/talos -h`; see dev-tools/talos/README.md.
"""

import argparse
import contextlib
import json
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path

from lib import health_report, repo_sync_timer
from lib import block_reports, block_retries, container, db, delegated_tokens, drain, docker_free, docker_state, gaia_agents, policy, runner, runtime_requests, service_identity, sessions, workflow_steps, workspace_gc, workspaces
from lib import runs as run_log
from lib.agamemnon import journal as agamemnon_journal
from lib.agamemnon import undo as agamemnon_undo
from lib.agamemnon import wiring as agamemnon_wiring
from lib import agy_permissions, engines, permission_inventory
from lib.config import LISTENER, LOCAL_DIR, STATE_DIR, TALOS_DIR, WORKSPACE, TalosError, claude_bin, log, settings
from lib.dispatcher import Dispatcher, lease_file
from lib.events import setup as events_setup
from lib.events import store as event_store
from lib.ideas import replay as idea_replay
from lib.ideas import setup as ideas_setup
from lib.orchestrator import github as orchestrator_github
from lib.orchestrator import setup as orchestrator_setup
from lib.orchestrator import state as orchestrator_state
from lib.hermes import Listener
from lib.mcp import mcp_config
from lib.registry import check_engine, load_agents, load_gaia_template
from lib.pool import LeaseFile
from lib.tracker import Tracker

import filelock  # noqa: E402
import inuse  # noqa: E402  (installer/: which p4m test containers a run is using)
import runtime as runtime_copy  # noqa: E402  (installer/: `p4m runtime update`, after a drain)
import testenv  # noqa: E402  (installer/, put on the path by lib.registry: the p4m test containers the gc removes)


RUN_LOCK = "talos-run.lock"


def cmd_run(args):
    """Listen for every enabled agent until stopped; one `talos run` per workspace, --dry-run included."""
    lock = STATE_DIR / RUN_LOCK
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(filelock.held(lock, wait_seconds=0))
        except filelock.LockTimeout:
            raise TalosError(f"Talos is already running ({filelock.describe_holder(lock)}); stop it first")
        return _run(args)


def _run(args):
    cfg = settings()
    claude = engines.get().locate(cfg.get("claudeBin"))
    agents = load_agents(args.agent)
    imported = db.import_legacy()
    if imported:
        log(f"imported {imported} issue state(s) from sessions.json into talos.db")
    try:
        for issue, action, reason in gc_workspaces(args.dry_run):
            if action in ("removed", "would-remove"):
                log(f"gc: {action} #{issue} ({reason})")
    except Exception as e:              # housekeeping never keeps Talos from starting
        log(f"gc failed: {e}")
    identity = None
    if not args.dry_run:
        try:
            identity = service_identity.ServiceIdentity.from_settings(cfg, announce=log)
            service_identity.start_keeper(identity)
        except Exception as e:          # noqa: BLE001  (the service identity never keeps Talos from starting)
            log(f"service identity: {e}")
    log(f"starting with {len(agents)} agent(s): {', '.join(a.name for a in agents)}; claude {claude}")
    dispatchers, orchestrators, event_workers = [], [], []
    health = None if identity is None else health_report.start(
        identity.gaia, lambda: [lease for d in list(dispatchers) for lease in d.held_leases()])
    if identity is None:
        log("health report: off (no service identity)")
    repo_sync = None if args.dry_run else repo_sync_timer.start(int(cfg.get("repoSyncMinutes", 10)))
    merge_routes = orchestrator_setup.merge_routes(agents)     # worker -> its orchestrator's automatic merges
    for agent in agents:
        if agent.kind == "ideas":
            if args.dry_run:
                log("dry run: ideas agents are not started", agent.name)
                continue
            try:
                ideas_setup.start(agent, cfg, claude)
            except Exception as e:      # one agent's setup never keeps the others from running
                log(f"not started: {e}", agent.name)
            continue
        if agent.kind == "events":
            try:
                event_workers.append(events_setup.start(agent, cfg, claude, dry_run=args.dry_run))
            except Exception as e:      # one agent's setup never keeps the others from running
                log(f"not started: {e}", agent.name)
            continue
        if agent.kind == "orchestrator":
            try:
                orchestrators.append(orchestrator_setup.start(agent, cfg, args.dry_run, claude))
            except Exception as e:      # one agent's setup never keeps the others from running
                log(f"not started: {e}", agent.name)
            continue
        try:
            dispatcher, _ = _start_issues_agent(agent, Tracker(agent), cfg, claude, args.dry_run,
                                                merge_routes.get(agent.name))
        except TalosError as e:         # one agent's setup never keeps the others from running
            log(f"not started: {e}", agent.name)
            continue
        dispatchers.append(dispatcher)
    discovery = _discover_gaia_agents(cfg, claude, identity, args) if not args.agent else None
    drainer = drain.Drainer(STATE_DIR)
    drainer.clear_stale()
    code = 0
    try:
        while drainer.poll() != drain.RESTART:
            time.sleep(drain.POLL_SECONDS)
        code = drain.restart(drainer.request, _update_runtime)
    except KeyboardInterrupt:
        pass
    finally:
        if repo_sync:
            repo_sync.set()
        if health:
            health.set()
        if discovery:
            discovery.shutdown()
        for dispatcher in dispatchers:
            dispatcher.stop()
        for orchestrator in orchestrators:
            orchestrator.stop()
        for worker in event_workers:
            worker.stop()
        log("stopped")
    return code


def _update_runtime():
    runtime_copy.update(WORKSPACE, LOCAL_DIR, say=log)


def _start_issues_agent(agent, tracker, cfg, claude, dry_run, merge_route=None, router=None, reporter=None,
                        service_gaia=None):
    """Start an issues agent: its dispatcher, its Hermes listener and, for workflow dispatch, its step runner.
    With a `router` (the runtime's run-request socket) the step runner takes its requests from it, not from a
    socket of its own, and with `service_gaia` (the service client's gaia-mcp client) Gaia's block retries for the
    agent come through it too (block_retries.py). Returns (dispatcher, the calls that stop its intake)."""
    dispatcher = Dispatcher(agent, tracker, claude, dry_run=dry_run,
                            mcp=mcp_config(STATE_DIR / agent.name / "mcp.json", agent.gaia_env, agent.env),
                            collector=lambda issue: gc_workspaces(only=issue), merge_route=merge_route,
                            docker_free=lambda: free_docker(agent, tracker), idle_free=lambda: free_idle(agent),
                            docker_pause=lambda: pause_heaviest(agent), docker_resume=lambda names: unpause(agent, names),
                            repo_settings=cfg.get("repoSettings"), binaries=engines.Binaries(cfg, claude),
                            reporter=reporter)
    hermes = (cfg["hermesUrl"], cfg.get("nodeBin", "node"), cfg.get("reconnectSeconds", 10))
    steps = None
    if agent.dispatch == "workflow":    # Gaia's workflows say what to run: no assignments, only Run agent steps
        steps = workflow_steps.StepRunner(agent, tracker, dispatcher, dry_run=dry_run)
        listener = Listener(agent, tracker, [policy.STATUS_EVENT], steps.on_event, steps.reconcile, *hermes,
                            extra_intents=[] if router else workflow_steps.intents(dispatcher.user_id))
    else:
        listener = Listener(agent, tracker, [policy.ASSIGNEE_EVENT, policy.STATUS_EVENT], dispatcher.on_event,
                            dispatcher.reconcile, *hermes)
    retrier = (block_retries.Retrier(agent, tracker, dispatcher, service_gaia)
               if router and service_gaia and agent.gaia_agent_id else None)
    started = []                        # a failed start stops what it had started, so no thread is left behind
    try:
        dispatcher.recover_interrupted()
        dispatcher.start()
        started.append(dispatcher.stop)
        if retrier:
            retrier.start()
            started.append(retrier.stop)
            started.append(router.register_retrier(retrier))
            retrier.catch_up()          # the runtime's socket may be connected already: no on_ready for this agent
        if steps:
            steps.recover_interrupted()
            steps.start()
            started.append(steps.stop)
            if router:
                router.register(steps)
                started.append(lambda: router.unregister(steps))
        listener.start()
        started.append(listener.stop)
    except Exception:
        for stop in reversed(started):
            try:
                stop()
            except Exception as e:      # noqa: BLE001  (keep stopping the rest)
                log(f"stop failed: {e}", agent.name)
        raise
    stoppers = [steps.stop] if steps else []
    if steps and router:
        stoppers.append(lambda: router.unregister(steps))
    if retrier:
        stoppers += [lambda: router.unregister_retrier(retrier), retrier.stop]
    return dispatcher, stoppers + [listener.stop, dispatcher.stop]


def _discover_gaia_agents(cfg, claude, identity, args):
    """_gaia_agents, where any failure is only logged: the local agents (already started) must keep running."""
    try:
        return _gaia_agents(cfg, claude, identity, args)
    except Exception as e:              # noqa: BLE001  (Gaia agents are additive; they never stop the local ones)
        log(f"Gaia agents: not discovered: {e}")
        return None


def _gaia_agents(cfg, claude, identity, args):
    """Start discovering the Gaia-declared agents (gaia_agents.py) when the template is there and Talos has its
    service identity. Returns the Discovery, or None."""
    try:
        template = load_gaia_template()
    except TalosError as e:
        log(f"Gaia agents: {e}")
        return None
    if not template:
        return None
    if args.dry_run or not identity:
        log("Gaia agents: not discovered (dry run, or Talos has no service identity)")
        return None
    tokens = delegated_tokens.TokenCache.for_identity(identity)
    router = runtime_requests.Router()
    requests = runtime_requests.listener(router, identity, cfg["hermesUrl"], cfg.get("nodeBin", "node"),
                                         cfg.get("reconnectSeconds", 10))

    def start(agent):
        token = delegated_tokens.AgentToken(tokens, agent.gaia_agent_id,
                                            STATE_DIR / agent.name / "gaia-token" / "token")
        token()                         # refused or unreachable: not started, discovery tries again
        tracker = Tracker.delegated(agent, identity.gaia_url, token)
        wanted = tuple(agent.projects)
        visible, skipped = tracker.visible_projects(wanted)
        agent = gaia_agents.keep_visible(agent, visible, skipped)
        tracker.agent = agent
        _, stoppers = _start_issues_agent(agent, tracker, cfg, claude, False, router=router,
                                         reporter=block_reports.Reporter(identity.gaia, agent.name),
                                         service_gaia=identity.gaia)
        return gaia_agents.AgentRun(agent, token, stoppers, tuple(visible),
                                    lambda: tuple(tracker.visible_projects(wanted)[0]))

    discovery = gaia_agents.Discovery(identity.gaia, template, start,
                                      poll_seconds=cfg.get("gaiaAgentsPollSeconds", gaia_agents.POLL_SECONDS),
                                      closers=[requests.stop])
    requests.start()
    gaia_agents.start_discovery(discovery)
    return discovery


def _orchestrator(name):
    agent = load_agents(name)[0]
    if agent.kind != "orchestrator":
        raise TalosError(f"'{name}' is a {agent.kind} agent; only orchestrators can be paused")
    return agent


def cmd_pause(args):
    """Stop an orchestrator from assigning issues (it keeps running; the running Talos sees it on its next sweep)."""
    agent = _orchestrator(args.agent)
    orchestrator_state.update(agent.name, paused=True, pause_reason="talos pause",
                              paused_at=datetime.now().astimezone().isoformat(timespec="seconds"))
    print(f"{agent.name}: paused")
    return 0


def cmd_resume(args):
    """Let an orchestrator assign issues again; also clears its circuit breaker's failure streak."""
    agent = _orchestrator(args.agent)
    orchestrator_state.update(agent.name, paused=False, pause_reason=None, paused_at=None, fail_streak=0)
    print(f"{agent.name}: resumed")
    return 0


def cmd_restart(args):
    """Ask the running Talos to drain and restart, or withdraw that request."""
    if args.update_runtime and not args.when_idle:
        raise TalosError("--update-runtime goes with --when-idle")
    if args.cancel:
        print("restart request withdrawn" if drain.cancel(STATE_DIR) else "no restart was requested")
        return 0
    if not filelock.is_held(STATE_DIR / RUN_LOCK):
        raise TalosError("Talos isn't running (`talos run`); nothing to drain")
    drain.request(STATE_DIR, update_runtime=args.update_runtime)
    print(f"restart requested: Talos takes no new work within {drain.POLL_SECONDS}s, lets the running work finish, "
          f"{'updates the runtime copy, ' if args.update_runtime else ''}then exits {drain.RESTART_EXIT} for its "
          f"service to start it again (`talos status` shows DRAINING; `talos restart --cancel` stops it)")
    return 0


def cmd_dispatch(args):
    """Work one issue now, the same way an assignment event would (no Hermes needed)."""
    cfg = settings()
    agent = load_agents(args.agent)[0]
    if agent.kind != "issues":
        raise TalosError(f"'{agent.name}' is a {agent.kind} agent; dispatch works issues agents only")
    if args.engine:
        check_engine(f"--engine {args.engine}", engines.get(args.engine), agent.kind, agent.runner)
    db.import_legacy()
    tracker = Tracker(agent)
    claude = engines.get().locate(cfg.get("claudeBin"))
    dispatcher = Dispatcher(agent, tracker, claude, dry_run=args.dry_run,
                            mcp=mcp_config(STATE_DIR / agent.name / "mcp.json", agent.gaia_env, agent.env),
                            repo_settings=cfg.get("repoSettings"), binaries=engines.Binaries(cfg, claude),
                            engine=args.engine)
    outcome = dispatcher.handle(args.issue)
    print(outcome or "skipped")
    return 0


def cmd_idea_replay(args):
    """Run one idea turn headless against a copy of the knowledge map; nothing is written to Gaia or the live map."""
    cfg = settings()
    agent = load_agents(args.agent)[0]
    if agent.kind != "ideas":
        raise TalosError(f"'{agent.name}' is a {agent.kind} agent; idea-replay works ideas agents only")
    out, replied = idea_replay.replay(agent, cfg, engines.get().locate(cfg.get("claudeBin")), args.idea, upto=args.upto,
                                      keep_map=args.keep_map)
    print(f"replay written to {out}/replay.json")
    if not replied:
        print("nothing was replayed: the message is not the engineer's, or the agent failed (see the writes)")
    return 0 if replied else 1


def _print_docker():
    """One line: Docker's verdict, memory used/total and the p4m test containers. Thresholds come from the first
    agent that loads (agent.json `docker`), else the defaults."""
    high, low = docker_state.DEFAULT_HIGH, docker_state.DEFAULT_OK
    try:
        agent = next(iter(load_agents()), None)
    except (TalosError, OSError):
        agent = None
    if agent:
        high, low = agent.docker_memory_high_percent, agent.docker_memory_ok_percent
    state = docker_state.read()
    print(docker_state.status_line(state, docker_state.verdict(state, high, low)))


def _print_docker_holds():
    """One line per agent whose dispatcher is holding jobs for Docker (written by the dispatcher)."""
    for path in sorted(STATE_DIR.glob("*/docker_hold.json")):
        try:
            hold = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        print(f"DOCKER HOLD  {path.parent.name}: dispatch held, docker {hold.get('verdict')}, "
              f"since {hold.get('since') or '?'}")


def cmd_status(args):
    """What Talos is running now (with the live transcript's latest steps) and each issue's state."""
    entries = sessions.all_entries()
    running = {k: v for k, v in entries.items() if v.get("running")}
    ideas = run_log.running_ideas()
    if not running and not ideas:
        print("Nothing running.")
    for r in ideas:   # an ideas agent's turn (Agent Nestor answering in an idea's conversation)
        print(f"RUNNING  {r['agent']} idea {r['issue']} \"{r.get('summary') or ''}\"  on {r.get('model')}"
              f"  since {r.get('started_at') or '?'}")
        _print_live(*engines.live_transcript(r.get("session_id")), args.steps)
    line = drain.status_line(drain.read_request(STATE_DIR), drain.read_state(STATE_DIR),
                             filelock.is_held(STATE_DIR / RUN_LOCK))
    if line:
        print(line)
    _print_docker()
    _print_docker_holds()
    for repo in repo_sync_timer.stale(repo_sync_timer.drift(), datetime.now()):
        print(f"WARNING  {repo} has been behind origin since {repo_sync_timer.drift()[repo][:16]}; `ai sync {repo}`")
    print_in_flight = len(running)
    if print_in_flight > 1:
        print(f"{print_in_flight} runs in flight:")
    for (agent, issue), entry in sorted(running.items()):
        lease = LeaseFile(lease_file(agent)).read().get(issue, {})
        where = f"  repo {lease['repo'] or '-'}  slot {lease['slot'] or '-'}" if lease else ""
        print(f"RUNNING  {agent} #{issue}  on {_engine_of(entry, 'last_model')} {entry.get('last_model')}"
              f"  iteration {entry.get('runs')}"
              f"  since {entry.get('started_at') or '?'}{where}")
        engine, path = engines.live_transcript(entry.get("live_session_id"))
        if not path:
            engine, path = engines.get(), runner.transcript_for_issue(issue)
        _print_live(engine, path, args.steps)
    for name, st in orchestrator_state.all_states().items():
        state = (f"PAUSED ({st.get('pause_reason') or '-'}, since {st.get('paused_at') or '?'})"
                 if st.get("paused") else "active")
        print(f"ORCHESTRATOR  {name}  {state}  fail streak {st.get('fail_streak') or 0}"
              f"  last sweep {st.get('last_sweep_at') or '-'}: {st.get('last_sweep') or '-'}")
        for m in orchestrator_state.merges_on(name, datetime.now().astimezone().strftime("%Y-%m-%d")):
            print(f"  merged today  #{m['issue']}  {m['repo']}#{m['pr']}  as {(m.get('merge_sha') or '')[:7]}"
                  f"  at {(m.get('ended_at') or '')[11:16]}")
        for n, h in orchestrator_state.holds(name).items():
            files = h["files"]
            print(f"  held  #{n}  waits for #{h['blocker']} ({h.get('repo') or '-'}): {', '.join(files[:3])}"
                  + (f" +{len(files) - 3} more" if len(files) > 3 else "") + f"  since {h.get('held_at') or '?'}")
    _print_incidents()
    _print_event_runs()
    for (agent, issue), entry in sorted(entries.items()):
        if entry.get("pending_status"):
            print(f"PENDING HANDBACK  {agent} #{issue}  status '{entry['pending_status']}', assign "
                  f"{entry.get('pending_assignee')}  retries {entry.get('pending_tries') or 0}  "
                  f"since {entry.get('handoff_at') or '?'}")
    others = sorted((k, v) for k, v in entries.items() if not v.get("running"))
    if others:
        print("\nIssues worked before:")
        for (agent, issue), entry in others:
            print(f"  {agent} #{issue}  runs {entry.get('runs') or 0}  last {_engine_of(entry, 'last_model')} "
                  f"{entry.get('last_model') or '-'}"
                  f"  last ended {entry.get('last_ended_at') or '-'}" + ("  escalated" if entry.get("escalated") else ""))
    return 0


def _engine_of(row, model_key):
    """The engine a run or session was made with: as recorded, else the one that owns its model (older rows)."""
    return row.get("engine") or engines.owner(row.get(model_key))


def _print_event_runs(limit=10):
    """Events agents' latest runs: queued, running, done or failed (with why), newest first."""
    rows = event_store.recent(limit)
    if not rows:
        return
    print("EVENT RUNS (latest first)")
    for r in rows:
        at = r.get("ended_at") or r.get("started_at") or r.get("received_at") or "?"
        line = f"  {r['agent']}  {r['event']} {r['resource_id']}  {r['status']}  {at}"
        if r.get("summary"):
            line += f"  {r['summary'][:160]}"
        print(line)
        if r["status"] == event_store.FAILED and r.get("detail"):
            print(f"    {r['detail'][:300]}")


def _print_incidents():
    """Agamemnon's open incidents and what its triage sessions cost today."""
    today = datetime.now().astimezone().strftime("%Y-%m-%d")
    incidents, cost = agamemnon_journal.incidents(open_only=True), agamemnon_journal.cost_on(today)
    if not incidents and not cost:
        return
    print(f"AGAMEMNON  {len(incidents)} open incident(s)  triage cost today ${cost:.2f}")
    for i in incidents:
        print(f"  incident {i['id']}  #{i['issue']}  {i['type']}  from {i.get('source') or '-'}  "
              f"on {i.get('model') or '-'}  since {i.get('opened_at') or '?'}")


def _print_live(engine, path, steps):
    """A running session's transcript (read by its engine) and its latest steps."""
    if not path:
        print("  transcript not found yet")
        return
    print(f"  transcript {path}  (last write {time.strftime('%H:%M:%S', time.localtime(path.stat().st_mtime))})")
    for step in engine.recent_steps(path, steps):
        print(f"  {step}")


def cmd_runs(args):
    """Per-run stats from talos.db: engine, model, outcome, cost of that run alone, turns and context size."""
    rows = run_log.recent(args.limit, args.issue)
    if not rows:
        print("No runs recorded yet.")
        return 0
    print(f"{'id':>4} {'agent':9} {'issue':>13} {'it':>2} {'engine':6} {'model':7} {'resumed':7} {'started':16} {'min':>5} "
          f"{'outcome':12} {'cost':>6} {'turns':>5} {'peak':>5}")
    total = 0.0
    for r in rows:
        cost = r.get("cost_usd")
        total += cost or 0
        minutes = f"{r['duration_s'] / 60:.1f}" if r.get("duration_s") else "-"
        peak = f"{(r.get('peak_context_tokens') or 0) // 1000}K" if r.get("peak_context_tokens") else "-"
        what = f"idea {str(r['issue'])[:8]}" if r.get("status_at_start") == run_log.IDEA else str(r["issue"])
        print(f"{r['id']:>4} {r['agent']:9} {what:>13} {r.get('iteration') or '-':>2} {_engine_of(r, 'model'):6} "
              f"{r.get('model') or '-':7} "
              f"{'yes' if r.get('resumed') else 'no':7} {(r.get('started_at') or '')[:16]:16} {minutes:>5} "
              f"{r.get('outcome') or 'running':12} {('$%.2f' % cost) if cost is not None else '-':>6} "
              f"{r.get('turns') if r.get('turns') is not None else '-':>5} {peak:>5}")
    print(f"\n{len(rows)} run(s), ${total:.2f} in total")
    return 0


def cmd_reset(args):
    """Give an issue a fresh iteration allowance after a human has looked at it."""
    agent = load_agents(args.agent)[0]
    before = sessions.get(agent.name, args.issue)
    fields = {"runs": 0, "auto_retries": 0, "conflict_attempts": 0, "ci_fix_attempts": 0}
    if args.model:
        fields["escalated"] = False
    sessions.update(agent.name, args.issue, **fields)
    print(f"#{args.issue}: runs {before.get('runs', 0)} -> 0 (limit {agent.max_iterations})"
          + ("; escalation cleared" if args.model else ""))
    return 0


def _since(text):
    """An ISO time prefix ("2026-10-31", "2026-10-31 18:00") as stored in the journal (T between date and time)."""
    return text.strip().replace(" ", "T") if text else None


def cmd_agamemnon_log(args):
    """Agamemnon's action journal, oldest first."""
    rows = agamemnon_journal.actions(since=_since(args.since), issue=args.issue)
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        print("no Agamemnon actions" + (f" since {args.since}" if args.since else ""))
        return 0
    for a in rows:
        undone = f"  [undone {a['undone_at']}: {a['undone_note']}]" if a["undone_at"] else ""
        print(f"{a['id']:>5}  {a['at']}  #{a['issue']} incident {a['incident']}  {a['verb']} "
              f"{json.dumps(a['args']) if a['args'] else ''}{undone}")
        print(f"       why: {a['why']}")
        print(f"       before: {json.dumps(a['state_before'])}  after: {json.dumps(a['state_after'])}")
        print(f"       undo: {a['undo_note'] or '-'}")
    return 0


def cmd_agamemnon_undo(args):
    """Undo one action, or every action since a time (newest first), where the state has not moved since."""
    if (args.id is None) == (args.since is None):
        raise TalosError("give an action id or --since <time>")
    undoer = agamemnon_undo.Undoer(*agamemnon_wiring.build())
    try:
        if args.id is not None:
            print(f"{args.id}: {undoer.undo(args.id)}")
        else:
            done = undoer.undo_since(_since(args.since))
            for action_id, note in done:
                print(f"{action_id}: {note}")
            if not done:
                print(f"nothing to undo since {args.since}")
    except agamemnon_undo.UndoRefused as e:
        print(f"refused: {e}", file=sys.stderr)
        return 1
    return 0


def cmd_clean(args):
    """Remove a finished issue's workspace (.runs/issue-N): its links, worktrees and folder; branches stay."""
    try:
        removed = workspaces.remove(WORKSPACE, args.issue, force=args.force)
    except workspaces.WorkspaceError as e:
        raise TalosError(str(e))
    print(f"#{args.issue}: workspace " + ("removed" if removed else "not found")
          + f" ({workspaces.path(WORKSPACE, args.issue)})")
    return 0


GC_LOCK = threading.Lock()


def free_docker(agent, tracker, dry_run=False):
    """Stop the test containers of idle issues (see lib/docker_free); with dry_run only list them.
    Returns [(issue, name, reason)]. Docker unreachable: nothing is stopped."""
    return _stop_containers(agent, "docker free", dry_run, lambda: docker_free.plan(
        WORKSPACE, sessions.all_entries(), tracker, testenv, agent.docker_stale_hours))


def free_idle(agent, dry_run=False):
    """Stop the test containers of issues with no Talos run for docker.idleTestContainerMinutes (see lib/docker_free);
    with dry_run only list them. Returns [(issue, name, reason)]. Docker unreachable: nothing is stopped."""
    return _stop_containers(agent, "idle containers", dry_run, lambda: docker_free.plan_idle(
        WORKSPACE, sessions.all_entries(), testenv, inuse, agent.docker_idle_minutes))


def pause_heaviest(agent):
    """docker pause the p4m test container using the most memory, when two or more run (see docker_free.heaviest).
    Returns the paused names ([] when none or docker can't be asked)."""
    names = docker_free.heaviest(docker_state.read())
    try:
        if names:
            docker_free.pause(names)
    except OSError as e:
        log(f"docker pause: {names} not paused: {e}", agent.name)
        return []
    return names


def unpause(agent, names):
    """docker unpause what pause_heaviest paused; raises OSError when docker can't be asked."""
    docker_free.unpause(names)


def _stop_containers(agent, what, dry_run, choose):
    """docker stop what choose() returns ([(issue, names, reason)]), logging each; [(issue, name, reason)]."""
    try:
        chosen = choose()
    except OSError as e:
        log(f"{what}: docker not reachable: {e}", agent.name)
        return []
    stopped = []
    for issue, names, reason in chosen:
        if not dry_run:
            try:
                docker_free.stop(names)
            except OSError as e:
                log(f"{what}: #{issue} not stopped: {e}", agent.name)
                continue
            log(f"{what}: stopped {', '.join(names)} of #{issue} ({reason})", agent.name)
        stopped += [(issue, name, reason) for name in names]
    return stopped


def gc_workspaces(dry_run=False, only=None):
    """Remove the workspaces and container leftovers of finished issues (see lib/workspace_gc)."""
    agents, trackers = {}, {}

    def agent_for(name):
        """The owning agent, or None when there is none or it cannot be loaded (status unknown, workspace kept)."""
        if not name:
            return None
        if name not in agents:
            try:
                agents[name] = load_agents(name)[0]
            except (TalosError, IndexError):
                agents[name] = None
        return agents[name]

    def tracker_for(agent):
        if agent.name not in trackers:
            trackers[agent.name] = Tracker(agent)
        return trackers[agent.name]

    with GC_LOCK:       # status events from every dispatcher share one gc; never two at once
        return _collect(agent_for, tracker_for, dry_run, only)


def _collect(agent_for, tracker_for, dry_run, only):
    results = workspace_gc.collect_all(
        WORKSPACE, sessions.all_entries(), agent_for, tracker_for,
        lambda i: workspace_gc.pr_merged(WORKSPACE, i), dry_run, only, container, testenv)
    if not dry_run:
        workspaces.prune(WORKSPACE)
        if only is None:                # shared by every workspace: only a full gc prunes them
            workspace_gc.prune_test_images(testenv)
    return results


def cmd_gc(args):
    """List (--dry-run) or remove the workspaces of issues that are done, closed, wont fix or merged."""
    results = gc_workspaces(args.dry_run)
    for issue, action, reason in results:
        print(f"#{issue}: {action} ({reason})")
    if not results:
        print("No workspaces.")
    if args.dry_run:
        agent = next(iter(load_agents()), None)
        for issue, name, reason in (free_docker(agent, Tracker(agent), dry_run=True) if agent else []):
            print(f"#{issue}: would-stop test container {name} ({reason}), when Docker is short of memory")
        for issue, name, reason in (free_idle(agent, dry_run=True) if agent else []):
            print(f"#{issue}: would-stop test container {name} ({reason})")
    return 0


def cmd_agents(args):
    """List the registry, with each agent's Gaia identity and projects resolved."""
    for agent in load_agents(args.agent):
        line = {"name": agent.name, "role": agent.role, "enabled": agent.enabled}
        try:
            tracker = Tracker(agent)
            line["gaiaUser"] = tracker.user_id()
            line["projects"] = tracker.project_ids()
        except TalosError as e:
            line["error"] = str(e)
        line.update(models={"default": agent.model_default, "byComplexity": agent.model_by_complexity,
                            "escalate": agent.model_escalate},
                    maxIterations=agent.max_iterations,
                    statuses=sorted(agent.actions), permissionMode=agent.permission_mode, dispatch=agent.dispatch)
        print(json.dumps(line, indent=2))
    return 0


def cmd_permissions(args):
    """What Talos' Claude runs used (their transcripts), against the agy permission profile of an issues agent."""
    projects = Path.home() / ".claude" / "projects"
    if not projects.is_dir():
        raise TalosError(f"no Claude transcripts at {projects}")
    inv = permission_inventory.scan(projects, WORKSPACE)
    if args.json:
        used = {p: len(i) for p, i in sorted(inv.issues.items()) if len(i) >= args.min_issues}
        print(json.dumps({"transcripts": inv.transcripts, "programs": used}, indent=1))
        return 0
    profile = agy_permissions.rules(WORKSPACE, tempfile.gettempdir(), coding=True)
    print("\n".join(permission_inventory.report(inv, lambda p: agy_permissions.allows(profile, p), args.min_issues)))
    return 0


def cmd_check(args):
    """Preflight: Claude CLI, Node listener dependencies, Hermes health, each agent's sign-in."""
    cfg = settings()
    ok = True

    def report(name, fn):
        nonlocal ok
        try:
            print(f"ok    {name}: {fn()}")
        except Exception as e:
            ok = False
            print(f"FAIL  {name}: {e}")

    report("claude", lambda: claude_bin(cfg.get("claudeBin")))
    agents = load_agents(args.agent)
    others = ({a.engine for a in agents} | {a.fallback_engine for a in agents if a.fallback_engine}
              | {name for name, cls in engines.ENGINES.items() if cfg.get(cls.config_key)}) - {engines.DEFAULT}
    for name in sorted(others):     # an engine is checked once an agent uses it or its binary is configured
        engine = engines.get(name)
        report(name, lambda e=engine: e.check(e.locate(cfg.get(e.config_key))))
    report("node", lambda: subprocess.run([cfg.get("nodeBin", "node"), "--use-system-ca", "-e",
                                           "require('socket.io-client');console.log(process.version)"],
                                          cwd=TALOS_DIR, capture_output=True, text=True, check=True).stdout.strip())
    report("listener", lambda: LISTENER.exists() or (_ for _ in ()).throw(TalosError("listen.js missing")))

    def hermes():
        with urllib.request.urlopen(cfg["hermesUrl"].rstrip("/") + "/health", timeout=5,
                                    context=ssl.create_default_context()) as r:
            return json.loads(r.read()).get("ok")
    report("hermes", hermes)
    if any(a.kind == "ideas" and ideas_setup.source(a) == "sim" for a in agents):
        def sim():
            url = ideas_setup.sim_settings(cfg)["url"].rstrip("/")
            with urllib.request.urlopen(url + "/health", timeout=5) as r:
                return f"{url} ok={json.loads(r.read()).get('ok')}"
        report("sim (ideas)", sim)
    for agent in agents:
        report(f"agent {agent.name}", lambda a=agent: f"Gaia user {Tracker(a).user_id()}")
        if agent.kind == "orchestrator":
            report(f"github {agent.name}", lambda a=agent: orchestrator_github.check_identity(
                load_agents(a.orchestration.worker)[0]))
    return 0 if ok else 1


def cmd_enroll(args):
    """Enroll Talos in Gaia as a runtime service client (no-op when it already holds a credential)."""
    identity = service_identity.ServiceIdentity.from_settings(settings())
    print(f"enrolling with Gaia {identity.gaia_url}")
    existing = identity.credential()
    credential = identity.ensure()
    if existing:
        print(f"already enrolled in {identity.gaia_url} as service client {credential['clientId']}")
    identity.token()
    print("service sign-in ok")
    return 0


def build_parser():
    p = argparse.ArgumentParser(prog="talos", description="Dispatch Projects4Me issues to headless Claude Code agents.")
    sub = p.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("run", help="listen to Hermes and dispatch assignments (until Ctrl+C)")
    sp.add_argument("--agent", help="only this agent")
    sp.add_argument("--dry-run", action="store_true", help="decide and log, but don't start Claude")
    sp.set_defaults(func=cmd_run)

    sp = sub.add_parser("enroll", help="enroll Talos in Gaia as a runtime service client (prints a code for an admin "
                                       "to approve, or uses TALOS_ENROLLMENT_TOKEN) and check its sign-in")
    sp.set_defaults(func=cmd_enroll)

    sp = sub.add_parser("dispatch", help="work one issue now, as if it had just been assigned (issue agents)")
    sp.add_argument("agent")
    sp.add_argument("issue", type=int)
    sp.add_argument("--dry-run", action="store_true")
    sp.add_argument("--engine", choices=sorted(engines.ENGINES),
                    help="run on this engine instead of the agent's (agent.json engine)")
    sp.set_defaults(func=cmd_dispatch)

    sp = sub.add_parser("idea-replay", help="replay an idea turn headless: a copy of the knowledge map, no Gaia "
                                            "writes, no Talos state; the writes go to replay.json")
    sp.add_argument("agent")
    sp.add_argument("idea", type=int)
    sp.add_argument("--upto", help="answer this message id (the idea as it stood then); default: the latest")
    sp.add_argument("--keep-map", action="store_true", help="keep the map copy beside replay.json")
    sp.set_defaults(func=cmd_idea_replay)

    sp = sub.add_parser("status", help="what is running now (issues and idea turns), with the live transcript's "
                                       "latest steps")
    sp.add_argument("--steps", type=int, default=10, help="how many recent steps to show (default 10)")
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("restart", help="restart the running Talos once idle: it takes no new work, lets the "
                                        "running work finish, then exits for its service to start it again")
    what = sp.add_mutually_exclusive_group(required=True)
    what.add_argument("--when-idle", action="store_true", help="drain, then restart")
    what.add_argument("--cancel", action="store_true", help="end a drain without restarting")
    sp.add_argument("--update-runtime", action="store_true",
                    help="with --when-idle: run `p4m runtime update` once drained, before the restart")
    sp.set_defaults(func=cmd_restart)

    sp = sub.add_parser("runs", help="per-run stats: model, outcome, cost of the run alone, turns, context size")
    sp.add_argument("--issue", type=int, help="only this issue")
    sp.add_argument("--limit", type=int, default=20)
    sp.set_defaults(func=cmd_runs)

    sp = sub.add_parser("reset", help="reset an issue's iteration count after a manual look")
    sp.add_argument("agent")
    sp.add_argument("issue", type=int)
    sp.add_argument("--model", action="store_true", help="also drop a past escalation (back to complexity/default)")
    sp.set_defaults(func=cmd_reset)

    sp = sub.add_parser("pause", help="stop an orchestrator (e.g. agamemnon) from assigning issues")
    sp.add_argument("agent")
    sp.set_defaults(func=cmd_pause)

    sp = sub.add_parser("resume", help="let a paused orchestrator assign issues again (clears its breaker)")
    sp.add_argument("agent")
    sp.set_defaults(func=cmd_resume)

    sp = sub.add_parser("agamemnon", help="Agamemnon's action journal: log and undo (see `aga`)")
    aga = sp.add_subparsers(dest="agamemnon_command", required=True)
    sp = aga.add_parser("log", help="the actions Agamemnon took, with the state before and after and the reasoning")
    sp.add_argument("--since", help="from this time (ISO, e.g. 2026-10-31 or '2026-10-31 18:00')")
    sp.add_argument("--issue", type=int, help="only this issue")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_agamemnon_log)
    sp = aga.add_parser("undo", help="undo an action, or all since a time (newest first); refused where the "
                                     "state has moved since")
    sp.add_argument("id", type=int, nargs="?", help="the action id (talos agamemnon log)")
    sp.add_argument("--since", help="undo every action from this time")
    sp.set_defaults(func=cmd_agamemnon_undo)

    sp = sub.add_parser("clean", help="remove a finished issue's workspace (.runs/issue-N); its branch stays")
    sp.add_argument("issue", type=int)
    sp.add_argument("--force", action="store_true", help="also when it has uncommitted changes (discards them)")
    sp.set_defaults(func=cmd_clean)

    sp = sub.add_parser("gc", help="remove the workspaces of finished issues (done, closed, wont fix, PR merged)")
    sp.add_argument("--dry-run", action="store_true", help="list what would be removed and what is kept")
    sp.set_defaults(func=cmd_gc)

    sp = sub.add_parser("agents", help="list registered agents")
    sp.add_argument("--agent")
    sp.set_defaults(func=cmd_agents)

    sp = sub.add_parser("permissions", help="the programs and places Talos' Claude runs used (from their "
                                            "transcripts), marked by whether agy's permission profile allows them")
    sp.add_argument("--min-issues", type=int, default=2, help="list programs used in at least this many issues")
    sp.add_argument("--json", action="store_true", help="print the programs as JSON (the test fixture's format)")
    sp.set_defaults(func=cmd_permissions)

    sp = sub.add_parser("check", help="preflight checks")
    sp.add_argument("--agent")
    sp.set_defaults(func=cmd_check)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except TalosError as e:
        print(f"talos {args.command}: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
