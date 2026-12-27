"""Agent registry: one folder per agent under agents/, each with agent.json and its role prompt."""

import json
import os
import sys
import dataclasses
from dataclasses import dataclass, field
from typing import NamedTuple

from . import agent_spec, engines
from .pool import Limits
from .config import AGENTS_DIR, DEV_TOOLS, LOCAL_DIR, TalosError, log

sys.path.insert(0, str(DEV_TOOLS / "installer"))
import testslots  # noqa: E402  (stdlib only: the slot count p4m uses)


def installed_test_slots():
    """Number of test slots p4m provides: TEST_SLOTS from p4m.env (the real environment wins)."""
    cfg = {}
    try:
        lines = (LOCAL_DIR / "p4m.env").read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for line in lines:
        key, sep, value = line.strip().partition("=")
        if sep and not key.startswith("#"):
            cfg[key.strip()] = value.strip().strip('"').strip("'")
    if "TEST_SLOTS" in os.environ:
        cfg["TEST_SLOTS"] = os.environ["TEST_SLOTS"]
    return testslots.slot_count(cfg)


@dataclass
class Action:
    """What an agent does when handed an issue in a given status."""
    prompt: str
    resume: bool = False


AUTO_RETRY_REASONS = ("turn_budget", "cost_budget", "interrupted", "branch_checked_out", "talos_error")
PARKED_STATUSES = ("deferred",)     # issues set aside on purpose: they hold no files, so they never hold an issue
OVERLAP_IGNORE = ("docs/*",)       # generated files (Gaia's API docs): two issues regenerating them merge fine
AGA_MODELS = {"default": "sonnet", "merge_conflict": "opus"}   # triage session model per incident type


@dataclass
class Orchestration:
    """What an orchestrator agent (kind orchestrator) feeds its worker agent; no Claude runs of its own."""
    worker: str                         # the issues agent it feeds (e.g. "odysseus")
    milestone_prefix: str = "aga-"      # only milestones whose name starts with this (any case)
    owners: list = field(default_factory=list)   # Gaia user ids whose issues it may assign (empty = worker's handoffTo)
    stranded_minutes: float = 15        # a ready issue assigned to the worker, idle this long, is given back to it
    max_in_flight: int = 0              # issues assigned to the worker at once (0 = the worker's maxParallel)
    sweep_minutes: float = 5            # periodic sweep, besides the event-driven ones
    debounce_seconds: float = 5         # wait after a Hermes event before sweeping, so a burst gives one sweep
    auto_retry_reasons: tuple = AUTO_RETRY_REASONS   # handback reason codes that are restarted automatically
    max_auto_retries: int = 2           # automatic restarts per issue (cleared by `talos reset`)
    fail_streak_limit: int = 3          # consecutive failed or blocked handbacks before it pauses itself
    auto_merge_milestones: tuple = ()   # milestones (exact name, any case) whose PRs it merges itself, as
                                        # read at startup
    max_auto_merges_per_day: int = 5    # automatic merges per day; past it, PRs go to the reviewer
    auto_merge_wait_minutes: float = 60  # how long a still-pending merge gate (CI) is waited for
    ci_rerun_attempts: int = 3          # re-runs of a failed CI per PR head before it goes to the reviewer
    ci_rerun_errors: int = 2            # failing re-run commands per head before it goes to the reviewer
    max_conflict_attempts: int = 1      # merge-conflict resolutions per issue handed to the worker (0 = none)
    max_ci_fix_attempts: int = 3        # CI fixes per issue handed to the worker by the merge sweep (0 = none)
    overlap_parked_statuses: tuple = PARKED_STATUSES   # statuses of issues set aside: they never hold an issue
    overlap_ignore: tuple = OVERLAP_IGNORE   # globs of files that never hold an issue (generated, additive registries)
    aga_max_actions: int = 5            # `aga` actions per incident (reads don't count)
    aga_wait_max_minutes: float = 30    # the longest `aga wait-for` waits
    aga_poll_seconds: float = 30        # how often `aga wait-for` looks again
    aga_hold_until_hour: int = 6        # `aga hold-until-tomorrow` gives the issue back at this hour (local time)
    aga_file_bugs_per_day: int = 3      # Bugs `aga file-bug` files in a day (links to an open one don't count)
    aga_triage: bool = False            # run a triage session for incidents in the premise instead of telling the owner
    aga_models: dict = field(default_factory=lambda: dict(AGA_MODELS))   # incident type (or "default") -> model
    aga_max_turns: int = 40             # turns per triage session
    aga_max_cost_usd: float = 2         # cost per triage session (USD)
    aga_daily_cost_usd: float = 10      # all triage sessions in a day (USD); past it, incidents go to the owner
    aga_sessions_per_type: int = 1      # triage sessions per issue and incident type; the next one goes to the owner


