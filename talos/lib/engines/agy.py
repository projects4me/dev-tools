"""Google Antigravity (`agy -p`, a Gemini Team subscription) as an Engine, for issue and record runs on this machine.

What agy does differently from `claude -p` (recorded in tests/fixtures/agy/README.md, adt-5828):
- the prompt goes on stdin as one stream-json message (`-p=`: a bare `-p` would take the next flag as the prompt), and
  agy has no --append-system-prompt, so the role prompt leads a new conversation's prompt;
- a new conversation can't be given an id: it comes in the stream's `init` event (Launch.on_line);
- no turn or cost cap: the agent's turn cap becomes a --print-timeout, and the process runs under a hard timeout too,
  because agy waits forever for a sign-in it can't get;
- agy signs in from its token file only when it sees an SSH session, so the run gets SSH_CONNECTION and
  `agy login --status` is checked before each run;
- permissions are --settings rules (command(<prefix>), mcp(<server>/<tool>)) translated from allowedTools and
  deniedTools; a tool agy denied ends the run SUCCESS with `denied_actions`, which is a blocked outcome here;
- the result has no cost (its tokens are priced from config `agyPrices` instead, prices.py), `status` instead of
  is_error, and a machine-readable `AGY_ERROR:` line on stderr.
The workspace files agy reads (.agents/: MCP servers, hooks, skills) are prepared elsewhere (adt-5831).
"""

import html
import json
import os
import re
import shutil
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path

from .. import agy_guard, agy_permissions, agy_workspace, memory
from .. import prices
from ..config import OUTCOME_SCHEMA, WORKSPACE, TalosError
from ..mcp import SEARCH, SEARCH_RULE, search_server
from ..runner import Launch
from .agy_events import FILE_TOOLS, AgyEvents
from .base import Engine

DEFAULT_MODEL = "gemini-4-neon-high"        # agy's own default
SSH_CONNECTION = "127.0.0.1 1 127.0.0.1 22"     # any value: agy then reads its token file (no keyring on this host)
MINUTES_PER_TURN = 1        # the agent's turn cap, as agy's --print-timeout
NO_CAP_MINUTES = 240        # --print-timeout when the agent has no turn cap
GRACE_SECONDS = 300         # the hard timeout's margin over --print-timeout, for agy to return its partial result
LOGIN_TIMEOUT_SECONDS = 30
BRAIN = Path.home() / ".gemini" / "antigravity-cli" / "brain"
TRANSCRIPTS = ("transcript_full.jsonl", "transcript.jsonl")
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
NO_RULE = {"Read", "Grep", "Glob", "Agent", "Skill", "ToolSearch", "TodoWrite", "Task"}   # no agy permission needed
LIMIT_STATUSES = {"RESOURCE_EXHAUSTED"}
LIMIT_REASON = re.compile(r"quota|rate.?limit|resource.?exhausted|usage.?limit", re.I)
PRICES_KEY = "agyPrices"         # config: model -> USD per million input, output and cacheRead tokens
DENIED_NOTICE = "auto-denied"       # agy's stderr hint when it denied a tool it could not ask about


def agy_bin(configured=None):
    """The agy CLI: config value, then PATH."""
    if configured:
        if not Path(configured).exists():
            raise TalosError(f"agyBin '{configured}' does not exist")
        return configured
    found = shutil.which("agy")
    if not found:
        raise TalosError("Antigravity CLI (agy) not found: set agyBin in dev-tools/talos/config.json")
    return found


def allowed_commands(agent):
    """The commands the agent's own rules let an agy run start (its Bash(...) rules and allowCommands), or None
    when a plain Bash rule lets it run any."""
    rules = [r for r in permission_rules(agent.allowed_tools)[0] if r.startswith("command(")]
    if "command(*)" in rules:
        return None
    return list(dict.fromkeys([r[len("command("):-1] for r in rules] + list(agent.allow_commands or ())))


