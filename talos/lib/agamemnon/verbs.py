"""The `aga` verbs and the guard every one of them passes before it runs.

Each verb belongs to a premise tier (what kind of action it is; premise.json grants tiers per incident type) and has a
visibility level (0 read, 1 reversible and private, 2 reversible and visible). Level 3 actions (force push, deleting
branches or workspaces with unpushed work, closing PRs, writing main/dev, changing config or limits) have no verb.
The guard is pure: the caller reads the incident, the issue and the journal and passes them in."""

from dataclasses import dataclass

from ..config import TalosError

READ, PRIVATE, VISIBLE = 0, 1, 2


class Refused(TalosError):
    """A verb's precondition is not met; nothing was done."""


@dataclass(frozen=True)
class Verb:
    name: str
    tier: str           # the premise tier that must be granted for the incident type
    level: int          # READ, PRIVATE or VISIBLE
    help: str

    @property
    def acts(self):
        """Whether the verb changes anything (and so is journaled and needs a reason)."""
        return self.level > READ


VERBS = {v.name: v for v in (
    Verb("status", "read", READ, "the issue's status, assignee, Talos state and PR"),
    Verb("logs", "read", READ, "the tail of the issue's latest run log"),
    Verb("diff", "read", READ, "the workspace's uncommitted changes"),
    Verb("pr-diff", "read", READ, "the PR's committed changes against its base, optionally for one file or file:line "
         "(says whether the PR added that line)"),
    Verb("mergecheck", "read", READ, "the merge gate on the issue's PR"),
    Verb("ci-log", "read", READ, "the failed CI jobs on the PR's head: name, URL, the tail of their log and the "
         "failing tests found in the whole log"),
    Verb("base-ci", "read", READ, "the latest completed CI run on the PR's base branch, and whether the PR's failed "
         "jobs fail there too"),
    Verb("workspace", "read", READ, "the workspace's branch, HEAD and git status"),
    Verb("overlap", "read", READ, "files this issue's branch shares with the other in-flight issues"),
    Verb("docker", "read", READ, "Docker's state (daemon, memory, containers) and its verdict: ok, pressured or down"),
    Verb("backup", "restore", PRIVATE, "commit the workspace state to refs/agamemnon/backup/<issue>/<time>, push it"),
    Verb("restore", "restore", PRIVATE, "restore known generated files to HEAD (needs a backup in this incident)"),
    Verb("retry", "retry", PRIVATE, "give the issue back to the worker to run again"),
    Verb("rerun-ci", "retry", PRIVATE, "re-run the failed CI jobs on the PR's head"),
    Verb("wait-for", "wait", PRIVATE, "wait until another issue is done or a test slot is free"),
    Verb("hold-until-tomorrow", "wait", PRIVATE, "keep the issue until tomorrow, then give it back to the worker"),
    Verb("hold-until-docker", "wait", PRIVATE, "keep the issue until Docker is ok, then give it back to the worker"),
    Verb("hold-until-done", "wait", PRIVATE, "keep an in_review issue until another issue is done, then merge the "
         "base into its PR and let CI run again"),
    Verb("start-docker", "engine", PRIVATE, "start the Docker engine (refused when the daemon is already up)"),
    Verb("restart-docker", "engine", PRIVATE, "restart the Docker engine (refused while other runs are in flight, "
         "unless Docker is down)"),
    Verb("stop-stale-containers", "free", PRIVATE, "stop the test containers of idle issues (deferred, won't fix or "
         "unchanged for a long time) to free Docker memory"),
    Verb("update-workspace", "refresh", PRIVATE, "merge the base into the issue's branch in its workspace (no PR "
         "yet; never a rebase, nothing pushed)"),
    Verb("test-base", "basetest", PRIVATE, "run the named tests on a clean throwaway checkout of the base branch, "
         "never the issue's workspace"),
    Verb("lint-base", "basetest", PRIVATE, "run lint on a clean throwaway checkout of the base branch, never the "
         "issue's workspace; says whether the worker's errors show a recorded todo its diff made stale"),
    Verb("send", "handoff", PRIVATE, "send the issue to the worker with notes"),
    Verb("update-branch", "update", VISIBLE, "merge the base into the PR branch on GitHub (never a rebase)"),
    Verb("push-merge", "update", VISIBLE, "push a resolved merge from the workspace (fast-forward only)"),
    Verb("resolve-conflict", "resolve", VISIBLE, "merge the base into the branch in the workspace, resolve only "
         "additive conflicts, test, push as Odysseus, hand on by milestone (needs a backup in this incident)"),
    Verb("merge", "merge", VISIBLE, "merge the PR through the merge gate"),
    Verb("file-bug", "file", VISIBLE, "file a Bug for a failed CI job (or, for base_test_failed, a test test-base "
         "saw fail; for base_lint_failed, a lint error lint-base saw) that also fails on the base branch, assigned "
         "to the worker (or link the open one already filed for the signature)"),
)}


def check(verb_name, incident, premise, issue, milestone_prefix, actions_so_far, max_actions, why):
    """The Verb when it may run now; Refused otherwise. incident is the aga_incidents row (or None), issue the
    tracker's view of the incident's issue."""
    verb = VERBS.get(verb_name)
    if not verb:
        raise Refused(f"unknown verb '{verb_name}'")
    if not incident:
        raise Refused("no incident: aga acts only inside an incident Talos opened (AGA_INCIDENT)")
    if incident.get("closed_at"):
        raise Refused(f"incident {incident['id']} is closed")
    if not premise.allows(incident["type"], verb.tier):
        raise Refused(f"'{verb.name}' needs tier '{verb.tier}', which the premise does not grant for "
                      f"{incident['type']} (it grants: {', '.join(premise.tiers_for(incident['type'])) or 'nothing'})")
    milestone = str(issue.get("milestone") or "")
    if not milestone.lower().startswith(milestone_prefix.lower()):
        raise Refused(f"#{issue.get('number')} is in milestone '{milestone or '-'}', not an {milestone_prefix} one")
    if verb.acts:
        if not str(why or "").strip():
            raise Refused(f"'{verb.name}' changes something: give the reasoning with --why")
        if actions_so_far >= max_actions:
            raise Refused(f"incident {incident['id']} already took {actions_so_far} action(s), the most allowed "
                          f"({max_actions}); hand it to the owner")
    return verb