@dataclass
class Agent:
    name: str
    display_name: str
    role: str
    gaia_env: str
    projects: dict                      # project name -> repo folder
    accept_from: list                   # Gaia user ids allowed to hand this agent work
    handoff_to: str                     # Gaia user id that gets questions, blockers and failures
    milestones: list                    # empty = any milestone
    actions: dict                       # status name -> Action
    statuses: dict                      # outcome -> status the issue is moved to on hand-off
    model_default: str
    model_escalate: str
    model_by_complexity: dict           # issue complexity ('simple'/'complex') -> model
    permission_mode: str
    allowed_tools: list
    max_iterations: int                 # Claude runs per issue before it needs a human (0 = no limit)
    role_prompt: str
    reviewer_name: str = "your reviewer"   # the engineer this copy of Talos works for
    enabled: bool = True
    pickup_status: str = None           # status set when Talos starts work on an issue (None = leave it)
    resume_max_idle_minutes: int = 55   # resume a session only if its last run ended this recently (0 = always)
    dependency_done_statuses: tuple = ("done", "closed")   # statuses a blocking issue must be in (any case)
    max_turns: int = 0                  # turns per run before Claude stops and the issue goes back (0 = no limit)
    limit_comment_hours: float = 1.0    # comment on the issue when a Claude usage-limit pause lasts longer than this
    kind: str = "issues"                # "issues": works assigned issues; "ideas": brainstorms ideas (Gaia, or the sim);
                                        # "orchestrator": assigns issues to another agent (no Claude runs);
                                        # "events": runs once per Hermes event (triggers)
    events: list = field(default_factory=list)       # event names to subscribe to (kind ideas)
    triggers: dict = field(default_factory=dict)     # event name -> prompt template (kind events)
    builtin_tools: str = ""             # `claude --tools`: the built-in tools loaded at all (empty = all)
    denied_tools: list = field(default_factory=list)  # `--disallowedTools`
    limits_by_model: dict = field(default_factory=dict)  # model -> {"maxTurns", "maxBudgetUsd"} for that model's runs
    ship_prompt: str = ""               # fresh session that ships after a ready_to_ship outcome ("" = not offered)
    env: dict = field(default_factory=dict)          # extra environment for the Claude process
    max_parallel: int = 1               # worker threads: issues run at once (1 = one at a time)
    max_parallel_by_repo: dict = field(default_factory=dict)   # repo -> runs at once
    max_parallel_by_model: dict = field(default_factory=lambda: {"opus": 1})   # model -> runs at once
    test_slots: int = 0                 # test slots to lease per run (0 = max_parallel; at most TEST_SLOTS in p4m.env)
    runner: dict = field(default_factory=dict)       # where runs execute: {} / {"type": "local"} or a container (container.py)
    engine: str = engines.DEFAULT       # the coding-agent CLI its runs use (engines/: "claude")
    fallback_engine: str = ""           # the engine runs go to while `engine` is paused on a usage limit ("" = none)
    engine_settings: dict = field(default_factory=dict)   # engine -> Agent fields its runs use (agent.json `engines`)
    allow_commands: tuple = ()          # programs an agy run may also start (engines.agy.allowCommands)
    dispatch: str = "status"            # "status": works issues assigned to it by their status (actions);
                                        # "workflow": runs the Run agent steps Gaia's workflows send it (workflow_steps.py)
    extra: dict = field(default_factory=dict)
    orchestration: Orchestration = None     # kind orchestrator only
    gaia_agent_id: str = ""             # a Gaia-declared agent (gaia_agents.py): its agents row; "" = from agent.json
    gaia_user_id: str = ""              # and the user it acts as, on a delegated token
    session: dict = field(default_factory=lambda: dict(agent_spec.SESSION_DEFAULTS))   # idea session triggers (modelConfig.session)
    docker_memory_high_percent: float = 85   # Docker memory used/total (%) at or above which Docker is pressured
    docker_memory_ok_percent: float = 60     # once pressured, Docker is ok again only below this (%)
    docker_max_test_containers: int = 0      # 0 = no cap; else dispatch is held while this many test containers run
    docker_start_command: list = None        # argv that starts the Docker engine (docker_engine.py); None = default
    docker_restart_command: list = None      # argv that restarts it; None = default
    docker_auto_start: bool = True           # the dispatcher starts a stopped engine once per hold (docker_pause.py)
    docker_stale_hours: float = 72           # a pressured Docker stops the test containers of issues unchanged this long
    docker_idle_minutes: float = 15          # test containers of issues with no run this long are stopped (0 = never)
    docker_check_seconds: float = 30         # the dispatcher re-reads Docker at most this often
    docker_start_timeout_seconds: float = 180   # how long a start/restart waits for the daemon to answer
    docker_hold_max_hours: float = 72        # `aga hold-until-docker` hands the issue to the owner after this
    hold_max_hours: float = 72               # `aga hold-until-done` hands the issue to the owner after this

    def action_for(self, status):
        return self.actions.get(status)

    def repo_for(self, project_name):
        return self.projects.get(project_name)