def commands_note(agent):
    """What a streamed agy turn is told about shell commands, or None for an agent that may run any: agy cancels
    a command no rule names and, headless, ends the turn (a guard hook denial, by contrast, comes back to the
    model)."""
    commands = allowed_commands(agent)
    if commands is None:
        return None
    listed = ", ".join(f"`{c}`" for c in commands) or "none"
    return (f"Shell commands: only these run here: {listed} (every part of a chain must be one of them). agy "
            f"refuses any other command, and that ends your turn with no reply; a subagent you start has the same "
            f"limit. Read and find files yourself with your file tools instead ({', '.join(FILE_TOOLS)}: whichever "
            f"you have).")


def permission_rules(tools):
    """(agy rules, tools with no translation) for Claude tool rules such as Bash(git diff:*), mcp__gaia, WebFetch.
    Tools agy needs no rule for (reads, and edits under --mode accept-edits) give none."""
    rules, skipped = [], []
    for tool in tools or []:
        tool = str(tool).strip()
        bash = re.fullmatch(r"Bash\((.+?)(?::\*|\s\*|\*)?\)", tool)
        if bash:
            rules.append(f"command({bash.group(1).strip()})")
        elif tool == "Bash":
            rules.append("command(*)")
        elif tool.startswith("mcp__"):
            parts = tool.split("__")
            server, name = parts[1], "__".join(parts[2:]) or "*"
            rules.append(f"mcp({server}/{name})")
        elif tool == "WebFetch":
            rules.append("read_url(*)")
        elif tool.startswith("WebFetch(domain:"):
            rules.append(f"read_url({tool[len('WebFetch(domain:'):-1]})")
        elif tool in NO_RULE or tool in EDIT_TOOLS:
            continue
        else:
            skipped.append(tool)
    return rules, skipped


def permission_args(agent):
    """The --mode and --settings flags for the agent's tool policy."""
    cmd = []
    if EDIT_TOOLS & set(agent.allowed_tools or []) or agy_guard.scoped_writes(agent.allowed_tools) \
            or agent.permission_mode in ("acceptEdits", "auto", "bypassPermissions"):
        cmd += ["--mode", "accept-edits"]
    allow, _ = permission_rules(agent.allowed_tools)
    own = [r[len("command("):-1] for r in allow if r.startswith("command(")]
    profile = agy_permissions.rules(WORKSPACE, tempfile.gettempdir(), own, coding=agent.kind == "issues",
                                    extra=agent.allow_commands)
    allow += [r for r in profile if r not in allow]
    if may_search(agent) and SEARCH_RULE not in allow:
        allow.append(SEARCH_RULE)           # the search server prepare adds
    deny, _ = permission_rules(agent.denied_tools)
    permissions = {k: v for k, v in (("allow", allow), ("deny", deny)) if v}
    if permissions:
        cmd += ["--settings", json.dumps({"permissions": permissions}, separators=(",", ":"))]
    return cmd


def may_search(agent):
    """True when the agent's runs get the code search server (search-mcp) and the rule that allows it: prepare and
    permission_args both ask this. Not for an agent with Read(<glob>) denials: the server doesn't keep them (the
    guard hook keeps them for agy's own tools)."""
    return not any(agy_guard.READ.fullmatch(str(t).strip()) for t in agent.denied_tools or [])


def unsupported_denials(tools, guarded=False):
    """Why agy can't run with these deniedTools (some have no agy rule, so agy would allow them), else None.
    `guarded`: the run folder has the guard hook with the agent's rules, which keeps the path and write denials
    (agy_guard.covered)."""
    _, skipped = permission_rules(tools)
    lost = skipped + [str(t).strip() for t in tools or [] if str(t).strip() in NO_RULE | EDIT_TOOLS]
    if guarded:
        kept = set(agy_guard.covered(tools))
        lost = [t for t in lost if t not in kept]
    if not lost:
        return None
    return f"agy has no permission rule for deniedTools {', '.join(lost)}, so it would allow them; " \
           f"remove them from the agent's deniedTools or run it on Claude"


