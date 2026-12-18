"""Replays of an idea turn (the agent answering a message at a point in the idea's history), headless.

Memory is only written from a real turn on a real subject; a replay never is one (agent memory decision D-004). So
a replay runs on a temporary copy of the knowledge map (the live file is only read), with no Gaia write tools, a
client that keeps every write in memory instead of sending it to Gaia, and none of Talos' idea state."""

import json
import uuid
from dataclasses import replace
from datetime import datetime

from .. import engines
from .. import runs as run_log
from ..config import STATE_DIR, WORKSPACE, TalosError
from ..mcp import mcp_config
from ..tracker import Tracker
from . import run_folder, setup
from .client import GaiaIdeasClient
from .conversation import Conversation
from .progress import NoProgress
from .render import Renderer
from .stream import Launcher

READ_ONLY_GAIA = ("mcp__gaia__gaia_get_", "mcp__gaia__gaia_list_", "mcp__gaia__gaia_whoami",
                  "mcp__gaia__gaia_project_options")


def _rule(path):
    """An Edit rule for `path`: relative to the workspace when inside it, else absolute (`//` prefix)."""
    try:
        return f"Edit({path.relative_to(setup.WORKSPACE).as_posix()})"
    except ValueError:
        return f"Edit(/{path.as_posix()})"


def replay_agent(agent, map_copy):
    """The agent as a replay may run it: Gaia tools only for reading, its map edit rule pointed at the copy."""
    live_rule = _rule(setup.WORKSPACE / agent.extra["knowledgeMap"])
    if live_rule not in agent.allowed_tools:
        raise TalosError(f"'{agent.name}' has no {live_rule} rule in allowedTools; a replay can't tell which rule "
                         "would let it edit the live knowledge map")
    allowed = [_rule(map_copy) if tool == live_rule else tool for tool in agent.allowed_tools
               if not tool.startswith("mcp__gaia__") or tool.startswith(READ_ONLY_GAIA)]
    return replace(agent, allowed_tools=allowed)


class ReplayConversation(Conversation):
    """A conversation whose turn leaves Talos' idea state (answered_upto, sessions) alone."""

    def _account(self, idea, result, session_id, session_cost):
        return session_id or result.get("session_id"), run_log.incremental_cost(result.get("cost"), session_cost,
                                                                                  False) or 0

    def replay_turn(self, idea_id, on_run=lambda run: None):
        """Answer the idea's last message, which must be the engineer's, in a fresh session. Returns whether it
        replied (False: that message is not the engineer's, or the agent failed)."""
        data = self.client.idea(idea_id)
        idea, messages = data["idea"], data["messages"]
        new = [m for m in messages[-1:] if m["role"] == "user"]
        if not new:
            return False
        prompt = self._prompt(idea, messages, new, {}, data.get("plans") or [])
        return self._converse(idea, prompt, None, 0, on_run)


class ReplayClient:
    """Reads an idea from `inner` as it stood at message `upto` (the last message kept); every write stays here."""

    def __init__(self, inner, upto=None):
        self.inner, self.upto, self.writes, self._ids = inner, upto, [], 0

    def idea(self, idea_id):
        data = self.inner.idea(idea_id)
        messages = data["messages"]
        if self.upto is not None:
            if not any(str(m["id"]) == str(self.upto) for m in messages):
                raise TalosError(f"idea {idea_id} has no message {self.upto}")
            cut = next(i for i, m in enumerate(messages) if str(m["id"]) == str(self.upto))
            messages = messages[:cut + 1]
        kept = {m.get("plan_id") for m in messages} - {None}
        plans = [p for p in data.get("plans") or [] if p["id"] in kept]
        return dict(data, messages=messages, plans=plans)

    def download(self, upload_id):
        return self.inner.download(upload_id)

    def _write(self, what, **fields):
        self._ids += 1
        self.writes.append({"write": what, **fields})
        return self._ids

    def post(self, idea_id, role, body, steps=None, plan_id=None, cost=None, screens=None):
        self._write("post", role=role, body=body, plan_id=plan_id, cost=cost)

    def add_screen(self, idea_id, screen, png):
        return self._write("screen", key=screen["key"], title=screen["title"])

    def add_plan(self, idea_id, body):
        n = self._write("plan", body=body)
        return n, n

    def __getattr__(self, name):
        raise TalosError(f"a replay does not call the idea client's {name}()")


class _NoKb:
    def ensure_fresh(self, step):
        pass


def replay(agent, cfg, claude, idea_id, upto=None, keep_map=False):
    """Run one turn of `agent` on `idea_id` (as of message `upto`, default: the latest). Returns (the directory
    holding replay.json - the writes it would have made - and, with `keep_map`, the map copy; whether the agent
    replied). The directory stays on failure, for what it holds. Still written: the run's row in talos.db."""
    out = STATE_DIR / agent.name / "replays" / f"{idea_id}-{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"
    out.mkdir(parents=True)
    folder_label = f"{agent.name}-replay-{out.name}"  # its own run folder, beside a live turn of the idea
    try:
        map_copy = setup.knowledge_map(agent, replay_copy=out / "map.md")
        agent = replay_agent(agent, map_copy)
        tracker = Tracker(agent)
        client = ReplayClient(GaiaIdeasClient(tracker, tracker.user_id(), agent.display_name), upto)
        engine = engines.for_agent(agent)
        launcher = Launcher(engines.Binaries(cfg, claude)(engine), agent, tracker.child_env(),
                            mcp=mcp_config(out / "mcp.json", agent.gaia_env, agent.env),
                            engine=engine, folder_label=folder_label)
        conversation = ReplayConversation(agent, client, NoProgress(), launcher, _NoKb(), tracker.project_codes,
                                          map_copy, milestones=tracker.milestones, project_ids=tracker.project_ids,
                                          renderer=Renderer(cfg.get("browserBin"), agent.reviewer_name,
                                                            cfg.get("prometheusUrl")))
        replied = conversation.replay_turn(idea_id)
        (out / "replay.json").write_text(json.dumps({"replied": replied, "writes": client.writes}, indent=2),
                                         encoding="utf-8")
        if not keep_map:
            (out / "map.md").unlink(missing_ok=True)
        return out, replied
    finally:
        (out / "mcp.json").unlink(missing_ok=True)
        run_folder.remove(WORKSPACE, folder_label)