REQUIRED = ("name", "gaiaEnv", "projects", "acceptAssignmentsFrom", "handoffTo", "actions", "model", "rolePrompt")
FROM_GAIA = ("name", "displayName", "gaiaEnv", "model", "rolePrompt", "kind", "dispatch")   # not in the template
GAIA_TEMPLATE = AGENTS_DIR / "gaia-runtime" / "template.json"
REQUIRED_ORCHESTRATOR = ("name", "gaiaEnv", "worker")
REQUIRED_EVENTS = ("name", "gaiaEnv", "projects", "triggers", "model", "rolePrompt")
KINDS = ("issues", "ideas", "orchestrator", "events")
RUNNERS = ("local", "container")
DISPATCH = ("status", "workflow")


def _argv(docker, key):
    """agent.json `docker.<key>`: a non-empty list of strings (run without a shell), or None when not set."""
    value = docker.get(key)
    if value is None:
        return None
    if not isinstance(value, list) or not value or not all(isinstance(a, str) and a for a in value):
        raise TalosError(f"agent.json docker.{key} must be a list of arguments, e.g. "
                         f'["sudo", "-n", "systemctl", "restart", "docker"]')
    return list(value)


def docker_settings(raw):
    """agent.json `docker: {"memoryHighPercent": 85, "memoryOkPercent": 60, "maxTestContainers": 0, "startCommand": [...],
    "restartCommand": [...], "startTimeoutSeconds": 180, "autoStart": true, "checkSeconds": 30,
    "staleHours": 72, "idleTestContainerMinutes": 15, "holdMaxHours": 72}` -> the Agent fields."""
    docker = raw.get("docker") or {}
    return {"docker_memory_high_percent": float(docker.get("memoryHighPercent", 85)),
            "docker_memory_ok_percent": float(docker.get("memoryOkPercent", 60)),
            "docker_max_test_containers": int(docker.get("maxTestContainers", 0)),
            "docker_start_command": _argv(docker, "startCommand"),
            "docker_restart_command": _argv(docker, "restartCommand"),
            "docker_auto_start": bool(docker.get("autoStart", True)),
            "docker_stale_hours": float(docker.get("staleHours", 72)),
            "docker_idle_minutes": float(docker.get("idleTestContainerMinutes", 15)),
            "docker_check_seconds": float(docker.get("checkSeconds", 30)),
            "docker_start_timeout_seconds": float(docker.get("startTimeoutSeconds", 180)),
            "docker_hold_max_hours": float(docker.get("holdMaxHours", 72))}


def load_agent(folder):
    """agent.json, overlaid by the engineer's agent.local.json (git-ignored, written by `p4m configure`):
    who may hand this agent work, who gets hand-offs, and the reviewer's name."""
    path, local = folder / "agent.json", _local_file(folder.name)
    raw = _read_merged(path, local)
    if "gaiaAgent" in raw:
        raise TalosError(f"{folder.name}: gaiaAgent was removed; Talos now runs the agents Gaia lets it delegate "
                         f"(talos/README.md, 'Agents declared in Gaia'): remove the folder or the key")
    if raw.get("kind") == "orchestrator":
        return _load_orchestrator(path, raw)
    if raw.get("kind") == "events":
        return _load_events(folder, path, raw)
    missing = [k for k in REQUIRED if k not in raw]
    if missing:
        raise TalosError(f"{path}: missing {', '.join(missing)}")
    role_file = folder / raw["rolePrompt"]
    if not role_file.exists():
        raise TalosError(f"{path}: rolePrompt {role_file.name} not found")
    env_file = LOCAL_DIR / raw["gaiaEnv"]
    if not env_file.exists():
        raise TalosError(f"{path}: gaiaEnv {env_file} not found")
    return _issues_agent(folder, path, local, raw, role_file.read_text(encoding="utf-8"), raw["model"], str(env_file))


def _local_file(name):
    """The engineer's agent.local.json for the agent <name> (it may not exist)."""
    return LOCAL_DIR / "talos" / "agents" / name / "agent.local.json"


def config_files(name):
    """(agent.json, agent.local.json) of the agent in agents/<name>."""
    return AGENTS_DIR / name / "agent.json", _local_file(name)


def _read_merged(path, local):
    """agent.json overlaid by agent.local.json when there is one."""
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    if local.exists():
        with open(local, encoding="utf-8") as f:
            raw.update(json.load(f))
    return raw


def _merge_milestones(path, raw):
    """autoMergeMilestones, validated: a tuple of milestone names."""
    milestones = raw.get("autoMergeMilestones", [])
    if not isinstance(milestones, list) or not all(isinstance(m, str) and m.strip() for m in milestones):
        raise TalosError(f"{path}: autoMergeMilestones must be a list of milestone names")
    return tuple(m.strip() for m in milestones)


