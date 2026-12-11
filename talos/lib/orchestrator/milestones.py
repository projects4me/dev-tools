"""An orchestrator's auto-merge milestones, live: `autoMergeMilestones` is read again from its agent.json and
agent.local.json whenever either file changes, so adding or removing a milestone needs no restart of `talos run`.
The worker's scheduling limits are live too (lib/live_limits.py); the other settings are read at
startup.

A file that can't be read or holds an invalid list keeps the last good milestones (logged once per change), so a
half-saved edit neither stops merges nor merges the wrong milestones."""

from .. import registry
from ..config import log
from ..live_config import LiveValue


def _names(milestones):
    return ", ".join(milestones) or "none"


class LiveMilestones(LiveValue):
    """live() -> the orchestrator's auto-merge milestones as its config files say now."""

    def __init__(self, name, initial, files, read, log=log):
        super().__init__(name, tuple(initial), files, lambda: tuple(read()),
                         lambda old, new: [f"auto-merge milestones now {_names(new)} (were {_names(old)})"]
                         if new != old else [],
                         lambda old, e: f"auto-merge milestones unchanged ({_names(old)}): {e}", log=log)


def live(agent):
    """A live list for an orchestrator agent (registry.Agent of kind orchestrator), started from the value it was
    loaded with. The orchestrator's sweepers share one; the worker's route holds another over the same files."""
    return LiveMilestones(agent.name, agent.orchestration.auto_merge_milestones, registry.config_files(agent.name),
                          lambda: registry.read_auto_merge_milestones(agent.name))


def auto_merge_pool(tracker, projects, issues, milestones, prefix, skip_statuses):
    """The sweep's issues plus those of auto-merge milestones outside the orchestrator's prefix (read here)."""
    pool = list(issues)
    for milestone in milestones:
        if not milestone.lower().startswith(prefix.lower()):
            pool.extend(i for project in projects for i in tracker.issues_in(project, milestone, skip_statuses))
    return pool
