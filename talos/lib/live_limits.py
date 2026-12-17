"""An issues agent's scheduling limits, live: maxParallel, maxParallelByRepo, maxParallelByModel and testSlots are
read again from its agent.json and agent.local.json whenever either changes, so the dispatcher applies a new cap at
its next decision without a restart of `talos run` (runs in flight are never touched).

testSlots is checked against TEST_SLOTS in p4m.env as it was when Talos started. An invalid or half-saved file keeps
the limits in force and says why, once. Every change is logged, one line per setting; a change to a setting that is
still read only at startup is logged once as needing a restart."""

from . import registry
from .config import TalosError, log
from .live_config import LiveValue
from .pool import Limits

RESTART = "needs a restart (talos restart --when-idle)"
_FIELDS = (("maxParallel", "max_parallel"), ("maxParallelByRepo", "by_repo"), ("maxParallelByModel", "by_model"),
           ("testSlots", "test_slots"))


def of(agent):
    """The limits an agent was loaded with."""
    return Limits(agent.max_parallel, dict(agent.max_parallel_by_repo), dict(agent.max_parallel_by_model),
                  agent.test_slots)


def _start_only(raw):
    return {k: v for k, v in raw.items() if k not in registry.LIMIT_KEYS + registry.ENGINE_KEYS}


def _shown(value):
    return "none" if value is None else value


def limit_changes(old, new):
    """'maxParallelByRepo.prometheus 1 -> 2': one line per limit that differs."""
    lines = []
    for key, attr in _FIELDS:
        before, after = getattr(old, attr), getattr(new, attr)
        if isinstance(before, dict):
            lines += [f"{key}.{k} {_shown(before.get(k))} -> {_shown(after.get(k))}"
                      for k in sorted(set(before) | set(after)) if before.get(k) != after.get(k)]
        elif before != after:
            lines.append(f"{key} {before} -> {after}")
    return lines


def changes(old, new):
    """The log lines for a new (limits, start-only settings): the limits that changed, then each start-only setting
    that changed since the last read (none when the settings at start could not be read)."""
    (old_limits, old_rest), (new_limits, new_rest) = old, new
    lines = limit_changes(old_limits, new_limits)
    if old_rest is not None:
        lines += [f"{key} changed: {RESTART}" for key in sorted(set(old_rest) | set(new_rest))
                  if old_rest.get(key) != new_rest.get(key)]
    return lines


class LiveLimits(LiveValue):
    """live() -> the agent's pool.Limits as its config files say now."""

    def __init__(self, agent, read=registry.read_settings, available=registry.installed_test_slots, log=log):
        try:
            slots = available()
        except registry.testslots.SlotError as e:
            slots = e

        def test_slots():           # TEST_SLOTS as at start (a broken p4m.env fails only a testSlots above 0)
            if isinstance(slots, Exception):
                raise slots
            return slots

        def current():
            path, raw = read(agent)
            return registry.parse_limits(path, raw, test_slots), _start_only(raw)

        try:
            rest = _start_only(read(agent)[1])
        except TalosError:
            rest = None
        super().__init__(agent.name, (of(agent), rest), registry.settings_files(agent), current, changes,
                         lambda old, e: f"scheduling limits unchanged: {e}", log=log)

    def __call__(self):
        return super().__call__()[0]
