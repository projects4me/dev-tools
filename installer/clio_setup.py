"""`p4m clio setup`: the Gaia side of local Clio (Docs Ask/Review), done through Gaia's API as the local admin.

Each step reuses what exists and changes only what differs:
  1. Ares' own service client (kind `ares`, rbac D-072): the one in p4m.env when Gaia knows it as an active `ares`
     client, else a new one enrolled with an admin enrollment token (D-070). The new secret is handed to
     `save_credentials` the moment it arrives (Gaia shows it once) and is never printed.
  2. The Clio agent in the project's workspace (D-067): bound to that ares client (`runtimeId`, D-080) with the
     delegation scopes Clio uses.
  3. Its user's membership of the project: Doc and Docassist are project-scoped (members only).
  4. The project's AI settings (Projectai): on, provider anthropic, Clio acting, local limits on a new row.

No permission is written: Gaia resolves permissions permissively, so an agent user without roles is narrowed only
by its delegated token's scopes, and the membership is what opens the project. What the API can't do (the ares
client's `agent.delegate`/`agent.get` scopes, D-080) or the setup can't know (no ANTHROPIC_API_KEY) is reported as
missing instead.
"""

import json

AGENT_NAME = "Clio"
ARES_KIND = "ares"
ARES_CLIENT_NAME = "Ares (local)"
# Clio reads docs and their assists, writes its answers and reads user names (aa-5394).
DELEGATION_SCOPES = ("doc.get", "docassist.get", "docassist.update", "user.get")
# Ares lists and delegates to the agents bound to it; not in the ares kind's default scopes (D-080).
ARES_DELEGATION_SCOPES = ("agent.delegate", "agent.get")
PROVIDER = "anthropic"
LOCAL_LIMITS = {"userRequestsPerHour": 60, "projectRequestsPerHour": 300, "userBudgetUsd": 5, "projectBudgetUsd": 50}
LIVE_ACCOUNT = ("active", "invited")


class SetupError(Exception):
    """A step can't go on (unknown project, project without a workspace, Gaia refused a change)."""


class Report:
    def __init__(self):
        self.done: list[str] = []
        self.missing: list[str] = []
        self.credentials_changed = False     # a new ares client was saved: the ares container needs recreating


def scopes_of(value) -> list[str]:
    """A scope list as Gaia returns it: a list, or the JSON text of one."""
    if isinstance(value, list):
        return [str(s) for s in value]
    try:
        parsed = json.loads(value or "[]")
    except ValueError:
        return []
    return [str(s) for s in parsed] if isinstance(parsed, list) else []


def _one(rows, **match):
    """The first row whose fields equal `match` (Gaia's `:` filter is not an exact match)."""
    return next((r for r in rows if all(str(r.get(k) or "") == str(v) for k, v in match.items())), None)


def _body(module, attributes, record_id=None):
    data = {"type": module, "attributes": dict(attributes)}
    if record_id:
        data["id"] = record_id
        data["attributes"]["id"] = record_id
    return {"data": data}