def read_auto_merge_milestones(name):
    """The orchestrator's autoMergeMilestones as its files say now (orchestrator/milestones.py reloads them);
    TalosError when a file can't be read or the value is invalid."""
    path, local = config_files(name)
    try:
        return _merge_milestones(path, _read_merged(path, local))
    except (OSError, ValueError) as e:
        raise TalosError(f"{name}: agent config not readable: {e}") from e


LIMIT_KEYS = ("maxParallel", "maxParallelByRepo", "maxParallelByModel", "testSlots")   # live (live_limits.py)
ENGINE_KEYS = ("engine", "fallbackEngine", "engines")       # live (live_engines.py)


def _count(value):
    """A limit as an int; true/false (JSON booleans are ints in Python) are refused."""
    if isinstance(value, bool):
        raise TypeError(f"{value!r} is not a number")
    return int(value)


def parse_limits(path, raw, available):
    """The scheduling limits of an issues agent's merged settings, validated; `available()` -> the TEST_SLOTS that
    testSlots may not exceed (testslots.SlotError when p4m.env can't say)."""
    try:
        max_parallel = max(1, _count(raw.get("maxParallel", 1)))
        by_repo = {str(k): _count(v) for k, v in raw.get("maxParallelByRepo", {}).items()}
        by_model = {str(k): _count(v) for k, v in raw.get("maxParallelByModel", {"opus": 1}).items()}
        test_slots = _count(raw.get("testSlots", 0))
    except (AttributeError, TypeError, ValueError, OverflowError) as e:
        raise TalosError(f"{path}: maxParallel and testSlots must be numbers, maxParallelByRepo and "
                         f"maxParallelByModel objects of numbers ({e})")
    if test_slots > 0:
        try:
            slots = available()
        except testslots.SlotError as e:
            raise TalosError(f"{path}: {e}")
        if test_slots > slots:
            raise TalosError(f"{path}: testSlots is {test_slots} but TEST_SLOTS in p4m.env is {slots}: "
                             f"lower testSlots or raise TEST_SLOTS")
    return Limits(max_parallel, by_repo, by_model, test_slots)


def settings_files(agent):
    """(agent.json, agent.local.json) an issues agent's settings come from: the template's for a Gaia-declared one."""
    if agent.gaia_agent_id:
        return GAIA_TEMPLATE, _local_file(GAIA_TEMPLATE.parent.name)
    return config_files(agent.name)


def read_settings(agent):
    """(path, merged settings) of an issues agent as its files say now (live_limits.py reloads them); TalosError
    when a file can't be read or isn't a JSON object."""
    path, local = settings_files(agent)
    try:
        raw = _read_merged(path, local)
    except (AttributeError, OSError, TypeError, ValueError) as e:      # also a file that isn't a JSON object
        raise TalosError(f"{agent.name}: agent config not readable: {e}") from e
    if not isinstance(raw, dict):
        raise TalosError(f"{path}: not a JSON object")
    return path, raw


def load_gaia_template():
    """The machine-local settings every Gaia-declared agent runs with (agents/gaia-runtime/template.json, overlaid
    by its agent.local.json): agent.json's issues-agent keys without the ones Gaia owns. None when there is no
    template or it is disabled: Talos then runs no Gaia agents."""
    if not GAIA_TEMPLATE.exists():
        return None
    with open(GAIA_TEMPLATE, encoding="utf-8") as f:
        raw = json.load(f)
    local = _local_file(GAIA_TEMPLATE.parent.name)
    if local.exists():
        with open(local, encoding="utf-8") as f:
            raw.update(json.load(f))
    if not raw.get("enabled", True):
        return None
    owned = [k for k in FROM_GAIA if k in raw]
    if owned:
        raise TalosError(f"{GAIA_TEMPLATE}: {', '.join(owned)} come from Gaia or are fixed; remove them")
    missing = [k for k in ("projects", "acceptAssignmentsFrom", "handoffTo") if k not in raw]
    if missing:
        raise TalosError(f"{GAIA_TEMPLATE}: missing {', '.join(missing)}")
    raw = dict(raw, name="gaia-runtime", kind="issues", dispatch="workflow", actions=raw.get("actions", {}))
    return _issues_agent(GAIA_TEMPLATE.parent, GAIA_TEMPLATE, local, raw, "", {"default": ""}, "")


def _engine(path, raw, kind, runner=None):
    """The agent's `engine` setting, checked against the engines Talos has (default claude), the agent kinds it can
    run and its runner (`runner`, default the file's)."""
    engine = raw.get("engine", engines.DEFAULT)
    if not isinstance(engine, str) or engine not in engines.ENGINES:
        raise TalosError(f"{path}: engine must be one of {', '.join(engines.ENGINES)}")
    check_engine(path, engines.get(engine), kind, raw.get("runner") if runner is None else runner)
    return engine


class EngineChoice(NamedTuple):
    """An issues agent's engine settings: the engine its runs use, the one they fall back to while it is paused on a
    usage limit ("" = none), and per engine the Agent fields its runs use instead of the agent's own."""
    engine: str
    fallback: str
    settings: dict


