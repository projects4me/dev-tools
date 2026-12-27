"""Runs one headless Claude Code session for an agent and returns its JSON result.

A Runner is where the session runs: LocalRunner on this machine in the issue's workspace, ContainerRunner
(container.py) in a container on a Docker host. The agent's agent.json `runner` picks one; the dispatcher only
sees the interface."""

import glob
import json
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Optional
from datetime import datetime
from pathlib import Path

from . import runtime_hook, workspaces
from .memory import settings as memory_settings
from .config import CONTAINER_DIR, DEV_TOOLS, LOG_DIR, OUTCOME_SCHEMA, WORKSPACE, now_stamp


def merge_settings(*parts):
    """Claude settings dicts merged left to right; a nested dict merges key by key instead of being replaced."""
    merged = {}
    for part in parts:
        for key, value in part.items():
            if isinstance(value, dict) and isinstance(merged.get(key), dict):
                merged[key] = merge_settings(merged[key], value)
            else:
                merged[key] = value
    return merged


def with_allowed_commands(settings, commands):
    """`settings` with the agent's allowedCommands added to permissions.allow, after what the repo settings give
    (no duplicates). The settings given are not changed."""
    if not isinstance(commands, (list, tuple)) or not commands:
        return settings
    permissions = dict(settings.get("permissions") or {})
    allow = permissions.get("allow")
    allow = list(allow) if isinstance(allow, list) else []
    permissions["allow"] = allow + [c for c in commands if c not in allow]
    return {**settings, "permissions": permissions}


def build_command(claude, agent, model, session_id=None, new_session_id=None, limits=None, mcp=None, memory=None,
                  guard=None, extra_settings=None):
    """The `claude -p` argv. Kept separate so it can be checked without running anything.

    The prompt is not part of it: a Windows command line holds ~32k characters and a review-round prompt can be
    longer, so `run` sends the prompt on stdin (`claude -p` reads it there).

    A new session gets its id up front (new_session_id) so its live transcript can be found while it runs.
    `limits` is the run's (max turns, max budget USD) from policy.run_limits; None = the agent's maxTurns only.
    `mcp` is the agent's MCP config file (mcp.mcp_config); None = whatever the engineer registered.
    `memory` is the auto-memory folder the run shares with the workspace (memory.py); None = Claude's default.
    `guard` is the runtime copy the run must not change (runtime_hook.py); None = no hook.
    `extra_settings` is the issue repo's `repoSettings` entry (config.json); merged into --settings, nested dicts
    (e.g. env) merged key by key.
    """
    max_turns, max_budget = limits or (agent.max_turns, 0)
    with open(OUTCOME_SCHEMA, encoding="utf-8") as f:
        schema = json.dumps(json.load(f), separators=(",", ":"))
    cmd = [claude, "-p",
           "--model", model,
           "--output-format", "json",
           "--json-schema", schema,
           "--append-system-prompt", f"Your reviewer is {agent.reviewer_name}: they assign you work, answer "
                                     f"your questions and review and merge your PRs.\n\n{agent.role_prompt}",
           "--permission-mode", agent.permission_mode]
    if max_turns:
        cmd += ["--max-turns", str(max_turns)]
    if max_budget:
        cmd += ["--max-budget-usd", str(max_budget)]
    if agent.builtin_tools:
        cmd += ["--tools", agent.builtin_tools]
    if agent.allowed_tools:
        cmd += ["--allowedTools", *agent.allowed_tools]
    if agent.denied_tools:
        cmd += ["--disallowedTools", *agent.denied_tools]
    if mcp:
        cmd += ["--strict-mcp-config", "--mcp-config", str(mcp)]
    settings = merge_settings(extra_settings or {}, memory_settings(memory) if memory else {},
                              runtime_hook.settings(guard) if guard else {})
    settings = with_allowed_commands(settings, getattr(agent, "allowed_commands", None))
    if settings:
        cmd += ["--settings", json.dumps(settings, separators=(",", ":"))]
    if session_id:
        cmd += ["--resume", session_id]
    elif new_session_id:
        cmd += ["--session-id", new_session_id]
    return cmd


def _project_dirs():
    """Where Claude keeps transcripts: this user's ~/.claude, and the per-issue ~/.claude of container runs."""
    return [os.path.expanduser("~/.claude/projects/*"), str(CONTAINER_DIR / "*" / "claude" / "projects" / "*")]