def unguarded_scope(allowed, guarded):
    """Why agy can't run an agent whose writes are scoped to paths (Edit(<path>)) without the guard hook: its
    accept-edits mode would let them through anywhere."""
    if agy_guard.scoped_writes(allowed) and not guarded:
        scoped = ", ".join(t for t in allowed if agy_guard.SCOPED.fullmatch(str(t).strip()))
        return f"agy would let {scoped} write anywhere: the run has no folder for the guard hook that keeps it to " \
               f"those paths; run it on Claude"
    return None


def rules_problem(agent, folder):
    """Why `agent` can't run in `folder`: a denial or a scoped write that neither agy nor the folder's guard rules
    keep (None: it can)."""
    kept = guarded(folder, agent)
    return unsupported_denials(agent.denied_tools, kept) or unguarded_scope(agent.allowed_tools, kept)


def guarded(folder, agent):
    """True when the run folder's rules file (written by AntigravityEngine.prepare) holds this agent's rules, so a
    file left from another agent's run doesn't count."""
    if not folder:
        return False
    try:
        content = agy_guard.read_rules(agy_guard.rules_path(folder))
    except (OSError, ValueError):
        return False
    wanted = agy_guard.rules(agent.allowed_tools, agent.denied_tools)
    return all(content.get(k) == wanted[k] for k in wanted)


def model_slug(name):
    """An agy model slug: an agent's gemini-* setting as it is, a Claude model name (a run switched to agy) the
    default."""
    return name if owns_model(name) else DEFAULT_MODEL


def owns_model(name):
    return str(name or "").startswith("gemini")


def print_timeout_minutes(limits):
    return limits.max_turns * MINUTES_PER_TURN if limits and limits.max_turns else NO_CAP_MINUTES


def run_env():
    return {"SSH_CONNECTION": SSH_CONNECTION}