def parse_engines(path, raw, kind, runner=None):
    """agent.json `engine`, `fallbackEngine` and `engines: {"<engine>": {"model": {"default", "escalate",
    "byComplexity"}, "limitsByModel": {...}}}`, validated. An engine's `model` replaces the agent's model settings for
    its runs (escalate defaults to its default, byComplexity to none); its `limitsByModel` replaces the agent's.
    `runner` is the runner the engines are checked against (default the file's; a live reload passes the one the
    process started with, since `runner` takes a restart)."""
    runner = raw.get("runner") if runner is None else runner
    engine = _engine(path, raw, kind, runner)
    fallback = raw.get("fallbackEngine")
    if fallback is None or fallback == "":
        fallback = ""
    else:
        if not isinstance(fallback, str) or fallback not in engines.ENGINES:
            raise TalosError(f"{path}: fallbackEngine must be one of {', '.join(engines.ENGINES)}")
        if fallback == engine:
            raise TalosError(f"{path}: fallbackEngine is the agent's engine ({engine}); name another or remove it")
        check_engine(f"{path}: fallbackEngine", engines.get(fallback), kind, runner)
    blocks = raw.get("engines", {})
    if not isinstance(blocks, dict):
        raise TalosError(f"{path}: engines must map engine names to {{\"model\": ..., \"limitsByModel\": ...}}")
    settings = {}
    for name, block in blocks.items():
        if name not in engines.ENGINES:
            raise TalosError(f"{path}: engines.{name}: no such engine ({', '.join(engines.ENGINES)})")
        if not isinstance(block, dict):
            raise TalosError(f"{path}: engines.{name} must be an object")
        settings[name] = _engine_fields(f"{path}: engines.{name}", block)
    if fallback:
        model = settings.get(fallback, {}).get("model_default") or (raw.get("model") or {}).get("default")
        if model and engines.owner(model) not in (fallback, engines.DEFAULT):
            raise TalosError(f"{path}: the {fallback} fallbackEngine can't run the model {model}; "
                             f"set engines.{fallback}.model")
    return EngineChoice(engine, fallback, settings)


def _engine_fields(where, block):
    """The Agent fields one `engines.<name>` block sets (model, shipPrompt, limitsByModel, allowCommands)."""
    fields = {}
    model = block.get("model")
    if model is not None:
        if not isinstance(model, dict) or not isinstance(model.get("default"), str) or not model["default"].strip():
            raise TalosError(f"{where}.model needs a default model name")
        escalate = model.get("escalate") or model["default"]
        if not isinstance(escalate, str) or not escalate.strip():
            raise TalosError(f"{where}.model.escalate must be a model name")
        by_complexity = model.get("byComplexity", {})
        if not isinstance(by_complexity, dict) or not all(isinstance(v, str) and v.strip()
                                                          for v in by_complexity.values()):
            raise TalosError(f"{where}.model.byComplexity must map issue complexities to model names")
        fields.update(model_default=model["default"].strip(), model_escalate=escalate.strip(),
                      model_by_complexity={str(k): v.strip() for k, v in by_complexity.items()})
    ship_prompt = block.get("shipPrompt")
    if ship_prompt is not None:
        if not isinstance(ship_prompt, str) or "{handoff}" not in ship_prompt:
            raise TalosError(f"{where}.shipPrompt must be a prompt containing {{handoff}}")
        fields["ship_prompt"] = ship_prompt
    limits = block.get("limitsByModel")
    if limits is not None:
        if not isinstance(limits, dict) or not all(isinstance(v, dict) and all(_number(n) for n in v.values())
                                                   for v in limits.values()):
            raise TalosError(f"{where}.limitsByModel must map model names to {{\"maxTurns\", \"maxBudgetUsd\"}} "
                             f"numbers")
        fields["limits_by_model"] = {str(k): dict(v) for k, v in limits.items()}
    commands = block.get("allowCommands")
    if commands is not None:
        if not isinstance(commands, list) or not all(isinstance(c, str) and c.strip() for c in commands):
            raise TalosError(f"{where}.allowCommands must be a list of program names (e.g. [\"make\"])")
        fields["allow_commands"] = tuple(c.strip() for c in commands)
    return fields


def _number(value):
    """True for a limit value policy.run_limits can take: a number, or null for none."""
    return value is None or (isinstance(value, (int, float)) and not isinstance(value, bool))


def on_engine(agent, engine, settings=None):
    """The agent as its runs on `engine` see it: with that engine's model, limitsByModel and shipPrompt settings (`settings`: an
    EngineChoice.settings, default the agent's as loaded)."""
    fields = (agent.engine_settings if settings is None else settings).get(engine)
    return dataclasses.replace(agent, **fields) if fields else agent