def transcript(session_id):
    """The session's live transcript (<claude home>/projects/<workspace>/<id>.jsonl), or None."""
    if not session_id:
        return None
    found = [p for d in _project_dirs() for p in glob.glob(os.path.join(d, f"{session_id}.jsonl"))]
    return Path(max(found, key=os.path.getmtime)) if found else None


def transcript_for_issue(issue, max_age_hours=24):
    """Fallback for runs started without a known session id: the newest recent transcript whose
    opening prompt names the issue."""
    cutoff = time.time() - max_age_hours * 3600
    needle = f"issue #{issue} "
    found = []
    for path in (p for d in _project_dirs() for p in glob.glob(os.path.join(d, "*.jsonl"))):
        if os.path.getmtime(path) < cutoff:
            continue
        with open(path, encoding="utf-8", errors="replace") as f:
            head = "".join(line for _, line in zip(range(8), f))
        if needle in head:
            found.append(path)
    return Path(max(found, key=os.path.getmtime)) if found else None


def usage_since(path, since):
    """Token stats for the messages a run added to a transcript (a resumed transcript also holds earlier
    runs, so only messages at or after `since`, an aware datetime, count). Main session only; subagents
    are in the run's cost but not here."""
    stats = {"turns": 0, "input_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0,
             "output_tokens": 0, "peak_context_tokens": 0}
    if not path:
        return stats
    seen = {}
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("type") != "assistant" or not row.get("timestamp"):
                continue
            try:
                when = datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00"))
            except ValueError:
                continue
            if when < since:
                continue
            message = row.get("message") or {}
            seen[message.get("id") or id(row)] = message.get("usage") or {}  # streamed parts share an id
    for usage in seen.values():
        read = usage.get("cache_read_input_tokens", 0) or 0
        write = usage.get("cache_creation_input_tokens", 0) or 0
        fresh = usage.get("input_tokens", 0) or 0
        stats["turns"] += 1
        stats["input_tokens"] += fresh
        stats["cache_read_tokens"] += read
        stats["cache_write_tokens"] += write
        stats["output_tokens"] += usage.get("output_tokens", 0) or 0
        stats["peak_context_tokens"] = max(stats["peak_context_tokens"], read + write + fresh)
    return stats


def recent_steps(path, count=10):
    """The last tool calls and messages in a transcript, one short line each."""
    steps = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("type") != "assistant":
                continue
            when = (row.get("timestamp") or "")[11:19]
            for part in (row.get("message") or {}).get("content") or []:
                if part.get("type") == "tool_use":
                    inp = part.get("input") or {}
                    what = (inp.get("command") or inp.get("file_path") or inp.get("pattern")
                            or inp.get("skill") or inp.get("description") or "")
                    steps.append(f"{when} {part.get('name')}: {' '.join(str(what).split())[:110]}")
                elif part.get("type") == "text" and part.get("text", "").strip():
                    steps.append(f"{when} says: {' '.join(part['text'].split())[:110]}")
    return steps[-count:]


@dataclass
class Launch:
    """How `run` starts and reads an engine's CLI when it differs from `claude -p` (engines/): what goes on stdin, extra
    environment, how the output becomes the raw result, a hook for each stdout line while it runs, a time limit
    after which the process tree is killed, and a check that must pass before it starts."""
    stdin: Optional[Callable] = None        # prompt -> text on stdin (None = the prompt as it is)
    env: dict = field(default_factory=dict)
    read: Optional[Callable] = None         # (stdout, stderr, returncode) -> raw result (None = read_result)
    on_line: Optional[Callable] = None      # one stdout line, as the run prints it
    timeout: Optional[float] = None         # seconds (None = no limit)
    preflight: Optional[Callable] = None    # env -> None when the CLI can run, else why not


@dataclass
class Job:
    """One Claude run: the `claude -p` argv (build_command), its environment (this process's, the agent's GAIA_*
    sign-in, agent.json env and the test slot), the prompt and the issue and repo it is for; `launch` is the engine's
    Launch (None = claude -p's way) and `prepare(folder)` writes what the engine reads from the issue's workspace,
    once it exists and just before the run (None = nothing). Only LocalRunner runs a Launch or prepare: the engines
    that need them run on this machine only (Engine.local_only, checked when the agent loads)."""
    agent_name: str
    issue: int
    repo: str
    cmd: list
    env: dict
    prompt: str
    launch: Optional[Launch] = None
    prepare: Optional[Callable] = None


