"""An approved plan -> Gaia issues: exactly what the plan says, in dependency order, through the gaia MCP client
as the agent, assigned to the idea's owner. Each created issue is recorded on the idea right away, so approving a
failed plan again creates only the ones still missing. No LLM involved. Each issue goes in the plan's milestone
(Claude-v1 unless the engineer asked otherwise; the gaia MCP client creates a milestone the project doesn't
have yet), gets the PNGs of the screens it lists attached and, once recorded, the plan's `estimateHours` logged as
its estimate. Estimates are never retried: a failed one (and, after the first failure, the rest, without calling
Gaia again) is listed in the idea to enter by hand, and one Talos dies before logging is lost.

A plan left "creating" (Talos stopped mid-approval) is taken up again the same way on the next reconcile. One
window is left: if Talos dies between Gaia creating an issue and the idea recording it, carrying on creates that
one issue a second time (the failure message says to check Gaia first)."""

import html
import re

from ..config import log
from ..tracker import LinkRefused
from . import plan as plans
from . import policy, state

REQUEST = "External Request:"
DUPLICATE = re.compile(r"already|duplicate", re.I)


class Approval:
    def __init__(self, agent, client, tracker):
        self.agent, self.client, self.tracker = agent, client, tracker

    def run(self, idea_id, plan_id, on_created=None):
        """Create the plan's issues. `on_created()` runs last, only once every issue exists and is linked: not when
        creating or linking stops (the plan is failed and approving again carries on)."""
        data = self.client.idea(idea_id)
        idea = data["idea"]
        plan = next((p for p in data["plans"] if p["id"] == plan_id), None)
        if not plan or plan["status"] not in policy.RESUMABLE:
            return None                                  # handled already, or no longer approved
        self.client.set_plan_status(plan_id, "creating")
        issues = plan["body"]["issues"]
        refs = {i["key"]: f"{i['project_code']}-{i['number']}" for i in plan.get("issues") or []}
        latest = {}                                           # screen key -> id of its latest version
        for screen in data.get("screens") or []:
            latest[screen["key"]] = screen["id"]
        unattached, unestimated, gave_up = [], [], False
        home = self._home(idea)
        try:
            for issue in plans.ordered(issues):
                if issue["key"] in refs:
                    continue
                subject, text = issue["subject"], self.description(issue)
                if home and issue["project"] != home:
                    subject = subject if subject.startswith(REQUEST) else f"{REQUEST} {subject}"
                    text = self.request_notice(home, idea, self.agent.reviewer_name) + text
                made = self.tracker.create_issue(issue["project"], subject, text,
                                                 issue["type"], issue["priority"], issue["complexity"], idea["owner"],
                                                 issue.get("milestone") or plans.DEFAULT_MILESTONE)
                # attach before recording it: a recorded issue is skipped on retry, so its screens would never come
                unattached += self._attach(made["issueNumber"], issue.get("screens") or [], latest)
                self.client.add_issue(plan_id, issue["key"], made)
                refs[issue["key"]] = f"{made.get('projectShortcode')}-{made['issueNumber']}"
                # after recording it: a failed estimate is only reported, and no extra call widens the window above
                missed, gave_up = self._estimate(made["issueNumber"], refs[issue["key"]],
                                                 issue.get("estimateHours"), idea, gave_up)
                unestimated += missed
        except Exception as e:
            try:
                self.client.set_plan_status(plan_id, "failed", error=str(e))
                self._tell(idea, plan, refs, failed=str(e))
                self._tell_misses(idea_id, "screens could not be attached (attach them by hand)", unattached)
                self._tell_misses(idea_id, "estimates could not be logged (enter them by hand)", unestimated)
            except Exception as also:  # Gaia unreachable too: the plan stays "creating"; reconcile marks it failed
                log(f"idea #{idea_id}: creating plan v{plan['version']} stopped ({e}); recording that failed "
                    f"({also})", self.agent.name)
            return refs
        try:
            linked, refused = self._link(issues, refs)
        except Exception as e:                                # Gaia unreachable: approving again links the rest
            self.client.set_plan_status(plan_id, "failed", error=str(e))
            self.client.post(idea_id, "system", f"Created the issues but linking them stopped: {e}. "
                             f"Approve again to finish the links.")
            return refs
        self.client.set_plan_status(plan_id, "created")
        self.client.mark_created(idea_id)
        self._tell(idea, plan, refs, linked=linked, refused=refused)
        self._tell_misses(idea_id, "screens could not be attached (attach them by hand)", unattached)
        self._tell_misses(idea_id, "estimates could not be logged (enter them by hand)", unestimated)
        if on_created:
            on_created()
        return refs

    def _link(self, issues, refs):
        """A blocks link from each dependency to its dependent, once every issue exists. A link that exists already
        (approving again) counts as done; any other refusal is reported (a comment on the dependent, the idea chat) so a
        person links the pair by hand; no description text is written. Returns (links made or already there,
        [(dependent ref, dependency ref)] that Gaia refused)."""
        linked, refused = 0, []
        for issue in issues:
            for dep in issue["dependsOn"]:
                source, target = refs.get(dep, dep), refs[issue["key"]]
                try:
                    self.tracker.link_issues(self._number(source), self._number(target), "blocks")
                except LinkRefused as e:
                    if not DUPLICATE.search(str(e)):
                        self.tracker.comment(self._number(target), "Dependency not linked",
                                             f"<p>Gaia refused the link {html.escape(source)} blocks {html.escape(target)} "
                                             f"({html.escape(str(e))}). Link them by hand.</p>")
                        refused.append((target, source))
                        log(f"link {source} blocks {target} refused ({e}); reported, not linked", self.agent.name)
                        continue
                linked += 1
        return linked, refused

    @staticmethod
    def _number(ref):
        """The issue number of a ref such as agaia-4836."""
        return int(re.search(r"(\d+)$", ref).group(1))

    def _home(self, idea):
        """Name of the project the idea belongs to (None when it has none, as in the sim)."""
        pid = idea.get("projectId")
        if not pid:
            return None
        return next((name for name, i in self.tracker.project_ids().items() if str(i) == str(pid)), None)

    @staticmethod
    def request_notice(home, idea, owner):
        """First paragraph of an issue planned outside the idea's own project."""
        return (f'<p><strong>External Request</strong> from {html.escape(home)} '
                f'(idea "{html.escape(idea.get("title") or "")}", raised by {html.escape(owner)}). Evaluate it '
                f"before implementing it: accept, adapt or decline it on this issue.</p>")

    def _tell_misses(self, idea_id, what, missed):
        if missed:
            self.client.post(idea_id, "system", f"Some {what}: " + "; ".join(missed))

    def _estimate(self, number, ref, hours, idea, gave_up):
        """Log the plan's hours as the issue's Gaia estimate. Returns (what could not be logged, whether to give up
        on the rest): after one failure Gaia is not asked again. A plan written before estimates has none to log."""
        if not hours:
            return [f"{ref} (the plan has no estimate)"], gave_up
        if gave_up:
            return [f"{hours}h on {ref} (not tried after the first failure)"], True
        try:
            self.tracker.log_estimate(number, hours, f"Planned by {self.agent.display_name} (idea #{idea['id']})")
        except Exception as e:
            log(f"estimate {hours}h on {ref}: {e}", self.agent.name)
            return [f"{hours}h on {ref} ({e})"], True
        return [], False

    def _attach(self, number, keys, latest):
        """Attach the latest PNG of each screen key to the issue; returns what could not be attached."""
        missed = []
        for key in keys:
            try:
                self.tracker.attach_png(number, f"{key}.png", self.client.screen_png(latest[key]))
            except Exception as e:
                missed.append(f"{key}.png to #{number} ({e})")
                log(f"attach {key}.png to #{number}: {e}", self.agent.name)
        return missed

    @staticmethod
    def description(issue):
        """The issue's description plus "Estimated files" and "Screens" (the PNGs attached to it) lines. Dependencies
        are blocks links, made once every issue exists."""
        line = ""
        if issue.get("estimatedFiles"):
            line += f"<p><strong>Estimated files:</strong> {issue['estimatedFiles']}"
            line += f" ({html.escape(issue['sizeReason'])})</p>" if issue.get("sizeReason") else "</p>"
        shots = issue.get("screens") or []
        if shots:
            line += f"<p><strong>Screens:</strong> {', '.join(f'{k}.png' for k in shots)}</p>"
        return issue["description"].strip() + line

    def _tell(self, idea, plan, refs, failed=None, linked=0, refused=()):
        """A line in the idea for the engineer, and a note the agent gets at the start of its next turn."""
        home = self._home(idea)
        project = {i["key"]: i["project"] for i in plan["body"]["issues"]}

        def label(key):
            return f"{key}, external request to {project[key]}" if home and project.get(key, home) != home else key
        listed = ", ".join(f"{ref} ({label(key)})" for key, ref in refs.items()) or "none"
        total = len(plan["body"]["issues"])
        if failed:
            chat = (f"Created {len(refs)} of {total} issues from plan v{plan['version']}, then it stopped: {failed}. "
                    f"Approve again to create the rest.")
            note = f"The engineer approved plan v{plan['version']}; creating it stopped ({failed}). Created: {listed}."
        else:
            chat = f"Created {len(refs)} issue(s) from plan v{plan['version']}: {listed}."
            if linked or refused:
                chat += f" Linked {linked}"
                if refused:
                    chat += ", Gaia refused these links, link them by hand: " + ", ".join(f"{t} (on {s})" for t, s in refused)
                chat += "."
            note = f"The engineer approved plan v{plan['version']} and these issues were created: {listed}."
        self.client.post(idea["id"], "system", chat)
        state.update(self.agent.name, idea["id"], note=note)
