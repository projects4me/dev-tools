"""Projects4Me tracker access for one agent, reusing the gaia-mcp client (same code as the MCP server)."""

import html
import os
import ssl
import sys
import tempfile
import threading
import time
from pathlib import Path

from .dependency_gate import parse_dependencies
from .config import GAIA_MCP, TalosError

sys.path.insert(0, str(GAIA_MCP))
import server as gaia_mcp  # noqa: E402  (dev-tools/gaia-mcp/server.py)


def read_env_file(path):
    """KEY=VALUE pairs from an env file, without touching os.environ."""
    values = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip().strip('"').strip("'")
    return values


class LinkRefused(TalosError):
    """Gaia refused a link (422): the message is Gaia's own."""


class Tracker:
    """Gaia as one agent. Thread-safe: the listener and the worker share it."""

    def __init__(self, agent, gaia=None, env=None):
        """As the agent in its gaiaEnv file, or on a ready client (`gaia`) whose child-process settings are `env`."""
        self.agent = agent
        if gaia is None:
            env = {k: v for k, v in read_env_file(agent.gaia_env).items() if k.startswith("GAIA_")}
            gaia = gaia_mcp.Gaia()
            gaia.base = env.get("GAIA_URL", gaia.base).rstrip("/")
            gaia.email = env.get("GAIA_EMAIL", "")
            gaia.password = env.get("GAIA_PASSWORD", "")
            gaia.client_id = env.get("GAIA_CLIENT_ID", gaia.client_id)
            gaia.client_secret = env.get("GAIA_CLIENT_SECRET", "")
            if env.get("GAIA_CA_FILE"):
                gaia.ssl = ssl.create_default_context(cafile=env["GAIA_CA_FILE"])
        self.env = env
        self.gaia = gaia
        self.tools = gaia_mcp.Tools(gaia)
        self._lock = threading.RLock()
        self._milestones = {}            # project -> (names, read at)

    @classmethod
    def delegated(cls, agent, gaia_url, token):
        """Gaia as a Gaia-declared agent, on its delegated token (delegated_tokens.AgentToken): Talos' own calls ask
        the token for it, child processes read its file (GAIA_TOKEN_FILE). The agent's user is read once on it, for
        `user_id()` here and GAIA_EMAIL there (gaia-mcp finds the signed-in user by email)."""
        g = gaia_mcp.Gaia()
        g.base = gaia_url.rstrip("/")
        g.email = g.password = g.client_secret = ""
        g.token_file, g.token_source = None, token
        env = {"GAIA_URL": g.base, "GAIA_TOKEN_FILE": str(token.path)}
        try:
            users = g.find("user", f"(User.id : {agent.gaia_user_id})", limit=1)
        except gaia_mcp.GaiaError as e:
            raise TalosError(f"cannot read the agent's user: {e}")
        if not users or not users[0].get("email"):
            raise TalosError(f"the agent's user {agent.gaia_user_id} is not readable on its delegated token")
        g.user, g.email = users[0], str(users[0]["email"])
        env["GAIA_EMAIL"] = g.email
        return cls(agent, gaia=g, env=env)

    def fresh_token(self):
        """A newly granted delegated token for the agent's next run; returns the scope names it carries, or None
        when the agent has no delegated token (a local agent). Raises TalosError (Refused) when Gaia says no."""
        source = getattr(self.gaia, "token_source", None)
        return source.fresh() if hasattr(source, "fresh") else None

    def _call(self, fn, *args, **kwargs):
        with self._lock:
            try:
                return fn(*args, **kwargs)
            except gaia_mcp.GaiaError as e:
                raise TalosError(str(e))

    # -- identity --------------------------------------------------------------------------

    def token(self):
        return self._call(self.gaia.token)

    def user_id(self):
        return str(self._call(self.gaia.me)["id"])

    def project_ids(self):
        """Project name -> id for the agent's configured projects."""
        return {name: str(self._call(self.gaia.project, name)["id"]) for name in self.agent.projects}

    def visible_projects(self, names):
        """(project name -> id for the `names` this token can see, {name: why} for the others), read fresh so a new
        membership shows. Gaia unreachable raises TalosError: that says nothing about visibility."""
        self.gaia._projects = None
        self._call(self.gaia.projects)
        found, skipped = {}, {}
        for name in names:
            try:
                found[name] = str(self.gaia.project(name)["id"])
            except gaia_mcp.GaiaError as e:
                skipped[name] = str(e)
        return found, skipped

    # -- issues ----------------------------------------------------------------------------

    ISSUE_RELS = "issuestatus,issuetype,issuemilestone,project"

    def issue(self, number):
        """The fields Talos decides on, read fresh from Gaia (events are only hints)."""
        fields = self._fields(self._call(self.gaia.issue_by_number, number, rels=self.ISSUE_RELS))
        blockers = self._call(self.gaia.links_of, fields["number"])["blockedBy"]
        return self._with_blockers(fields, [b["issueNumber"] for b in blockers])

    @staticmethod
    def _with_blockers(fields, blockers):
        """The fields with dependsOn = the blocks-link sources plus the "Depends on" lines already in it (issues
        made before links stay gated), sorted and unique."""
        numbers = {int(n) for n in blockers or [] if n is not None} | set(fields["dependsOn"])
        return {**fields, "dependsOn": sorted(numbers)}

    def issues_in(self, project, milestone_prefix, skip_statuses=()):
        """The project's issues in milestones whose name starts with milestone_prefix (any case), as issue() reads
        them, leaving out skip_statuses. One query: Gaia's time grows with the rows it returns, and most are done."""
        p, _ = self._call(self.gaia.project_options, project, ("milestones",))
        prefix = milestone_prefix.lower()
        ids = [m["id"] for m in p.get("milestones") or [] if str(m.get("name") or "").lower().startswith(prefix)]
        if not ids:
            return []
        milestones = " OR ".join(f"(Issue.milestoneId : {i})" for i in ids)
        skips = "".join(f" AND (issuestatus.name !: {s})" for s in skip_statuses)
        rows = self._call(self.gaia.find, "issue", f"((Issue.projectId : {p['id']}) AND ({milestones}){skips})",
                          rels=self.ISSUE_RELS, limit=-1)
        blockers = self._call(self.gaia.blockers_in_project, p["id"])   # one link query for the whole scan
        return [self._with_blockers(self._fields(r), blockers.get(int(r["issueNumber"])))
                for r in rows if r.get("issueNumber")]

    @staticmethod
    def _fields(i):
        return {
            "number": int(i.get("issueNumber")),
            "id": i.get("id"),
            "status": (i.get("issuestatus") or {}).get("name") or i.get("status"),
            "assignee": str(i.get("assignee") or ""),
            "type": (i.get("issuetype") or {}).get("name") or i.get("type"),
            "modifiedUser": str(i.get("modifiedUser") or ""),
            "modified": i.get("dateModified"),
            "priority": str(i.get("priority") or "").lower(),
            "project": (i.get("project") or {}).get("name"),
            "milestone": (i.get("issuemilestone") or {}).get("name"),
            "complexity": gaia_mcp.read_complexity(i.get("description")),
            "dependsOn": parse_dependencies(i.get("description")),
        }

    def open_issues(self):
        """Every issue in the projects this agent sees, as {number, project, status, description} (the caller drops
        the finished ones, so an issue without a status row is kept); for the one-off dependency migration."""
        out = []
        for p in self._call(self.gaia.projects):
            rows = self._call(self.gaia.find, "issue",
                              f"(Issue.projectId : {p['id']})",
                              rels="issuestatus", limit=-1)
            out.extend({"number": int(r["issueNumber"]), "project": p.get("name"),
                        "status": (r.get("issuestatus") or {}).get("name") or r.get("status"),
                        "description": r.get("description")}
                       for r in rows if r.get("issueNumber") and not self.gaia.is_deleted(r))
        return out

    def blocks_links(self):
        """{target issue number: {source numbers}} for the blocks links of every project this agent sees."""
        out = {}
        for p in self._call(self.gaia.projects):
            for target, sources in self._call(self.gaia.blockers_in_project, p["id"]).items():
                out.setdefault(target, set()).update(sources)
        return out

    def issue_exists(self, number):
        """Whether the issue is visible to this agent; Gaia being unreachable raises TalosError, not False."""
        rows = self._call(self.gaia.find, "issue", f"(Issue.issueNumber : {int(number)})", rels="", limit=-1)
        return any(not self.gaia.is_deleted(r) for r in rows)

    def link_issues(self, source, target, link_type):
        """Link two issues (`source` blocks / relates / splits `target`). Gaia's refusal (a cycle, a duplicate, another
        workspace) raises LinkRefused with Gaia's message; Gaia being unreachable raises plain TalosError."""
        with self._lock:
            try:
                return self.gaia.link_issues(source, target, link_type)
            except gaia_mcp.GaiaValidationError as e:
                raise LinkRefused(str(e))
            except gaia_mcp.GaiaError as e:
                raise TalosError(str(e))

    def unlink_issues(self, link_id):
        """Remove a link by its id (`link_issues` returns it as `linkId`); TalosError when Gaia refuses or can't be read."""
        with self._lock:
            try:
                self.gaia.unlink(link_id)
            except gaia_mcp.GaiaError as e:
                raise TalosError(str(e))

    def status_of(self, number):
        """The issue's status name alone (no other relations); TalosError when Gaia can't be read."""
        i = self._call(self.gaia.issue_by_number, number, rels="issuestatus")
        return (i.get("issuestatus") or {}).get("name") or i.get("status")

    def statuses_of(self, numbers):
        """{issue number: status name or None when it has none}; a TalosError when any can't be read, which is not
        the same as the dependency being unfinished."""
        return {number: self.status_of(number) for number in numbers}

    def assigned_issue_numbers(self, project_id, user_id):
        rows = self._call(self.gaia.find, "issue",
                          f"((Issue.projectId : {project_id}) AND (Issue.assignee : {user_id}))",
                          limit=-1)
        return sorted(int(r["issueNumber"]) for r in rows if r.get("issueNumber"))

    def comment(self, number, title, body_html):
        text = f"<p><strong>{html.escape(title)}</strong></p>{body_html}"
        return self._call(self.tools.add_comment, {"issue_number": number, "comment": text})

    def set_status(self, number, status):
        return self._call(self.tools.update_issue, {"issue_number": number, "status": status})

    def assign(self, number, assignee):
        """Set only the assignee; the status stays, so the new assignee's own action for it runs."""
        return self._call(self.tools.update_issue, {"issue_number": number, "assignee": assignee})

    def append_description(self, number, html_text):
        """Add HTML at the end of the issue's description."""
        current = self._call(self.gaia.issue_by_number, number, rels="").get("description") or ""
        return self._call(self.tools.update_issue, {"issue_number": number, "description": current + html_text})

    def hand_off(self, number, status, assignee):
        return self._call(self.tools.update_issue,
                          {"issue_number": number, "status": status, "assignee": assignee})

    def create_issue(self, project, subject, description, type_, priority, complexity, assignee, milestone):
        """Create an issue as this agent; returns gaia-mcp's summary (issueNumber, projectShortcode, url, ...)."""
        return self._call(self.tools.create_issue, {
            "project": project, "subject": subject, "description": description, "type": type_,
            "priority": priority, "complexity": complexity, "assignee": assignee, "milestone": milestone})["created"]

    DAY_MINUTES = 480       # a Gaia time log's day is 8 hours, as gaia-mcp log_time counts it

    def log_estimate(self, number, hours, description):
        """Log `hours` (steps of 0.5) as the issue's estimate, as days, hours and minutes."""
        minutes = round(hours * 60)
        return self._call(self.tools.log_time, {
            "issue_number": number, "kind": "estimate", "description": description,
            "days": minutes // self.DAY_MINUTES, "hours": minutes % self.DAY_MINUTES // 60, "minutes": minutes % 60})

    MILESTONES_TTL = 600

    def milestones(self, project):
        """The project's milestone names, re-read at most every 10 minutes (a new one shows up without a restart)."""
        with self._lock:
            names, at = self._milestones.get(project, (None, 0))
            if names is None or time.monotonic() - at > self.MILESTONES_TTL:
                options = self._call(self.gaia.project, project, "milestones")
                names = [m["name"] for m in options.get("milestones") or []]
                self._milestones[project] = (names, time.monotonic())
            return names

    def attach_png(self, number, name, png):
        """Attach PNG bytes to an issue as `name` (it shows in the issue's Files box)."""
        with tempfile.TemporaryDirectory(prefix="talos-attach-") as tmp:
            path = Path(tmp) / name
            path.write_bytes(png)
            return self._call(self.tools.attach_file, {"issue_number": number, "file_path": str(path)})

    # -- workflow 'Run agent' steps (workflow_steps.py) ---------------------------------------

    def issue_by_id(self, issue_id):
        """issue() by the issue's record id, as a workflow step names it."""
        fields = self._fields(self._call(self.gaia.issue_by_id, issue_id, rels=self.ISSUE_RELS))
        blockers = self._call(self.gaia.links_of, fields["number"])["blockedBy"]
        return self._with_blockers(fields, [b["issueNumber"] for b in blockers])

    def milestone(self, milestone_id):
        """A milestone by its record id, as gaia-mcp's get_milestone gives it (name, status, dates, project, issue
        counts by status)."""
        m = self._call(self.gaia.milestone_by_id, milestone_id)
        project = next((p for p in self._call(self.gaia.projects) if str(p.get("id")) == str(m.get("projectId"))),
                       None)
        if not project:
            raise TalosError(f"Milestone {milestone_id} is in a project {self.agent.display_name} can't see.")
        return self._call(self.tools.get_milestone, {"project": project.get("shortCode") or project.get("name"),
                                                     "id": milestone_id})

    def actor_step(self, step_id):
        return self._call(self.gaia.actor_step, step_id)

    def actor_steps(self, user_id, status):
        """The agent's steps in a status (pending, claimed, ...)."""
        return self._call(self.gaia.actor_steps, user_id, status)

    def claim_step(self, step_id):
        """TalosError when Gaia refuses, e.g. the step is no longer pending."""
        return self._call(self.gaia.update_actor_step, step_id, {"status": "claimed"})

    def report_step(self, step_id, outcome, comment):
        return self._call(self.gaia.update_actor_step, step_id, {"outcome": outcome, "comment": comment})

    def agent_spec(self, agent_id):
        return self._call(self.gaia.agent_spec_by_id, agent_id)

    # -- ideas -----------------------------------------------------------------------------

    def tool(self, name, args):
        """A gaia-mcp tool by its method name (e.g. "get_idea"), as this agent."""
        return self._call(getattr(self.tools, name), args)

    def download(self, upload_id):
        """An upload's bytes (e.g. an idea screen's PNG)."""
        return self._call(self.gaia.download, upload_id)

    def project_codes(self):
        """Project name -> short code for the agent's configured projects."""
        visible = {p["name"]: p["shortCode"] for p in self._call(self.tools.list_projects, {})["projects"]}
        return {name: visible[name] for name in self.agent.projects if name in visible}

    # -- for child processes ----------------------------------------------------------------

    def child_env(self):
        """Environment for `claude`, so the gaia MCP server and dev-tools/ai sign in as this agent."""
        return {**os.environ, **self.env}