class Runner:
    """Where a job's Claude session runs. `execute` returns (result dict|None, log path) like `run`."""
    resumable = True      # keeps sessions between runs; False = each run starts cold (the catch-up prompt)

    def claude_bin(self, host_claude):
        """The claude binary to name in the argv: the host's (a ClaudeCli or a path), as it is now."""
        return os.fspath(host_claude)

    def mcp_config(self, host_mcp):
        """The MCP config file to name in the argv."""
        return host_mcp

    def memory_dir(self, host_memory):
        """The auto-memory folder to name in the argv (the workspace's, see memory.py), or None for Claude's own."""
        return host_memory

    def runtime_guard(self, host_runtime):
        """The runtime copy to guard with the PreToolUse hook (runtime_hook.py), or None when the run can't reach it."""
        return host_runtime

    def prepare(self, issue, repo):
        """Set up what the run works in before it starts; returns the issue's workspace folder, or None when the
        run has none on this machine. Raises workspaces.BranchCheckedOut when the branch is held elsewhere."""
        return None

    def run_folder(self, issue, repo):
        """The folder a run's engine files go in (Job.prepare), whether or not it exists yet; None when the run has
        none (it runs in the workspace root, or not on this machine)."""
        return None

    def execute(self, job):
        raise NotImplementedError


class LocalRunner(Runner):
    """On this machine, in the issue's own workspace (workspaces.py)."""

    def prepare(self, issue, repo):
        return self.workspace(issue, repo)[0] if workspaces.applies(repo) else None

    def run_folder(self, issue, repo):
        return workspaces.path(WORKSPACE, issue) if repo and workspaces.applies(repo) else None

    def execute(self, job):
        cwd, env = self.workspace(job.issue, job.repo)
        folder = self.run_folder(job.issue, job.repo)       # the workspace root (pr4m issues) gets no run files
        if job.prepare and folder:
            job.prepare(folder)
        if job.launch:
            return run(job.cmd, {**job.env, **env}, job.agent_name, job.issue, job.prompt, cwd=cwd, launch=job.launch)
        return run(job.cmd, {**job.env, **env}, job.agent_name, job.issue, job.prompt, cwd=cwd)

    @staticmethod
    def workspace(number, repo):
        """(cwd, env) for a run: the issue's own workspace with its repo as a git worktree, so runs on different
        issues never switch branches under each other. The workspace root repo (pr4m) has no worktree."""
        if not workspaces.applies(repo):
            return WORKSPACE, {}
        folder = workspaces.ensure(WORKSPACE, DEV_TOOLS, number, repo)
        return folder, workspaces.env(folder)


def for_agent(agent):
    """The runner agent.json's `runner` names (default local)."""
    if (agent.runner or {}).get("type", "local") == "container":
        from .container import ContainerRunner
        return ContainerRunner(agent)
    return LocalRunner()


def new_log(agent_name, issue):
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    return LOG_DIR / f"{agent_name}-{issue}-{now_stamp()}.json"


