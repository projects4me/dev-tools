"""An issues agent's engine settings, live: `engine`, `fallbackEngine` and `engines` (per-engine models and
limitsByModel) are read again from its agent.json and agent.local.json (the gaia-runtime template's for a
Gaia-declared agent) whenever either changes, so the next run takes them without a restart of `talos run` (runs in
flight are never touched). An invalid or half-saved file keeps the settings in force and says why, once."""

from . import registry
from .config import log
from .live_config import LiveValue


def of(agent):
    """The engine settings an agent was loaded with."""
    return registry.EngineChoice(agent.engine, agent.fallback_engine, dict(agent.engine_settings))


def changes(old, new):
    """One log line per engine setting that differs."""
    lines = []
    if old.engine != new.engine:
        lines.append(f"engine {old.engine} -> {new.engine}")
    if old.fallback != new.fallback:
        lines.append(f"fallbackEngine {old.fallback or 'none'} -> {new.fallback or 'none'}")
    lines += [f"engines.{name} changed" for name in sorted(set(old.settings) | set(new.settings))
              if old.settings.get(name) != new.settings.get(name)]
    return lines


class LiveEngines(LiveValue):
    """live() -> the agent's registry.EngineChoice as its config files say now."""

    def __init__(self, agent, read=registry.read_settings, log=log):
        def current():
            path, raw = read(agent)
            return registry.parse_engines(path, raw, agent.kind, agent.runner)   # runner takes a restart

        super().__init__(agent.name, of(agent), registry.settings_files(agent), current, changes,
                         lambda old, e: f"engine settings unchanged: {e}", log=log)