def login_problem(binary, env):
    """None when `agy login --status` says agy is signed in with `env`, else why it can't run."""
    try:
        r = subprocess.run([os.fspath(binary), "login", "--status"], env=env, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, timeout=LOGIN_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        return f"agy login --status did not answer within {LOGIN_TIMEOUT_SECONDS}s"
    except OSError as e:
        return f"agy could not be started: {e}"
    if r.returncode != 0:
        said = " ".join((r.stderr or r.stdout or "").split())[:300]
        return f"agy is not signed in (agy login --status exit {r.returncode}{': ' + said if said else ''}); " \
               f"run `agy login` as the user Talos runs as"
    return None


def stdin_message(text):
    """The one stream-json user message agy -p= --input-format stream-json reads."""
    return json.dumps({"event": "user", "message": {"content": text}}) + "\n"


def session_from_line(line):
    """The conversation id an `init` stream event announces, else None."""
    try:
        event = json.loads(line)
    except ValueError:
        return None
    if isinstance(event, dict) and event.get("event") == "init":
        return event.get("conversation_id") or None
    return None


def agy_error(stderr):
    """The `AGY_ERROR: {...}` line on stderr, parsed, or None."""
    for line in reversed((stderr or "").splitlines()):
        if line.startswith("AGY_ERROR:"):
            try:
                value = json.loads(line[len("AGY_ERROR:"):])
            except ValueError:
                return None
            return value if isinstance(value, dict) else None
    return None


def read_output(stdout, stderr, returncode):
    """agy's raw result: the stream's `result` event (or a --output-format json object), with the stderr AGY_ERROR
    and whether stderr said a tool was auto-denied. A failed process with no result is an ERROR result."""
    found = None
    for line in reversed((stdout or "").strip().splitlines()):
        try:
            candidate = json.loads(line)
        except ValueError:
            continue
        if not isinstance(candidate, dict):
            continue
        if candidate.get("event") == "result" and isinstance(candidate.get("result"), dict):
            found = candidate["result"]
            break
        if "status" in candidate and "conversation_id" in candidate:
            found = candidate
            break
    if found is None:
        if returncode == 0:
            return None
        found = {"conversation_id": "", "status": "ERROR", "error": (stderr or stdout or "")[-1500:]}
    return {**found, "exit_code": returncode, "agy_error": agy_error(stderr),
            "denied_notice": DENIED_NOTICE in (stderr or ""), "denied_steps": agy_permissions.denied_steps(stdout)}


def normalise(raw):
    """agy's raw result as the `claude -p` result dict policy.read_outcome reads. Talos' own error results (no
    `status`) pass as they are."""
    if raw is None or "status" not in raw:
        return raw
    error = raw.get("agy_error") or {}
    out = {"session_id": raw.get("conversation_id") or None, "total_cost_usd": None,
           "num_turns": raw.get("num_turns"), "usage": raw.get("usage"),
           "result": raw.get("response") if raw.get("status") == "SUCCESS" else failure_text(raw, error),
           "agy_status": raw.get("status"), "finished_reason": raw.get("finished_reason"), "agy_error": error or None}
    if raw.get("status") != "SUCCESS":
        if raw.get("finished_reason") == "print_timeout" or error.get("reason") == "print_timeout":
            return {**out, "is_error": True, "subtype": "error_time_budget"}
        return {**out, "is_error": True, "subtype": raw.get("finished_reason") or "error"}
    denied = raw.get("denied_actions") or []
    if (denied or raw.get("denied_notice")) and not raw.get("structured_output"):
        names = ", ".join(sorted({str(d.get("display_name") or d.get("action") or "?") for d in denied})) or "a tool"
        steps = raw.get("denied_steps") or []
        what = "; ".join(steps) if steps else names
        listed = "".join(f"<li><code>{html.escape(s)}</code></li>" for s in steps)
        return {**out, "is_error": False, "subtype": "success", "denied_actions": denied, "structured_output": {
            "outcome": "blocked", "summary": f"agy denied {what}: no permission rule allows it",
            "comment": f"<p>agy denied {html.escape(names)} because no permission rule allows it, so the run stopped "
                       f"without finishing.</p>{f'<ul>{listed}</ul>' if listed else ''}<p>Add the program to "
                       f"<code>engines.agy.allowCommands</code> in the agent's settings (or to the profile in "
                       f"<code>talos/lib/agy_permissions.py</code>; <code>talos permissions</code> lists what runs "
                       f"use) and assign the issue back.</p>"}}
    return {**out, "is_error": False, "subtype": "success", "structured_output": raw.get("structured_output")}


def failure_text(raw, error):
    """What a failed run's result says: agy's error first (with its error id), then the agent's last reply, which on
    its own reads like progress (#5735 ended on a 404 after "Waiting for the tests to finish")."""
    text = str(raw.get("error") or error.get("short_error") or "")
    if error.get("error_id"):
        text += f" (error id {error['error_id']})"
    reply = (raw.get("response") or "").strip()
    if reply:
        text = f"{text}\nLast reply: {reply}" if text else reply
    return text


def transcript(session_id):
    """The conversation's transcript under ~/.gemini/antigravity-cli/brain, or None."""
    if not session_id:
        return None
    logs = BRAIN / session_id / ".system_generated" / "logs"
    for name in TRANSCRIPTS:
        if (logs / name).is_file():
            return logs / name
    return None


def _rows(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                yield row


def _when(row):
    try:
        return datetime.fromisoformat(str(row.get("created_at")).replace("Z", "+00:00"))
    except ValueError:
        return None


def usage_since(path, since):
    """Token stats (runner.usage_since's keys) of the PLANNER_RESPONSE rows at or after `since`. agy reports no cache
    writes."""
    stats = {"turns": 0, "input_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0,
             "output_tokens": 0, "peak_context_tokens": 0}
    if not path:
        return stats
    for row in _rows(path):
        when = _when(row)
        if row.get("type") != "PLANNER_RESPONSE" or when is None or when < since:
            continue
        fresh, read = row.get("input_tokens", 0) or 0, row.get("cache_read_tokens", 0) or 0
        stats["turns"] += 1
        stats["input_tokens"] += fresh
        stats["cache_read_tokens"] += read
        stats["output_tokens"] += row.get("output_tokens", 0) or 0
        stats["peak_context_tokens"] = max(stats["peak_context_tokens"], fresh + read)
    return stats


def recent_steps(path, count=10):
    """The last tool calls and replies in an agy transcript, one short line each."""
    steps = []
    for row in _rows(path):
        if row.get("type") != "PLANNER_RESPONSE":
            continue
        when = str(row.get("created_at") or "")[11:19]
        for call in row.get("tool_calls") or []:
            args = call.get("args") or {}
            what = (args.get("CommandLine") or args.get("AbsolutePath") or args.get("TargetFile")
                    or args.get("Query") or args.get("toolSummary") or "")
            steps.append(f"{when} {call.get('name')}: {' '.join(str(what).split())[:110]}")
        if str(row.get("content") or "").strip():
            steps.append(f"{when} says: {' '.join(str(row['content']).split())[:110]}")
    return steps[-count:]


def read_limit(result, now):
    """(True, None) when agy stopped on its quota or a rate limit (AGY_ERROR status or reason); agy gives no reset
    time for a business account (its usage buckets are empty), so the caller backs off."""
    if not isinstance(result, dict) or not result.get("is_error"):
        return False, None
    error = result.get("agy_error") or {}
    if error.get("status") in LIMIT_STATUSES or LIMIT_REASON.search(str(error.get("reason") or "")):
        return True, None
    if LIMIT_REASON.search(str(result.get("finished_reason") or "")):
        return True, None
    return False, None


class AntigravityEngine(Engine):
    name = "agy"
    label = "Antigravity (agy)"
    config_key = "agyBin"
    kinds = ("issues", "ideas", "orchestrator")        # events stay on Claude
    local_only = True
    names_sessions = True
    needs_run_folder = True
    folder_entries = (agy_workspace.AGENTS_DIR, agy_workspace.AGENTS_FILE)

    def locate(self, configured=None):
        return agy_bin(configured)

    def model(self, name):
        return model_slug(name)

    def owns_model(self, name):
        return owns_model(name)

    def describe_limits(self, limits):
        text = f"{print_timeout_minutes(limits)}m print timeout"
        if limits.max_turns:
            text += f" in place of the {limits.max_turns}-turn cap"
        if limits.max_budget_usd:
            text += f"; the ${limits.max_budget_usd:g} budget cap does not apply to agy"
        return text

    def command(self, binary, agent, model, session_id=None, new_session_id=None, limits=None, **_claude_only):
        """The `agy -p` argv. new_session_id, mcp, memory, guard and extra_settings are Claude's: agy takes its MCP
        servers and hooks from the workspace's .agents/ files and names a new conversation itself."""
        cmd = [os.fspath(binary), "-p=", "--input-format", "stream-json", "--output-format", "stream-json",
               "--json-schema", str(OUTCOME_SCHEMA), "--model", model_slug(model),
               "--print-timeout", f"{print_timeout_minutes(limits)}m"]
        cmd += permission_args(agent)
        if session_id:
            cmd += ["--conversation", session_id]
        return cmd

    def prepare(self, folder, agent, mcp=None, runtime=None):
        """Write agy's files into the run folder (agy_workspace.py): the agent's MCP servers from its MCP config
        file plus the code search server (may_search), the guard hook for the runtime copy with the agent's
        rules, AGENTS.md, skills, rules and memory."""
        servers = json.loads(Path(mcp).read_text(encoding="utf-8")).get("mcpServers", {}) if mcp else {}
        rules = agy_guard.rules(agent.allowed_tools, agent.denied_tools)
        if may_search(agent):
            servers = {**servers, SEARCH: search_server(folder)}
        agy_workspace.prepare(WORKSPACE, folder, runtime, servers, memory_dir=memory.folder(WORKSPACE),
                              guard_rules=rules if rules["readDeny"] or rules["writeAllow"] else None)

    def launch(self, binary, agent, limits, session_id=None, on_session=None, workspace=None):
        lead = None if session_id else (f"Your reviewer is {agent.reviewer_name}: they assign you work, answer your "
                                        f"questions and review and merge your PRs.\n\n{agent.role_prompt}")

        def stdin(prompt):
            return stdin_message(f"{lead}\n\n---\n\n{prompt}" if lead else prompt)

        def on_line(line):
            found = session_from_line(line)
            if found and on_session:
                on_session(found)

        return Launch(stdin=stdin, env=run_env(), read=read_output, on_line=on_line,
                      timeout=print_timeout_minutes(limits) * 60 + GRACE_SECONDS,
                      preflight=lambda env: rules_problem(agent, workspace) or login_problem(binary, env))

    def single_command(self, binary, model, limits, role_prompt, schema_file, program):
        """No budget cap (agy reports no cost) and the role prompt leads the prompt (single_launch); the one rule
        lets `program` run, and agy denies anything else."""
        allow, _ = permission_rules([f"Bash({program}:*)"])
        return [os.fspath(binary), "-p=", "--input-format", "stream-json", "--output-format", "stream-json",
                "--json-schema", str(schema_file), "--model", model_slug(model),
                "--print-timeout", f"{print_timeout_minutes(limits)}m",
                "--settings", json.dumps({"permissions": {"allow": allow}}, separators=(",", ":"))]

    def single_launch(self, binary, role_prompt, limits):
        return Launch(stdin=lambda prompt: stdin_message(f"{role_prompt}\n\n---\n\n{prompt}"), env=run_env(),
                      read=read_output, timeout=print_timeout_minutes(limits) * 60 + GRACE_SECONDS,
                      preflight=lambda env: login_problem(binary, env))

    def check(self, binary):
        problem = login_problem(binary, {**os.environ, **run_env()})
        if problem:
            raise TalosError(problem)
        return f"{binary}, signed in"

    def stream_command(self, binary, agent, model, system_prompt, session_id=None, bare=False, workspace=None,
                       **_claude_only):
        """The streamed (ideas agent) argv: no outcome schema, and no tool rule at all for a bare run (agy denies
        what no rule allows). The role prompt leads the first message (stream_stdin), so system_prompt, and the
        Claude-only mcp and new_session_id, are not used here. A denial neither agy nor the guard hook in the
        turn's prepared folder (`workspace`) keeps is refused."""
        if not bare:
            problem = rules_problem(agent, workspace)
            if problem:
                raise TalosError(problem)
        cmd = [os.fspath(binary), "-p=", "--input-format", "stream-json", "--output-format", "stream-json",
               "--model", model_slug(model), "--print-timeout", f"{NO_CAP_MINUTES}m"]
        if not bare:
            cmd += permission_args(agent)
        if session_id:
            cmd += ["--conversation", session_id]
        return cmd

    def stream_stdin(self, prompt, system_prompt, resuming, agent=None):
        """The first message leads with the role prompt and, for an agent with tools, the commands it may run (agy
        ends the turn on any other, commands_note)."""
        if resuming:
            return stdin_message(prompt)
        note = commands_note(agent) if agent else None
        lead = f"{system_prompt}\n\n{note}" if note else system_prompt
        return stdin_message(f"{lead}\n\n---\n\n{prompt}")

    def refused(self, result):
        denied = result.get("denied") or []
        if not denied:                      # a refusal always cuts the turn off, even after some text
            return None
        steps = result.get("refused_steps") or []
        what = "; ".join(steps) if steps else ", ".join(dict.fromkeys(denied)) + (
            f" (its last step: {result['last_step']})" if result.get("last_step") else "")
        return f"agy refused {what}, which no permission rule allows, and stopped the turn."

    def denied_retry(self, agent, result):
        refused = self.refused(result)
        if not refused:
            return None
        note = commands_note(agent)
        return " ".join(filter(None, ("[Note from Talos]", refused, note,
                                      "Carry on with the engineer's request and reply.")))

    def stream_parser(self):
        return AgyEvents().events

    def result(self, raw):
        return normalise(raw)

    def usage(self, session_id, since):
        return usage_since(transcript(session_id), since)

    def transcript(self, session_id):
        return transcript(session_id)

    def recent_steps(self, path, count=10):
        return recent_steps(path, count)

    def read_limit(self, result, now):
        return read_limit(result, now)

    def notional_cost(self, model, stats):
        return prices.notional_cost(prices.table(PRICES_KEY), model, stats)
