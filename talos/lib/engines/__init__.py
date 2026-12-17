"""The coding-agent CLI a run is made with (its engine): Claude Code (`claude -p`) or Google Antigravity (`agy -p`).

The four launch sites (the dispatcher's issue and record runs, the events worker and an ideas agent's stream) know
only the Engine interface (base.py), so a second CLI is one more class here. An agent picks its engine with
agent.json `engine` (default "claude"), checked by registry.py against ENGINES, with `fallbackEngine` and per-engine
model settings (`engines`), all read live (live_engines.py); `talos dispatch --engine` switches one run. agy runs issue and record runs on this machine only.
"""

import threading

from ..config import TalosError, log
from .agy import AntigravityEngine
from .base import Engine
from .claude import ClaudeEngine

ENGINES = {"claude": ClaudeEngine, "agy": AntigravityEngine}
DEFAULT = "claude"


def get(name=DEFAULT):
    """The engine called `name` (one of ENGINES)."""
    return ENGINES[name]()


def for_agent(agent):
    """The engine the agent's `engine` setting names."""
    return get(agent.engine)


def owner(model):
    """The name of the engine a run on `model` was made with: the one that owns the model, else the default."""
    return next((name for name in ENGINES if get(name).owns_model(model)), DEFAULT)


def live_transcript(session_id):
    """(engine, transcript) of a session, whichever engine's it is, or (None, None)."""
    for name in ENGINES:
        engine = get(name)
        path = engine.transcript(session_id)
        if path:
            return engine, path
    return None, None


class Binaries:
    """Each engine's binary, found the first time a run needs it from the config's key for it (claudeBin, agyBin),
    so a machine without agy only fails agy runs. A binary that can't be found is logged once and named bare: the
    run then fails at launch (or at agy's sign-in check) and is handed back like any failed run."""

    def __init__(self, cfg, claude=None):
        self._cfg = cfg or {}
        self._found = {"claude": claude} if claude is not None else {}
        self._lock = threading.Lock()

    def __call__(self, engine):
        with self._lock:
            if engine.name not in self._found:
                try:
                    self._found[engine.name] = engine.locate(self._cfg.get(engine.config_key))
                except TalosError as e:
                    log(f"{engine.name}: {e}")
                    self._found[engine.name] = engine.name
            return self._found[engine.name]


__all__ = ["Engine", "ClaudeEngine", "AntigravityEngine", "ENGINES", "DEFAULT", "Binaries", "get", "for_agent",
           "owner", "live_transcript"]