def run(cmd, env, agent_name, issue, prompt, cwd=None, launch=None):
    """Run Claude in cwd (the issue's workspace, see workspaces.py; default the workspace root), the prompt on
    stdin; keep the raw output in state/logs. `launch` is another engine's way to start and read its CLI (Launch).
    Returns (result dict|None, log path). The log path exists before launch, so a launch failure is written there."""
    log_path = new_log(agent_name, issue)
    launch = launch or Launch()
    env = {**env, **launch.env}
    if launch.preflight:
        problem = launch.preflight(env)
        if problem:
            log_path.write_text(f"--- not started ---\n{problem}\n", encoding="utf-8")
            return {"is_error": True, "subtype": "not ready", "result": problem}, log_path
    text = launch.stdin(prompt) if launch.stdin else prompt
    try:
        if launch.on_line or launch.timeout:
            stdout, stderr, code, timed_out = _stream(cmd, cwd or WORKSPACE, env, text, launch.on_line, launch.timeout)
        else:
            proc = subprocess.run(cmd, cwd=cwd or WORKSPACE, env=env, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", input=text)
            stdout, stderr, code, timed_out = proc.stdout, proc.stderr, proc.returncode, False
    except OSError as e:
        log_path.write_text(f"--- launch failed ---\n{e}\n", encoding="utf-8")
        return {"is_error": True, "subtype": "launch failed", "result": str(e)}, log_path
    with open(log_path, "w", encoding="utf-8") as f:
        f.write(stdout or "")
        if stderr:
            f.write("\n--- stderr ---\n" + stderr)
        if timed_out:
            f.write(f"\n--- killed after {launch.timeout:g}s ---\n")
    result = (launch.read or read_result)(stdout, stderr, code)
    if timed_out and (result is None or not result.get("structured_output")):
        result = {"is_error": True, "subtype": "timeout",
                  "result": f"the run did not finish within {launch.timeout:g}s and was stopped"}
    return result, log_path


def read_result(stdout, stderr, returncode):
    """`claude -p --output-format json`'s result: the last stdout line that is a JSON object with a session id; a
    failed process with none is an error result with the end of its output."""
    for line in reversed((stdout or "").strip().splitlines()):
        try:
            candidate = json.loads(line)
        except ValueError:
            continue
        if isinstance(candidate, dict) and "session_id" in candidate:
            return candidate
    if returncode != 0:
        return {"is_error": True, "subtype": f"exit {returncode}", "result": (stderr or stdout or "")[-1500:]}
    return None


def _stream(cmd, cwd, env, text, on_line, timeout):
    """Run cmd with `text` on stdin, calling on_line for each stdout line as it comes; kill its process tree after
    `timeout` seconds. Returns (stdout, stderr, returncode, timed_out)."""
    proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                            start_new_session=os.name != "nt")
    err = []
    timed_out = threading.Event()

    def feed():
        try:
            proc.stdin.write(text)
            proc.stdin.close()
        except OSError:
            pass        # it already exited; its output says why

    def expire():
        timed_out.set()
        _kill_tree(proc)

    threads = [threading.Thread(target=feed, daemon=True),
               threading.Thread(target=lambda: err.extend(proc.stderr), daemon=True)]
    for t in threads:
        t.start()
    timer = threading.Timer(timeout, expire) if timeout else None
    if timer:
        timer.daemon = True
        timer.start()
    out = []
    with proc:                  # closes the pipes once it has exited
        try:
            for line in proc.stdout:
                out.append(line)
                if on_line:
                    try:
                        on_line(line)
                    except Exception:   # noqa: BLE001  (a bookkeeping hook never stops the run)
                        pass
            code = proc.wait()
        finally:
            if timer:
                timer.cancel()
            _kill_tree(proc)    # what it started and left running, or all of it when the loop raised
        for t in threads:
            t.join(timeout=5)
    return "".join(out), "".join(err), code, timed_out.is_set()


def _kill_tree(proc):
    """End the process and its children (the MCP servers and shells it started). On POSIX the process group outlives
    its leader, so children left behind after a normal exit are ended too."""
    if os.name == "nt":
        if proc.poll() is not None:
            return
        try:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
        except OSError:         # no taskkill: end the process itself at least
            proc.kill()
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def context_pack(number, repo, folder, timeout=300):
    """`ai context <issue> --repo <repo>` built in the issue's workspace folder (so it describes the branch's code);
    "" when it can't be built (the run goes on without it). The timeout covers Gaia's part too, up to nine gaia-dev
    calls in throwaway containers."""
    started = time.monotonic()
    try:
        r = subprocess.run([sys.executable, str(DEV_TOOLS / "ai" / "ai.py"), "context", str(number), "--repo", repo],
                           cwd=folder, env={**os.environ, **workspaces.env(folder)},
                           capture_output=True, text=True, encoding="utf-8", errors="replace",
                           stdin=subprocess.DEVNULL, timeout=timeout)
    except subprocess.TimeoutExpired:
        print(f"talos: no {repo} context pack for #{number}: ai context still running after "
              f"{time.monotonic() - started:.0f}s (limit {timeout}s)", file=sys.stderr)
        return ""
    except OSError as e:
        print(f"talos: no {repo} context pack for #{number}: {e}", file=sys.stderr)
        return ""
    if r.returncode != 0:
        print(f"talos: no {repo} context pack for #{number}: ai context exit {r.returncode}", file=sys.stderr)
        return ""
    return r.stdout