def check_engine(where, engine, kind, runner):
    """Raise when `engine` can't run an agent of `kind` on `runner` (agent.json `runner`)."""
    if kind not in engine.kinds:
        raise TalosError(f"{where}: the {engine.name} engine runs {', '.join(engine.kinds)} agents, not {kind}")
    if engine.local_only and (runner or {}).get("type", "local") != "local":
        raise TalosError(f"{where}: the {engine.name} engine runs on this machine only (runner type local)")


def _issues_agent(folder, path, local, raw, role_prompt, model, gaia_env):
    """An issues agent from its merged settings (`raw`); `local` is the agent.local.json the reviewer comes from."""
    if not raw["acceptAssignmentsFrom"] or not raw["handoffTo"]:
        raise TalosError(f"{folder.name}: no reviewer configured (acceptAssignmentsFrom/handoffTo); "
                         f"run `dev-tools/installer/p4m configure` (or, for Gaia-declared agents, just "
                         f"`dev-tools/installer/p4m configure gaia-agents`), which writes {local.name}")
    reserved = [k for k in raw.get("env", {}) if str(k).upper().startswith("GAIA_")]
    if reserved:
        raise TalosError(f"{path}: env may not set {', '.join(reserved)} (the agent's credentials come from gaiaEnv)")
    runner = raw.get("runner") or {}
    if runner.get("type", "local") not in RUNNERS:
        raise TalosError(f"{path}: runner.type must be one of {', '.join(RUNNERS)}")
    if runner.get("type") == "container" and not runner.get("image"):
        raise TalosError(f"{path}: a container runner needs runner.image")
    kind = raw.get("kind", "issues")
    if kind not in KINDS:
        raise TalosError(f"{path}: kind must be one of {', '.join(KINDS)}")
    dispatch = raw.get("dispatch", "status")
    if dispatch not in DISPATCH:
        raise TalosError(f"{path}: dispatch must be one of {', '.join(DISPATCH)}")
    limits = parse_limits(path, raw, installed_test_slots)
    choice = parse_engines(path, raw, kind)
    actions = {status: Action(prompt=a["prompt"], resume=bool(a.get("resume")))
               for status, a in raw["actions"].items()}
    return Agent(
        name=raw["name"],
        display_name=raw.get("displayName", raw["name"]),
        role=raw.get("role", ""),
        gaia_env=gaia_env,
        projects=raw["projects"],
        accept_from=[str(u) for u in raw["acceptAssignmentsFrom"]],
        handoff_to=str(raw["handoffTo"]),
        milestones=raw.get("milestones", []),
        actions=actions,
        statuses={"needs_input": "feedback", "blocked": "pending", "failed": "pending", "limit": "pending",
                  **raw.get("handoffStatuses", {})},
        model_default=model["default"],
        model_escalate=model.get("escalate", model["default"]),
        model_by_complexity=model.get("byComplexity", {}),
        permission_mode=raw.get("permissionMode", "dontAsk"),
        allowed_tools=raw.get("allowedTools", []),
        max_iterations=int(raw.get("maxIterations", 10)),
        role_prompt=role_prompt,
        reviewer_name=raw.get("reviewerName") or "your reviewer",
        enabled=raw.get("enabled", True),
        pickup_status=raw.get("pickupStatus"),
        resume_max_idle_minutes=int(raw.get("resumeMaxIdleMinutes", 55)),
        dependency_done_statuses=tuple(raw.get("dependencyDoneStatuses") or ("done", "closed")),
        max_turns=int(raw.get("maxTurns", 0)),
        limit_comment_hours=float(raw.get("limitCommentHours", 1.0)),
        kind=kind,
        events=list(raw.get("events", [])),
        builtin_tools=raw.get("builtinTools", ""),
        denied_tools=list(raw.get("deniedTools", [])),
        limits_by_model=dict(raw.get("limitsByModel", {})),
        ship_prompt=raw.get("shipPrompt", ""),
        env={str(k): str(v) for k, v in raw.get("env", {}).items()},
        max_parallel=limits.max_parallel,
        max_parallel_by_repo=limits.by_repo,
        max_parallel_by_model=limits.by_model,
        test_slots=limits.test_slots,
        runner=dict(runner),
        engine=choice.engine,
        fallback_engine=choice.fallback,
        engine_settings=choice.settings,
        dispatch=dispatch,
        extra={k: raw[k] for k in ("knowledgeMap", "ideaSource") if k in raw},
        hold_max_hours=float(raw.get("holdMaxHours", 72)),
        **docker_settings(raw),
    )