class ClioSetup:
    """The setup steps on a gaia-mcp `Gaia` signed in as the local admin.

    enroll(token) -> {clientId, clientSecret, serviceClientId}: a service enrollment with an admin token.
    save_credentials(client_id, client_secret): writes Ares' sign-in to p4m.env.
    """

    def __init__(self, admin, enroll, save_credentials, domain):
        self.admin = admin
        self.enroll = enroll
        self.save_credentials = save_credentials
        self.domain = domain
        self.report = Report()

    def run(self, cfg: dict, project_code: str | None = None) -> Report:
        if not cfg.get("ANTHROPIC_API_KEY"):
            self.report.missing.append("ANTHROPIC_API_KEY is empty in p4m.env: Clio can't call the model; set it, "
                                       "then `p4m up ares`")
        client = self.ares_client(cfg)
        self.check_ares_scopes(client)
        if not project_code:
            self.report.missing.append("no project: run `p4m clio setup --project <shortcode>` to add the Clio "
                                       "agent and turn AI on for a project")
            return self.report
        project = self.project(project_code)
        agent = self.agent(project, client["id"])
        self.membership(project, agent)
        self.projectai(project, agent)
        return self.report

    # -- 1. Ares' service client -------------------------------------------------------------------

    def ares_client(self, cfg: dict) -> dict:
        client_id = cfg.get("GAIA_CLIENT_ID")
        if client_id:
            found = self._service_client(client_id)
            if found and found.get("kind") == ARES_KIND and found.get("status") == "active":
                self.report.done.append(f"ares client {client_id} (kind ares) from p4m.env")
                return found
            why = ("Gaia doesn't know it" if not found else
                   f"it is {found.get('status')}" if found.get("kind") == ARES_KIND else
                   f"it is kind {found.get('kind')}, not ares")
            self.report.done.append(f"replacing the ares client {client_id} in p4m.env: {why}")
            if found and found.get("status") == "active":
                self.report.missing.append(f"the old client {client_id} is no longer used: disable it in Settings "
                                           f"→ Services")
        return self._enroll_ares()

    def _service_client(self, client_id):
        return _one(self.admin.find("serviceclient", f"(Serviceclient.clientId : {client_id})"), clientId=client_id)

    def _enroll_ares(self) -> dict:
        issued = self.admin.flatten(self.admin.request("POST", "serviceenrollmenttoken", body=_body(
            "serviceenrollmenttoken", {"name": ARES_CLIENT_NAME, "kind": ARES_KIND})))
        token = issued[0].get("token") if issued else None
        if not token:
            raise SetupError("Gaia's enrollment token reply has no token")
        delivered = self.enroll(token)
        self.save_credentials(delivered["clientId"], delivered["clientSecret"])
        self.report.credentials_changed = True
        self.report.done.append(f"enrolled ares client {delivered['clientId']} (kind ares); saved to p4m.env")
        client = self._service_client(delivered["clientId"])
        if not client:
            raise SetupError(f"Gaia doesn't list the new ares client {delivered['clientId']}")
        return client

    def check_ares_scopes(self, client: dict) -> None:
        lacking = [s for s in ARES_DELEGATION_SCOPES if s not in scopes_of(client.get("scopes"))]
        if lacking:
            self.report.missing.append(
                f"the ares client lacks {', '.join(lacking)}, so Ares can't act as Clio. Gaia's API can't add scopes "
                f"to a client (D-080): add them to serviceclients.scopes of record {client['id']} by hand "
                f"(`p4m db psql`), then `p4m restart ares`")

    # -- 2. The Clio agent -------------------------------------------------------------------------

    def project(self, code: str) -> dict:
        project = _one(self.admin.find("project", f"(Project.shortCode : {code})"), shortCode=code)
        if not project:
            raise SetupError(f"no project with shortcode '{code}' in local Gaia")
        if not project.get("workspaceId"):
            raise SetupError(f"project '{code}' has no workspace; an agent works in one workspace only")
        return project

    def agent(self, project: dict, runtime_id: str) -> dict:
        workspace_id = project["workspaceId"]
        found = _one(self.admin.find("agent", f"((Agent.name : {AGENT_NAME}) AND (Agent.workspaceId : {workspace_id}))",
                                     limit=-1), name=AGENT_NAME, workspaceId=workspace_id)
        if not found:
            created = self.admin.flatten(self.admin.request("POST", "agent", body=_body("agent", {
                "name": AGENT_NAME, "email": f"clio.{workspace_id[:8]}@{self.domain}", "workspaceId": workspace_id,
                "runtimeId": runtime_id, "delegationScopes": list(DELEGATION_SCOPES),
                "purpose": "Docs Ask and Review in this workspace, run by Ares"})))
            if not created:
                raise SetupError("Gaia's reply to creating the Clio agent has no agent")
            self.report.done.append(f"created agent {AGENT_NAME} ({created[0]['id']}) bound to the ares client")
            self._check_account(created[0])
            return created[0]
        changes = {}
        if found.get("runtimeId") != runtime_id:
            changes["runtimeId"] = runtime_id
        scopes = scopes_of(found.get("delegationScopes"))
        if any(s not in scopes for s in DELEGATION_SCOPES):
            changes["delegationScopes"] = scopes + [s for s in DELEGATION_SCOPES if s not in scopes]
        if changes:
            found = self.admin.flatten(self.admin.request("PATCH", f"agent/{found['id']}",
                                                          body=_body("agent", changes, found["id"])))[0]
        self.report.done.append(f"agent {AGENT_NAME} ({found['id']})" +
                                (f": set {', '.join(changes)}" if changes else " already set up"))
        self._check_account(found)
        return found

    def _check_account(self, agent: dict) -> None:
        user = self.admin.flatten(self.admin.request("GET", f"user/{agent['userId']}"))
        status = str((user[0] if user else {}).get("accountStatus") or "").lower()
        if status not in LIVE_ACCOUNT:
            self.report.missing.append(f"{AGENT_NAME}'s user {agent['userId']} is {status or 'unknown'}: "
                                       "activate it in Settings → Users")

    # -- 3. Membership -----------------------------------------------------------------------------

    def membership(self, project: dict, agent: dict) -> None:
        query = f"((Membership.projectId : {project['id']}) AND (Membership.userId : {agent['userId']}))"
        if _one(self.admin.find("membership", query, limit=-1), projectId=project["id"], userId=agent["userId"]):
            self.report.done.append(f"{AGENT_NAME} is a member of {project['shortCode']}")
            return
        self.admin.request("POST", "membership", body=_body("membership", {
            "projectId": project["id"], "userId": agent["userId"]}))
        self.report.done.append(f"added {AGENT_NAME} to {project['shortCode']}")

    # -- 4. Project AI settings --------------------------------------------------------------------

    def projectai(self, project: dict, agent: dict) -> None:
        found = _one(self.admin.find("projectai", f"(Projectai.projectId : {project['id']})"), projectId=project["id"])
        wanted = {"enabled": True, "provider": PROVIDER, "agentId": agent["id"]}
        if not found:
            self.admin.request("POST", "projectai", body=_body("projectai", {
                "projectId": project["id"], **wanted, **LOCAL_LIMITS}))
            self.report.done.append(f"AI on for {project['shortCode']} ({PROVIDER}, {AGENT_NAME} acting, local limits)")
            return
        changes = {k: v for k, v in wanted.items() if k != "enabled" and found.get(k) != v}
        if not _truthy(found.get("enabled")):    # Gaia may return it as 1 or "1"
            changes["enabled"] = True
        if changes:
            self.admin.request("PATCH", f"projectai/{found['id']}", body=_body("projectai", changes, found["id"]))
        self.report.done.append(f"AI for {project['shortCode']}" +
                                (f": set {', '.join(changes)}" if changes else " already on with Clio acting"))


def _truthy(value) -> bool:
    return str(value).lower() in ("1", "true")
