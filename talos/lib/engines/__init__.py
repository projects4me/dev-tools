"""The coding-agent CLI a run is made with (its engine): Claude Code (`claude -p`) for now.

The four launch sites (the dispatcher's issue and record runs, the events worker and an ideas agent's stream) know
only the Engine interface (base.py), so a second CLI is one more class here. An agent picks its engine with
agent.json `engine` (default "claude"), checked by registry.py against ENGINES.
"""

from .base import Engine
from .claude import ClaudeEngine

ENGINES = {"claude": ClaudeEngine}
DEFAULT = "claude"


def get(name=DEFAULT):
    """The engine called `name` (one of ENGINES)."""
    return ENGINES[name]()


def for_agent(agent):
    """The engine the agent's `engine` setting names."""
    return get(agent.engine)


__all__ = ["Engine", "ClaudeEngine", "ENGINES", "DEFAULT", "get", "for_agent"]