def _load_orchestrator(path, raw):
    """An orchestrator: a Gaia identity and the worker it feeds; it has no actions, model or role prompt."""
    missing = [k for k in REQUIRED_ORCHESTRATOR if k not in raw]
    if missing:
        raise TalosError(f"{path}: missing {', '.join(missing)}")
    env_file = LOCAL_DIR / raw["gaiaEnv"]
    if not env_file.exists():
        raise TalosError(f"{path}: gaiaEnv {env_file} not found")
    prefix = str(raw.get("milestonePrefix", "aga-")).strip()
    if not prefix:
        raise TalosError(f"{path}: milestonePrefix may not be empty (it limits the orchestrator to its milestones)")
    reasons = raw.get("autoRetryReasons", list(AUTO_RETRY_REASONS))
    if not isinstance(reasons, list) or not all(isinstance(r, str) and r for r in reasons):
        raise TalosError(f"{path}: autoRetryReasons must be a list of reason codes")
    overlap_ignore = raw.get("overlapIgnore", list(OVERLAP_IGNORE))
    if not isinstance(overlap_ignore, list) or not all(isinstance(g, str) and g.strip() for g in overlap_ignore):
        raise TalosError(f"{path}: overlapIgnore must be a list of file globs")
    parked = raw.get("overlapParkedStatuses", list(PARKED_STATUSES))
    if not isinstance(parked, list) or not all(isinstance(g, str) and g.strip() for g in parked):
        raise TalosError(f"{path}: overlapParkedStatuses must be a list of issue statuses")
    merge_milestones = _merge_milestones(path, raw)
    choice = parse_engines(path, raw, "orchestrator")
    numbers = {}
    for key, default, least in (("maxInFlight", 0, 0), ("maxAutoRetries", 2, 0), ("failStreakLimit", 3, 1),
                                ("maxAutoMergesPerDay", 5, 0), ("ciRerunAttempts", 3, 0), ("ciRerunErrors", 2, 1),
                                ("maxConflictAttempts", 1, 0), ("maxCiFixAttempts", 3, 0),
                                ("agaMaxActionsPerIncident", 5, 0), ("agaHoldUntilHour", 6, 0),
                                ("agaFileBugsPerDay", 3, 0),
                                ("agaMaxTurns", 40, 1), ("agaSessionsPerIncidentType", 1, 0)):
        try:
            numbers[key] = int(raw.get(key, default))
        except (TypeError, ValueError):
            raise TalosError(f"{path}: {key} must be a whole number")
        if numbers[key] < least:
            raise TalosError(f"{path}: {key} must be at least {least}")
    try:
        sweep = float(raw.get("sweepMinutes", 5))
        debounce = float(raw.get("debounceSeconds", 5))
        merge_wait = float(raw.get("autoMergeWaitMinutes", 60))
        aga_wait = float(raw.get("agaWaitMaxMinutes", 30))
        aga_poll = float(raw.get("agaPollSeconds", 30))
        stranded = float(raw.get("strandedMinutes", 15))
        aga_cost = float(raw.get("agaMaxCostUsd", 2))
        aga_daily = float(raw.get("agaDailyCostUsd", 10))
    except (TypeError, ValueError):
        raise TalosError(f"{path}: sweepMinutes, debounceSeconds, strandedMinutes, autoMergeWaitMinutes, agaWaitMaxMinutes, "
                         f"agaPollSeconds, agaMaxCostUsd and agaDailyCostUsd must be numbers")
    if aga_cost <= 0 or aga_daily < 0:
        raise TalosError(f"{path}: agaMaxCostUsd must be above 0 and agaDailyCostUsd not below 0")
    aga_models = raw.get("agaModel", dict(AGA_MODELS))
    if not isinstance(aga_models, dict) or not all(isinstance(m, str) and m.strip() for m in aga_models.values()):
        raise TalosError(f"{path}: agaModel must map incident types (and \"default\") to model names")
    if stranded < 0:
        raise TalosError(f"{path}: strandedMinutes may not be below 0")
    if sweep <= 0 or debounce < 0 or merge_wait < 0:
        raise TalosError(f"{path}: sweepMinutes must be above 0, debounceSeconds and autoMergeWaitMinutes not below 0")
    if aga_wait < 0 or aga_poll <= 0 or numbers["agaHoldUntilHour"] > 23:
        raise TalosError(f"{path}: agaWaitMaxMinutes may not be below 0, agaPollSeconds must be above 0 and "
                         f"agaHoldUntilHour an hour from 0 to 23")
    orchestration = Orchestration(
        worker=str(raw["worker"]),
        milestone_prefix=prefix,
        owners=[str(u) for u in raw.get("owners", [])],
        max_in_flight=numbers["maxInFlight"],
        sweep_minutes=sweep,
        debounce_seconds=debounce,
        stranded_minutes=stranded,
        auto_retry_reasons=tuple(reasons),
        max_auto_retries=numbers["maxAutoRetries"],
        fail_streak_limit=numbers["failStreakLimit"],
        auto_merge_milestones=merge_milestones,
        max_auto_merges_per_day=numbers["maxAutoMergesPerDay"],
        auto_merge_wait_minutes=merge_wait,
        ci_rerun_attempts=numbers["ciRerunAttempts"],
        ci_rerun_errors=numbers["ciRerunErrors"],
        max_conflict_attempts=numbers["maxConflictAttempts"],
        max_ci_fix_attempts=numbers["maxCiFixAttempts"],
        overlap_ignore=tuple(g.strip() for g in overlap_ignore),
        overlap_parked_statuses=tuple(g.strip() for g in parked),
        aga_max_actions=numbers["agaMaxActionsPerIncident"],
        aga_wait_max_minutes=aga_wait,
        aga_poll_seconds=aga_poll,
        aga_hold_until_hour=numbers["agaHoldUntilHour"],
        aga_file_bugs_per_day=numbers["agaFileBugsPerDay"],
        aga_triage=bool(raw.get("agaTriage", False)),
        aga_models={**AGA_MODELS, **{str(k): v.strip() for k, v in aga_models.items()}},
        aga_max_turns=numbers["agaMaxTurns"],
        aga_max_cost_usd=aga_cost,
        aga_daily_cost_usd=aga_daily,
        aga_sessions_per_type=numbers["agaSessionsPerIncidentType"],
    )
    return Agent(
        name=raw["name"], display_name=raw.get("displayName", raw["name"]), role=raw.get("role", ""),
        gaia_env=str(env_file), projects={}, accept_from=[], handoff_to="", milestones=[], actions={},
        statuses={}, model_default="", model_escalate="", model_by_complexity={}, permission_mode="",
        allowed_tools=[], max_iterations=0, role_prompt="", enabled=raw.get("enabled", True),
        kind="orchestrator", orchestration=orchestration, engine=choice.engine,
        fallback_engine=choice.fallback, engine_settings=choice.settings)


def _load_events(folder, path, raw):
    """An events agent: a Gaia identity, its projects, and a prompt per trigger event; it claims no issues, so it
    has no actions, acceptAssignmentsFrom or handoffTo."""
    missing = [k for k in REQUIRED_EVENTS if k not in raw]
    if missing:
        raise TalosError(f"{path}: missing {', '.join(missing)}")
    projects = raw["projects"]
    if not isinstance(projects, dict) or not projects:
        raise TalosError(f"{path}: projects must map at least one project name to its repo folder")
    triggers = raw["triggers"]
    if not isinstance(triggers, dict) or not triggers:
        raise TalosError(f"{path}: triggers must map at least one event name to {{\"prompt\": ...}}")
    prompts = {}
    for name, trigger in triggers.items():
        prompt = trigger.get("prompt") if isinstance(trigger, dict) else None
        if not isinstance(prompt, str) or not prompt.strip():
            raise TalosError(f"{path}: trigger {name} needs a prompt")
        prompts[str(name)] = prompt
    role_file = folder / raw["rolePrompt"]
    if not role_file.exists():
        raise TalosError(f"{path}: rolePrompt {role_file.name} not found")
    env_file = LOCAL_DIR / raw["gaiaEnv"]
    if not env_file.exists():
        raise TalosError(f"{path}: gaiaEnv {env_file} not found")
    reserved = [k for k in raw.get("env", {}) if str(k).upper().startswith("GAIA_")]
    if reserved:
        raise TalosError(f"{path}: env may not set {', '.join(reserved)} (the agent's credentials come from gaiaEnv)")
    model = raw["model"]
    return Agent(
        name=raw["name"], display_name=raw.get("displayName", raw["name"]), role=raw.get("role", ""),
        gaia_env=str(env_file), projects=projects, accept_from=[], handoff_to="", milestones=[], actions={},
        statuses={}, model_default=model["default"], model_escalate=model.get("escalate", model["default"]),
        model_by_complexity={}, permission_mode=raw.get("permissionMode", "dontAsk"),
        allowed_tools=raw.get("allowedTools", []), max_iterations=0, role_prompt=role_file.read_text(encoding="utf-8"),
        reviewer_name=raw.get("reviewerName") or "your reviewer", enabled=raw.get("enabled", True),
        max_turns=int(raw.get("maxTurns", 0)), kind="events", triggers=prompts,
        builtin_tools=raw.get("builtinTools", ""), denied_tools=list(raw.get("deniedTools", [])),
        limits_by_model=dict(raw.get("limitsByModel", {})), engine=_engine(path, raw, "events"),
        env={str(k): str(v) for k, v in raw.get("env", {}).items()})


def load_agents(only=None):
    """All agents in agents/ (enabled ones unless `only` names one explicitly)."""
    """An agent that can't load (e.g. not configured on this machine yet) is reported and skipped, so one agent's
    setup never stops another; naming it with `only` raises the error instead."""
    agents = []
    for folder in sorted(p for p in AGENTS_DIR.iterdir() if (p / "agent.json").exists()):
        if only and folder.name != only:
            continue
        try:
            agent = load_agent(folder)
        except TalosError as e:
            if only:
                raise
            log(f"skipping agent {folder.name}: {e}")
            continue
        if only:
            return [agent]
        if agent.enabled:
            agents.append(agent)
    if only:
        raise TalosError(f"no agent named '{only}' in {AGENTS_DIR}")
    return agents
