#!/usr/bin/env python3
"""
gaia-mcp — MCP server that lets Claude Code work with Projects4Me issues through Gaia's REST API.

Pure Python standard library (like p4m). Speaks MCP over stdio (newline-delimited JSON-RPC 2.0).
It signs in to Gaia with OAuth2 client_credentials grant as a dedicated agent and only calls /api/v1/*,
so Gaia's ACL applies to everything it does.

Settings come from the environment, or from gaia-mcp.env next to this file (see gaia-mcp.env.example).
"""

import base64
import contextlib
import http.client
import json
import mimetypes
import os
import re
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
# This machine's settings and state live in the dev-tools checkout, also when the code runs from the runtime copy
# (<workspace>/.dev-tools-runtime, see `p4m runtime`), so their paths don't depend on which copy is running.
LOCAL_DIR = os.path.join(os.path.dirname(os.path.dirname(HERE)), "dev-tools", "gaia-mcp")
SERVER_NAME = "gaia"
SERVER_VERSION = "0.1.0"
SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
PRIORITIES = ("blocker", "critical", "high", "medium", "low")
# A project's hasMany relations the issue tools resolve names against. Each is read in its own request: asking for
# several in one multiplies their rows in Gaia and can run it out of memory (adt-4217).
PROJECT_RELS = ("members", "milestones", "issuetypes", "issuestatuses")
NOT_JSON = "raw"     # _http's key for a reply that isn't JSON (e.g. a PHP fatal-error page)
# Recommended model for the agent that works the issue (simple -> Sonnet, complex -> Opus). Gaia has no
# field for it, so it lives in the description as a "Complexity: <value>" line; Talos reads it back.
COMPLEXITIES = ("simple", "complex")
COMPLEXITY_LINE = re.compile(r"<p>\s*Complexity:\s*(?:simple|complex)\s*</p>", re.IGNORECASE)


def read_complexity(description):
    """The issue's complexity marker ('simple' or 'complex'), or None. The last marker wins."""
    text = re.sub(r"<[^>]+>", " ", description or "")
    found = re.findall(r"Complexity:\s*(simple|complex)\b", text, re.IGNORECASE)
    return found[-1].lower() if found else None


def with_complexity(description, complexity):
    """The description with exactly one complexity marker, at the end."""
    value = str(complexity).strip().lower()
    if value not in COMPLEXITIES:
        raise GaiaError(f"Unknown complexity '{complexity}'. Options: {', '.join(COMPLEXITIES)}.")
    body = COMPLEXITY_LINE.sub("", description or "").rstrip()
    return f"{body}<p>Complexity: {value}</p>"


def log(msg):
    """stdout carries the protocol, so diagnostics go to stderr."""
    print(f"[gaia-mcp] {msg}", file=sys.stderr, flush=True)


def load_env_file(path):
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


class GaiaError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class UnconfirmedWrite(GaiaError):
    """A content write whose outcome is unknown (lost answer, unconfirmed reply): it may have landed."""


def doc_ref(value):
    """A doc or doclink id, checked before it goes into a query or a path (Gaia pastes clause values into PHQL)."""
    ref = str(value or "").strip()
    if not re.fullmatch(r"[\w-]+", ref):
        raise GaiaError(f"'{value}' is not a doc id (use the id gaia_list_docs returns).")
    return ref


class GaiaValidationError(GaiaError):
    """Gaia refused the request with a 422 (e.g. a link that would make a cycle): the message is Gaia's own."""


def validation_message(payload):
    """The readable reasons in a 422 reply (JSON:API errors, or a plain message), else the reply itself."""
    errors = payload.get("errors") if isinstance(payload, dict) else None
    reasons = [e.get("detail") or e.get("title") or e.get("message") for e in errors or [] if isinstance(e, dict)]
    reasons = [r for r in reasons if r]
    if reasons:
        return "; ".join(reasons)
    if isinstance(payload, dict) and payload.get("message"):
        return str(payload["message"])
    return json.dumps(payload)[:500]


# ---------------------------------------------------------------------------------------------
# Gaia client
# ---------------------------------------------------------------------------------------------

def read_token_file(path):
    """The access token in GAIA_TOKEN_FILE. Read on every call: its owner renews it while the process runs."""
    try:
        with open(path, encoding="utf-8") as f:    # closed at once: an open handle blocks Talos' rename on Windows
            token = f.read().strip()
    except OSError as e:
        raise GaiaError(f"Cannot read GAIA_TOKEN_FILE {path}: {e.strerror or e}")
    if not token:
        raise GaiaError(f"GAIA_TOKEN_FILE {path} is empty.")
    return token


class Gaia:
    def __init__(self):
        self.base = os.environ.get("GAIA_URL", "https://api.local-projects4.me").rstrip("/")
        self.email = os.environ.get("GAIA_EMAIL", "")
        self.password = os.environ.get("GAIA_PASSWORD", "")     # set: password grant; empty: client_credentials
        self.client_id = os.environ.get("GAIA_CLIENT_ID", "projects4me")
        self.client_secret = os.environ.get("GAIA_CLIENT_SECRET", "")
        self.timeout = float(os.environ.get("GAIA_TIMEOUT", "30"))
        ca_file = os.environ.get("GAIA_CA_FILE") or None
        # On Windows the default context also loads the system root store, where `p4m trust` puts its CA.
        self.ssl = ssl.create_default_context(cafile=ca_file)
        self.access_token = None
        self.refresh_token = None
        self.expires_at = 0
        # A token someone else keeps fresh (Talos' delegated token for an agent): read before each call, never signed
        # in for. GAIA_TOKEN_FILE names a file holding it; a caller in the same process sets token_source instead.
        self.token_file = os.environ.get("GAIA_TOKEN_FILE") or None
        self.token_source = None
        self.user = None
        self._projects = None
        self._type_labels = None

    # -- HTTP --------------------------------------------------------------------------------

    def _http(self, method, path, params=None, body=None, form=None, auth=True):
        url = f"{self.base}/api/v1/{path.lstrip('/')}"
        if params:
            url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        headers = {"Accept": "application/json"}
        data = None
        if form is not None:
            data = urllib.parse.urlencode(form).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        elif body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/vnd.api+json"
        if auth:
            headers["Authorization"] = f"Bearer {self.token()}"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=self.ssl) as resp:
                raw = resp.read().decode("utf-8", "replace")
                status = resp.status
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            status = e.code
        except urllib.error.URLError as e:
            raise GaiaError(f"Cannot reach Gaia at {self.base}: {e.reason}")
        try:
            payload = json.loads(raw) if raw.strip() else {}
        except ValueError:
            payload = {NOT_JSON: raw[:2000]}
        return status, payload

    def upload(self, name, content, fields):
        """Multipart POST to /upload, the same request Prometheus' file drop zone sends. Returns Gaia's JSON reply."""
        boundary = f"----gaia-mcp-{os.urandom(8).hex()}"
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        parts = []
        for key, value in fields.items():
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode())
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
                     f'Content-Type: {mime}\r\n\r\n'.encode() + content + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        body = b"".join(parts)
        for attempt in (1, 2):
            req = urllib.request.Request(f"{self.base}/api/v1/upload", data=body, method="POST", headers={
                "Accept": "application/json", "Authorization": f"Bearer {self.token()}",
                "Content-Type": f"multipart/form-data; boundary={boundary}"})
            try:
                with urllib.request.urlopen(req, timeout=self.timeout, context=self.ssl) as resp:
                    raw = resp.read().decode("utf-8", "replace")
                    return json.loads(raw) if raw.strip() else {}
            except urllib.error.HTTPError as e:
                if e.code == 401 and attempt == 1:
                    self.access_token = None
                    continue
                raise GaiaError(f"Gaia upload returned {e.code}: {e.read().decode('utf-8', 'replace')[:500]}")
            except urllib.error.URLError as e:
                raise GaiaError(f"Cannot reach Gaia at {self.base}: {e.reason}")

    def download(self, upload_id):
        """The bytes of an upload (GET /upload/{id} streams the file itself)."""
        for attempt in (1, 2):
            req = urllib.request.Request(f"{self.base}/api/v1/upload/{urllib.parse.quote(str(upload_id))}",
                                         method="GET", headers={"Authorization": f"Bearer {self.token()}"})
            try:
                with urllib.request.urlopen(req, timeout=self.timeout, context=self.ssl) as resp:
                    return resp.read()
            except urllib.error.HTTPError as e:
                if e.code == 401 and attempt == 1:
                    self.access_token = None
                    continue
                raise GaiaError(f"Gaia download of upload {upload_id} returned {e.code}: "
                                f"{e.read().decode('utf-8', 'replace')[:500]}")
            except urllib.error.URLError as e:
                raise GaiaError(f"Cannot reach Gaia at {self.base}: {e.reason}")

    def request(self, method, path, params=None, body=None):
        status, payload = self._http(method, path, params=params, body=body)
        if status == 401:
            # Token expired or revoked: sign in again once and retry.
            self.access_token = None
            status, payload = self._http(method, path, params=params, body=body)
        if method == "GET" and (status >= 500 or not_json(payload)):
            # Gaia crashed on this request (e.g. it ran out of memory): a read is safe to try once more.
            status, payload = self._http(method, path, params=params, body=body)
        if not_json(payload):
            raise GaiaError(f"Gaia {method} {path} failed ({status}, no JSON reply): {page_text(payload[NOT_JSON])}")
        if status == 422:
            raise GaiaValidationError(validation_message(payload), status)
        if status >= 400:
            raise GaiaError(f"Gaia {method} {path} returned {status}: {json.dumps(payload)[:1500]}", status)
        return payload

    def anonymous(self, method, path, params=None, body=None, form=None):
        """A call without a token (e.g. a service's enrollment request and poll). Returns (status, payload)."""
        return self._http(method, path, params=params, body=body, form=form, auth=False)

    # -- Auth --------------------------------------------------------------------------------

    def forget_token(self):
        """Drop the cached signed-in token after a service refused it, so the next token() signs in again."""
        self.access_token = None

    def token(self):
        if self.token_source:
            return self.token_source()
        if self.token_file:
            return read_token_file(self.token_file)
        if self.access_token and time.time() < self.expires_at - 60:
            return self.access_token
        if self.refresh_token and self._grant({"grant_type": "refresh_token",
                                               "refresh_token": self.refresh_token}, quiet=True):
            return self.access_token
        if not self.client_id or not self.client_secret:
            raise GaiaError("GAIA_CLIENT_ID and GAIA_CLIENT_SECRET are not set. "
                            "Put them in dev-tools/gaia-mcp/gaia-mcp.env.")
        self._grant(self.sign_in_form())
        return self.access_token

    def sign_in_form(self):
        """A user agent (GAIA_EMAIL + GAIA_PASSWORD, with the shared app client) signs in with the password grant;
        an agent with its own OAuth client (no GAIA_PASSWORD) with client_credentials."""
        if not self.password:
            return {"grant_type": "client_credentials"}
        if not self.email:
            raise GaiaError("GAIA_PASSWORD is set but GAIA_EMAIL is not. Put both in dev-tools/gaia-mcp/gaia-mcp.env.")
        return {"grant_type": "password", "email": self.email, "password": self.password}

    def _grant(self, form, quiet=False):
        form = dict(form, client_id=self.client_id, client_secret=self.client_secret)
        status, payload = self._http("POST", "token", form=form, auth=False)
        if status != 200 or "access_token" not in payload:
            self.refresh_token = None
            if quiet:
                return False
            # Never echo the request; it holds the client secret (and the password).
            raise GaiaError(f"Gaia sign-in failed ({status}): {payload.get('error_description') or payload.get('error') or payload}")
        self.access_token = payload["access_token"]
        self.refresh_token = payload.get("refresh_token")
        self.expires_at = time.time() + int(payload.get("expires_in", 3600))
        return True

    def me(self):
        if self.user is None:
            if not re.fullmatch(r"[\w.+-]+@[\w.-]+", self.email):
                raise GaiaError(f"GAIA_EMAIL '{self.email}' does not look like an email address "
                                "(the agent's email, used to find its user record).")
            users =self.find("user", f"(User.email : {self.email})", fields=None, limit=1)
            if not users:
                raise GaiaError(f"Signed in, but no user record was found for {self.email}.")
            self.user = users[0]
        return self.user

    # -- JSON:API helpers ----------------------------------------------------------------------

    @staticmethod
    def flatten(payload):
        """Turn a JSON:API document into plain dicts, with relationships resolved from `included`."""
        included = {(i.get("type"), i.get("id")): i for i in payload.get("included", []) or []}

        def one(res):
            out = {"id": res.get("id")}
            out.update(res.get("attributes") or {})
            for rel, val in (res.get("relationships") or {}).items():
                data = val.get("data") if isinstance(val, dict) else None
                if data is None:
                    continue
                refs = data if isinstance(data, list) else [data]
                resolved = []
                for ref in refs:
                    inc = included.get((ref.get("type"), ref.get("id")))
                    item = {"id": ref.get("id")}
                    if inc:
                        item.update(inc.get("attributes") or {})
                    resolved.append(item)
                out[rel] = resolved if isinstance(data, list) else (resolved[0] if resolved else None)
            return out

        data = payload.get("data")
        if data is None:
            return []
        return [one(r) for r in data] if isinstance(data, list) else [one(data)]

    def find(self, module, query=None, rels=None, fields=None, sort=None, order=None, limit=None, page=None):
        params = {"query": query, "rels": rels, "fields": fields, "sort": sort, "order": order,
                  "limit": limit, "page": page}
        return self.flatten(self.request("GET", module, params=params))

    # -- Domain lookups ------------------------------------------------------------------------

    def projects(self):
        if self._projects is None:
            self._projects = self.find("project", limit=-1)
        return self._projects

    def project(self, name_or_code, rels=None):
        key = (name_or_code or "").strip().lower()
        matches = [p for p in self.projects()
                   if (p.get("name") or "").lower() == key or (p.get("shortCode") or "").lower() == key]
        if not matches:
            raise GaiaError(f"No project named or short-coded '{name_or_code}' is visible to {self.email}.")
        if len(matches) > 1:
            names = ", ".join(f"{p.get('name')} ({p.get('shortCode')})" for p in matches)
            raise GaiaError(f"'{name_or_code}' matches more than one project: {names}. Use the short code.")
        p = dict(matches[0])
        for rel in [r.strip() for r in (rels or "").split(",") if r.strip()]:
            # one relation per request (see PROJECT_RELS); no rows is an error, never a project without the relation
            found = self.find("project", f"(Project.id : {p['id']})", rels=rel, limit=-1)
            if not found:
                raise GaiaError(f"Gaia returned no project {p.get('name')} when asked for its {rel}.")
            # Gaia returns soft-deleted rows (deleted: 1) in a project's relations; they are not there for us
            p[rel] = [r for r in (found[0].get(rel) or []) if not self.is_deleted(r)]
        return p

    @staticmethod
    def is_deleted(row):
        return isinstance(row, dict) and str(row.get("deleted") or "0").strip().lower() not in ("0", "false", "")

    def project_options(self, project, needs=PROJECT_RELS):
        """The project with the relations in `needs` (each its own request), and the statuses an issue can take: the
        project's own, else the system ones; none when `needs` leaves out issuestatuses."""
        p = self.project(project, rels=",".join(needs))
        if "issuestatuses" not in needs:
            return p, []
        statuses = p.get("issuestatuses") or []
        if not statuses:
            statuses = self.find("issuestatus", "(Issuestatus.system : 1)", limit=-1)
        return p, statuses

    def type_labels(self):
        """Issue type value -> en-us label. Gaia adds `translations` only when issue types are read directly, not
        to an issuetype included with a project or issue. Empty when Gaia has no labels or won't list the types."""
        if self._type_labels is None:
            try:
                types = self.find("issuetype", limit=-1)
            except GaiaError:
                types = []
            self._type_labels = {t["name"]: t["translations"]["en-us"] for t in types
                                 if t.get("name") and isinstance(t.get("translations"), dict)
                                 and t["translations"].get("en-us")}
        return self._type_labels

    @staticmethod
    def pick(items, value, label, key="name", alias=None):
        """The item whose `key`, id or alias (e.g. a translated label) is `value`, ignoring case."""
        if value is None:
            return None
        alias = alias or (lambda item: None)
        v = str(value).strip().lower()
        for item in items:
            if v in (str(item.get(key) or "").lower(), str(item.get("id") or "").lower(),
                     str(alias(item) or "").lower()):
                return item
        options = ", ".join(sorted(str(alias(i) or i.get(key)) for i in items if i.get(key)))
        raise GaiaError(f"Unknown {label} '{value}'. Options: {options or 'none'}.")

    def member(self, project, who):
        if who is None:
            return None
        if str(who).strip().lower() in ("me", "self"):
            return self.me()
        members = project.get("members") or []
        v = str(who).strip().lower()
        for m in members:
            if v in (str(m.get("email") or "").lower(), str(m.get("username") or "").lower(),
                     str(m.get("name") or "").lower(), str(m.get("id") or "").lower()):
                return m
        raise GaiaError(f"'{who}' is not a member of {project.get('name')}.")

    def agents(self):
        """The agents visible to the caller, each as id, name, email, purpose and account status (an agent's name,
        email and status come from its user record when the agent row doesn't carry them)."""
        rows = []
        for a in self.find("agent", rels="user", limit=-1):
            user = a.get("user") or {}
            rows.append({"id": a.get("id"), "name": a.get("name") or user.get("name"),
                         "email": a.get("email") or user.get("email"), "purpose": a.get("purpose"),
                         "status": a.get("status") or user.get("status")})
        return rows

    def agent(self, name_or_id):
        """The one agent whose name, email or id is `name_or_id` (ignoring case)."""
        key = str(name_or_id or "").strip().lower()
        if not key:
            raise GaiaError("Give the agent's name, email or id.")
        matches = [a for a in self.agents()
                   if key in (str(a["name"] or "").lower(), str(a["email"] or "").lower(), str(a["id"] or "").lower())]
        if not matches:
            raise GaiaError(f"No agent named, e-mailed or with the id '{name_or_id}' is visible to {self.email}.")
        if len(matches) > 1:
            names = ", ".join(f"{a['name']} <{a['email']}> ({a['id']})" for a in matches)
            raise GaiaError(f"'{name_or_id}' matches more than one agent: {names}. Use the email or id.")
        return matches[0]

    def agent_spec(self, name_or_id):
        """The agentspec document (role prompt, model config, limits, permission mode, tool grants, skills) of the
        agent with that name, email or id, as Gaia serves it."""
        return self.request("GET", f"agentspec/{self.agent(name_or_id)['id']}")

    def issue_by_number(self, number, rels="issuestatus,issuetype,assignedTo,issuemilestone,project"):
        found = self.find("issue", f"(Issue.issueNumber : {int(number)})", rels=rels, limit=1)
        if not found:
            raise GaiaError(f"Issue #{number} was not found or is not visible to {self.email}.")
        return found[0]

    def issue_by_id(self, issue_id, rels="issuestatus,issuetype,assignedTo,issuemilestone,project"):
        found = self.find("issue", f"(Issue.id : {issue_id})", rels=rels, limit=1)
        if not found:
            raise GaiaError(f"Issue {issue_id} was not found or is not visible to {self.email}.")
        return found[0]

    # -- Issue links (agaia-4836): blocks | relates | splits between issues; parent/child stays on Issue.parentId --

    LINK_TYPES = ("blocks", "relates", "splits")

    @staticmethod
    def link_end(issue, link_id=None):
        """An issue as a link lists it: number, project shortcode, subject, status and (for a link) the link's id."""
        out = {"issueNumber": issue.get("issueNumber"), "projectShortcode": issue.get("projectShortcode"),
               "subject": issue.get("subject"),
               "status": (issue.get("issuestatus") or {}).get("name") or issue.get("status")}
        if link_id is not None:
            out["linkId"] = link_id
        return out

    def links_of(self, number):
        """{blocks, blockedBy, relates, splitInto, splitFrom, parent, children} of an issue, from one issuelink read
        and one children read."""
        issue = self.issue_by_number(number, rels="")
        me = issue["id"]
        links = self.find("issuelink", f"((Issuelink.sourceIssueId : {me}) OR (Issuelink.targetIssueId : {me}))",
                          rels="sourceIssue,targetIssue", limit=-1)
        out = {k: [] for k in ("blocks", "blockedBy", "relates", "splitInto", "splitFrom")}
        for link in links:
            if self.is_deleted(link):
                continue
            outgoing = (link.get("sourceIssue") or {}).get("id") == me or link.get("sourceIssueId") == me
            other = link.get("targetIssue" if outgoing else "sourceIssue") or {}
            group = {"blocks": ("blocks", "blockedBy"), "splits": ("splitInto", "splitFrom"),
                     "relates": ("relates", "relates")}.get(link.get("type"))
            if group:
                out[group[0] if outgoing else group[1]].append(self.link_end(other, link["id"]))
        out["parent"] = None
        if issue.get("parentId"):
            out["parent"] = self.link_end(self.issue_by_id(issue["parentId"], rels=""))
        children = self.find("issue", f"(Issue.parentId : {me})", sort="Issue.issueNumber", order="ASC", limit=-1)
        out["children"] = [self.link_end(c) for c in children if not self.is_deleted(c)]
        return out

    def blockers_in_project(self, project_id):
        """{target issue number: [source issue numbers]} for every blocks link into the project, in one query."""
        links = self.find("issuelink", f"((Issuelink.type : blocks) AND (Issuelink.targetProjectId : {project_id}))",
                          rels="sourceIssue,targetIssue", limit=-1)
        out = {}
        for link in links:
            if self.is_deleted(link):
                continue
            target = (link.get("targetIssue") or {}).get("issueNumber")
            source = (link.get("sourceIssue") or {}).get("issueNumber")
            if target is not None and source is not None:
                out.setdefault(int(target), []).append(int(source))
        return out

    def link_issues(self, source_number, target_number, link_type):
        """Create a link; Gaia's refusal (cycle, duplicate, different workspace) is a GaiaValidationError."""
        if link_type not in self.LINK_TYPES:
            raise GaiaError(f"Link type must be one of {', '.join(self.LINK_TYPES)}, not '{link_type}'.")
        source = self.issue_by_number(source_number, rels="")
        target = self.issue_by_number(target_number, rels="")
        payload = self.request("POST", "issuelink", body={"data": {"type": "issuelink", "attributes": {
            "sourceIssueId": source["id"], "targetIssueId": target["id"], "type": link_type}}})
        created = self.flatten(payload)
        return {"linkId": created[0]["id"] if created else None, "source": source_number, "target": target_number,
                "type": link_type}

    def unlink(self, link_id):
        self.request("DELETE", f"issuelink/{link_id}")

    # -- Docs (Gaia Docs D-017, D-018): reads and links here; content is written through the collab server ----------

    DOC_LINK_TYPES = ("references", "relates")

    def doc(self, doc_id):
        doc_id = doc_ref(doc_id)
        found = self.find("doc", f"(Doc.id : {doc_id})", rels="owner", limit=1)
        if not found or self.is_deleted(found[0]):
            raise GaiaError(f"Doc {doc_id} was not found or is not visible to {self.email}.")
        return found[0]

    def doc_content(self, doc_id):
        """The doc's saved Doccontent row (html, plainText), or None before its first save."""
        doc_id = doc_ref(doc_id)
        rows = [r for r in self.find("doccontent", f"(Doccontent.docId : {doc_id})", limit=1)
                if not self.is_deleted(r)]
        return rows[0] if rows else None

    def doc_links_of(self, doc_id):
        """{links, backlinks} of a doc from one doclink read: each the link's id, type and the doc at its other end."""
        doc_id = doc_ref(doc_id)
        rows = self.find("doclink", f"((Doclink.sourceDocId : {doc_id}) OR (Doclink.targetDocId : {doc_id}))",
                         rels="sourceDoc,targetDoc", limit=-1)
        out = {"links": [], "backlinks": []}
        for link in rows:
            if self.is_deleted(link):
                continue
            outgoing = link.get("sourceDocId") == doc_id or (link.get("sourceDoc") or {}).get("id") == doc_id
            other = link.get("targetDoc" if outgoing else "sourceDoc") or {}
            other_id = other.get("id") or link.get("targetDocId" if outgoing else "sourceDocId")
            project_id = other.get("projectId") or link.get("targetProjectId" if outgoing else "projectId")
            out["links" if outgoing else "backlinks"].append({
                "linkId": link.get("id"), "type": link.get("type"),
                "doc": {"id": other_id, "title": other.get("title"), "project": self.project_code(project_id)}})
        return out

    def project_code(self, project_id):
        """A project's short code by id (the visible projects, read once), else the id itself."""
        return next((p.get("shortCode") for p in self.projects() if p.get("id") == project_id), project_id)

    def create_doc(self, project_id, title):
        payload = self.request("POST", "doc", body={"data": {"type": "doc", "attributes": {
            "projectId": project_id, "ownerId": self.me()["id"], "title": title}}})
        created = self.flatten(payload)
        if not created or not created[0].get("id"):
            raise GaiaError(f"Gaia did not confirm the new doc: {json.dumps(payload)[:1000]}")
        return created[0]

    def link_docs(self, source_id, target_id, link_type):
        """`source` references / relates to `target`, possibly in another project; Gaia's refusal (self link,
        duplicate, missing doc) is a GaiaValidationError."""
        if link_type not in self.DOC_LINK_TYPES:
            raise GaiaError(f"Doc link type must be one of {', '.join(self.DOC_LINK_TYPES)}, not '{link_type}'.")
        source_id, target_id = doc_ref(source_id), doc_ref(target_id)
        payload = self.request("POST", "doclink", body={"data": {"type": "doclink", "attributes": {
            "sourceDocId": source_id, "targetDocId": target_id, "type": link_type}}})
        created = self.flatten(payload)
        if not created or not created[0].get("id"):
            raise GaiaError(f"Gaia did not confirm the new doc link: {json.dumps(payload)[:1000]}")
        return {"linkId": created[0]["id"], "source": source_id, "target": target_id, "type": link_type}

    def unlink_docs(self, link_id):
        self.request("DELETE", f"doclink/{doc_ref(link_id)}")

    # -- Workflow 'Run agent' steps (the agent's runtime claims them and reports their outcome) ----

    def actor_step(self, step_id):
        found = self.flatten(self.request("GET", f"workflowactorstep/{step_id}"))
        if not found:
            raise GaiaError(f"Workflow step {step_id} was not found or is not visible to {self.email}.")
        return found[0]

    def milestone_by_id(self, milestone_id):
        found = self.flatten(self.request("GET", f"milestone/{milestone_id}"))
        if not found:
            raise GaiaError(f"Milestone {milestone_id} was not found or is not visible to {self.email}.")
        return found[0]

    def actor_steps(self, user_id, status):
        return self.find("workflowactorstep", f"((Workflowactorstep.actorUserId : {user_id}) AND "
                                              f"(Workflowactorstep.status : {status}))", limit=-1)

    def update_actor_step(self, step_id, attrs):
        """Claim the step (status claimed) or report it (outcome, comment); Gaia checks the state change."""
        return self.request("PATCH", f"workflowactorstep/{step_id}",
                            body={"data": {"type": "workflowactorstep", "id": step_id, "attributes": attrs}})

    def agent_spec_by_id(self, agent_id):
        """The spec of the agent with that id (a workflow step names it; no lookup by name), unwrapped from JSON:API
        if wrapped and checked to be specVersion 1 (Gaia docs/schemas/agent-spec.schema.json)."""
        payload = self.request("GET", f"agentspec/{agent_id}")
        data = payload.get("data") if isinstance(payload, dict) else None
        if isinstance(data, dict) and "specVersion" not in payload:
            payload = data.get("attributes") or data
        if not isinstance(payload, dict) or payload.get("specVersion") != 1:
            raise GaiaError(f"Agent spec {agent_id}: expected specVersion 1, got {json.dumps(payload)[:300]}")
        return payload

    # -- Agent memory (working state and lessons; contract docs/architecture/agent-memory/contract.md) ------------

    def agent_state(self, agent_id, subject_type, subject_id):
        """The live working state of the agent for one subject, or None."""
        found = self.find("agentstate", f"((Agentstate.agentId : {agent_id}) AND (Agentstate.subjectType : "
                                        f"{subject_type}) AND (Agentstate.subjectId : {subject_id}))", limit=1)
        return found[0] if found else None

    def agent_lessons(self, agent_id, status=None):
        """The agent's lessons, highest weight first; `status` narrows them (candidate, active, retired)."""
        query = f"(Agentlesson.agentId : {agent_id})"
        if status:
            query = f"({query} AND (Agentlesson.status : {status}))"
        return sorted(self.find("agentlesson", query, limit=-1), key=lambda r: -(int(r.get("weight") or 0)))


class Collab:
    """Doc content writes through the docs collab server (Hermes ADR D-041, Gaia Docs D-017): PUT
    /api/docs/<docId>/content with the caller's own Gaia token, so the write is the agent's own edit, merged into
    open editors and saved by the one process that holds the live doc. Never written to Doccontent directly."""

    WRITE_MODES = ("replace", "append")
    # The collab server's refusals, said for an agent (README "Content writes from API clients").
    REFUSALS = {
        "invalid": "the collab server refused the request",
        "unauthorized": "Gaia refused this server's token",
        "forbidden": "not allowed (doc.get / doccontent.update, or a locked doc)",
        "not_found": "the doc was not found or is not visible",
        "schema_version": "the doc was written by a newer editor than the collab server's",
        "conflict": "the doc kept changing while its checkpoint was taken; nothing was written, send it again",
        "suggestion_refused": "it would remove someone else's owner-only suggestion; nothing was written",
        "too_large": "the content is too large",
        "invalid_content": "the content does not fit the doc schema",
        "doc_locked": "the doc is locked",
        "gaia_unavailable": "Gaia was unreachable; nothing was written",
        "checkpoint_failed": "Gaia did not take the checkpoint version; nothing was written",
        "not_saved": "Gaia did not save the content; nothing was written",
    }

    def __init__(self, gaia, base=None):
        self.g = gaia
        self.base = (base or os.environ.get("COLLAB_URL") or "https://collab.local-projects4.me").rstrip("/")

    def _http(self, method, path, body):
        req = urllib.request.Request(f"{self.base}/{path.lstrip('/')}", data=json.dumps(body).encode(), method=method,
                                     headers={"Accept": "application/json", "Content-Type": "application/json",
                                              "Authorization": f"Bearer {self.g.token()}"})
        try:
            with urllib.request.urlopen(req, timeout=self.g.timeout, context=self.g.ssl) as resp:
                raw, status = resp.read().decode("utf-8", "replace"), resp.status
        except urllib.error.HTTPError as e:
            raw, status = e.read().decode("utf-8", "replace"), e.code
        except urllib.error.URLError as e:
            raise GaiaError(f"Cannot reach the collab server at {self.base} (COLLAB_URL): {e.reason}")
        except (OSError, http.client.HTTPException) as e:
            # a timeout or a dropped connection after the request went out: the write may have landed
            raise UnconfirmedWrite(f"The collab server at {self.base} did not answer ({e or type(e).__name__}); the "
                                   "write may have landed, so read the doc (gaia_get_doc) before sending it again.")
        try:
            payload = json.loads(raw) if raw.strip() else {}
        except ValueError:
            payload = {NOT_JSON: raw[:2000]}
        return status, payload if isinstance(payload, dict) else {NOT_JSON: raw[:2000]}

    def write(self, doc_id, markdown, mode):
        """Write Markdown into the doc (replace or append); ```mermaid fences become diagram blocks. Returns
        {saved, checkpointVersionId}. Any refusal left the doc as it was."""
        if mode not in self.WRITE_MODES:
            raise GaiaError(f"Mode must be one of {', '.join(self.WRITE_MODES)}, not '{mode}'.")
        path = f"api/docs/{urllib.parse.quote(doc_ref(doc_id), safe='')}/content"
        body = {"format": "markdown", "content": markdown, "mode": mode}
        status, payload = self._http("PUT", path, body)
        if status == 401:
            # Our token expired or was revoked: sign in again once. A 401 leaves the doc as it was, so it is safe.
            self.g.forget_token()
            status, payload = self._http("PUT", path, body)
        if status == 200 and payload.get("saved") is True:
            return {"saved": True, "checkpointVersionId": payload.get("checkpointVersionId"), "mode": mode}
        if status == 200 and not not_json(payload):
            raise GaiaError(f"The collab server at {self.base} answered without saving the write "
                            f"({page_text(json.dumps(payload))}); nothing was written.", status)
        if not_json(payload) or (status >= 500 and not payload.get("error")):
            # an unparseable answer (an older server, a proxy) or a server error: the write may or may not have landed
            raise UnconfirmedWrite(f"The collab server at {self.base} did not confirm the write ({status}: "
                                   f"{page_text(payload.get(NOT_JSON) or json.dumps(payload))}); is COLLAB_URL right "
                                   "and the server new enough to take content writes?", status)
        error = payload.get("error")
        said = self.REFUSALS.get(error, "refused")
        reason = f": {payload['reason']}" if payload.get("reason") else ""
        raise GaiaError(f"Writing doc {doc_id} failed ({status} {error or ''}): {said}{reason}.", status)


# ---------------------------------------------------------------------------------------------
# Tool implementations
# ---------------------------------------------------------------------------------------------

class Content(list):
    """A tool result that is already MCP content blocks (e.g. an image), passed through instead of as JSON text."""


def type_label(issuetype, labels):
    """An issue type's en-us label, falling back to its value."""
    name = (issuetype or {}).get("name")
    return labels.get(name) or name


def not_json(payload):
    """True for _http's stand-in for a reply that wasn't JSON."""
    return isinstance(payload, dict) and set(payload) == {NOT_JSON}


def page_text(raw, limit=300):
    """The readable text of an error page (PHP's fatal errors come as HTML), shortened."""
    text = re.sub(r"<[^>]+>", "", re.sub(r"<br\s*/?>", " ", raw or "", flags=re.IGNORECASE))
    return re.sub(r"\s+", " ", text).strip()[:limit]


def project_rels_for(args, creating):
    """The project relations resolving these issue arguments needs: each one costs Gaia a request, so only those."""
    needs = []
    if creating or args.get("type") is not None:
        needs.append("issuetypes")
    if creating or args.get("status") is not None:
        needs.append("issuestatuses")
    if creating or args.get("milestone") is not None:
        needs.append("milestones")
    who = args.get("assignee")
    if who is not None and str(who).strip().lower() not in ("", "me", "self"):
        needs.append("members")     # "me" (the default) is the signed-in user, read without the member list
    return tuple(needs)


def summarize_issue(i, base_ui=None, type_labels=None):
    out = {
        "issueNumber": i.get("issueNumber"),
        "id": i.get("id"),
        "subject": i.get("subject"),
        "status": (i.get("issuestatus") or {}).get("name") or i.get("status"),
        "type": type_label(i.get("issuetype"), type_labels or {}),
        "priority": i.get("priority"),
        "project": (i.get("project") or {}).get("name"),
        "projectShortcode": i.get("projectShortcode"),
        "assignee": (i.get("assignedTo") or {}).get("name") or (i.get("assignedTo") or {}).get("email"),
        "milestone": (i.get("issuemilestone") or {}).get("name"),
        "startDate": i.get("startDate"),
        "endDate": i.get("endDate"),
        "dateCreated": i.get("dateCreated"),
    }
    if base_ui and i.get("projectShortcode") and i.get("issueNumber"):
        out["url"] = f"{base_ui}/app/project/{i['projectShortcode']}/issue/{i['issueNumber']}"
    return {k: v for k, v in out.items() if v not in (None, "")}


def log_minutes(log):
    """Prometheus counts a day as 8 hours."""
    return int(log.get("days") or 0) * 480 + int(log.get("hours") or 0) * 60 + int(log.get("minutes") or 0)


def format_minutes(total):
    d, rest = divmod(total, 480)
    h, m = divmod(rest, 60)
    return " ".join(f"{v}{u}" for v, u in ((d, "d"), (h, "h"), (m, "m")) if v) or "0m"


class Tools:
    def __init__(self, gaia, collab=None):
        self.g = gaia
        self.collab = collab or Collab(gaia)
        self.ui = os.environ.get("GAIA_UI_URL", "https://app.local-projects4.me").rstrip("/") or None

    def whoami(self, args):
        me = self.g.me()
        member_of = []
        try:
            rows = self.g.find("membership", f"(Membership.userId : {me['id']})", rels="project", limit=-1)
            member_of = sorted({(r.get("project") or {}).get("name") for r in rows} - {None})
        except GaiaError as e:
            member_of = [f"(could not read memberships: {e})"]
        return {"gaia": self.g.base, "email": me.get("email"), "id": me.get("id"),
                "name": me.get("name"), "memberOf": member_of}

    def list_agents(self, args):
        with self._needs("list agents", "agent.list"):
            rows = self.g.agents()
        return {"count": len(rows), "agents": rows}

    def get_agent_spec(self, args):
        with self._needs("read agent specs", "agentspec.get"):
            return self.g.agent_spec(args.get("agent"))

    @contextlib.contextmanager
    def _needs(self, action, permission):
        """Turn a Gaia 403 into an error naming the permission the agent account lacks."""
        try:
            yield
        except GaiaError as e:
            if e.status == 403:
                raise GaiaError(f"{self.g.email} may not {action}: it lacks the {permission} permission.")
            raise

    def list_projects(self, args):
        search = (args.get("search") or "").lower()
        rows = [{"name": p.get("name"), "shortCode": p.get("shortCode"), "id": p.get("id")}
                for p in self.g.projects()
                if not search or search in (p.get("name") or "").lower()
                or search in (p.get("shortCode") or "").lower()]
        return {"count": len(rows), "projects": rows[:200]}

    def project_options(self, args):
        p, statuses = self.g.project_options(args["project"])
        return {
            "project": {"name": p.get("name"), "shortCode": p.get("shortCode"), "id": p.get("id")},
            "types": sorted(type_label(t, self.g.type_labels()) for t in p.get("issuetypes") or []),
            "statuses": sorted(s.get("name") for s in statuses),
            "priorities": list(PRIORITIES),
            "milestones": [{"name": m.get("name"), "id": m.get("id"), "endDate": m.get("endDate")}
                           for m in p.get("milestones") or []],
            "members": [{"name": m.get("name"), "email": m.get("email"), "id": m.get("id")}
                        for m in p.get("members") or []],
        }

    @staticmethod
    def summarize_milestone(m):
        out = {k: m.get(k) for k in ("name", "id", "status", "milestoneType", "startDate", "endDate")}
        return {k: v for k, v in out.items() if v not in (None, "")}

    def _milestone(self, p, value):
        """The project's milestone named `value` or with that id (project read with its milestones)."""
        return self.g.pick(p.get("milestones") or [], value, "milestone")

    def list_milestones(self, args):
        p = self.g.project(args["project"], rels="milestones")
        want = str(args.get("status") or "").strip().lower().replace(" ", "_")
        rows = [m for m in p.get("milestones") or []
                if not want or str(m.get("status") or "").strip().lower().replace(" ", "_") == want]
        rows.sort(key=lambda m: str(m.get("endDate") or ""), reverse=True)
        return {"project": p.get("name"), "count": len(rows), "milestones": [self.summarize_milestone(m) for m in rows]}

    def get_milestone(self, args):
        value = args.get("id") or args.get("name")
        if not value:
            raise GaiaError("Give the milestone's name or id.")
        p = self.g.project(args["project"], rels="milestones")
        m = self._milestone(p, value)
        issues = self.g.find("issue", f"((Issue.projectId : {p['id']}) AND (Issue.milestoneId : {m['id']}))",
                             rels="issuestatus", limit=-1)
        counts = {}
        for i in issues:
            status = (i.get("issuestatus") or {}).get("name") or i.get("status") or "unknown"
            counts[status] = counts.get(status, 0) + 1
        out = self.summarize_milestone(m)
        out["description"] = m.get("description")
        out["project"] = p.get("name")
        out["issueCount"] = len(issues)
        out["issuesByStatus"] = counts
        return out

    def list_issues(self, args):
        needs = (("issuestatuses",) if args.get("status") else ()) + (("milestones",) if args.get("milestone") else ())
        p, statuses = self.g.project_options(args["project"], needs)
        clauses = [f"(Issue.projectId : {p['id']})"]
        if args.get("milestone"):
            clauses.append(f"(Issue.milestoneId : {self._milestone(p, args['milestone'])['id']})")
        if args.get("status"):
            s = self.g.pick(statuses, args["status"], "status")
            clauses.append(f"(Issue.statusId : {s['id']})")
        if args.get("assigned_to_me"):
            clauses.append(f"(Issue.assignee : {self.g.me()['id']})")
        if args.get("search"):
            # Gaia's Clause parser pastes values into quoted PHQL, so only let plain text through.
            term = re.sub(r"[^\w\s.,:#/-]", " ", str(args["search"])).strip()
            if term:
                clauses.append(f"(Issue.subject CONTAINS {term})")
        query = "(" + " AND ".join(clauses) + ")"
        limit = max(1, min(int(args.get("limit") or 25), 100))
        page = max(1, int(args.get("page") or 1))
        rows = self.g.find("issue", query, rels="issuestatus,issuetype,assignedTo,issuemilestone",
                           sort="Issue.issueNumber", order="DESC", limit=limit, page=page if page > 1 else None)
        return {"project": p.get("name"), "page": page, "count": len(rows),
                "hasMore": len(rows) == limit,
                "issues": [summarize_issue(r, self.ui, self.g.type_labels()) for r in rows]}

    COMMENTS_DEFAULT, COMMENTS_MAX = 10, 100
    TIMELOG_LIMIT = 1000

    def get_issue(self, args):
        # Gaia's limit counts joined rows, so hasMany rels on this limit=1 read would cut the comments and time
        # logs short. Load the issue alone, then each child list in its own query with its own limit.
        i = self.g.issue_by_number(args["issue_number"])
        out = summarize_issue(i, self.ui, self.g.type_labels())
        out["complexity"] = read_complexity(i.get("description"))
        out["description"] = i.get("description")
        out["parentId"] = i.get("parentId")
        want = max(1, min(int(args.get("comments") or self.COMMENTS_DEFAULT), self.COMMENTS_MAX))
        comments = []
        if i.get("conversationRoomId"):
            comments = self.g.find("comment", f"((Comment.relatedId : {i['conversationRoomId']}) AND "
                                              "(Comment.relatedTo : conversationrooms))",
                                   sort="Comment.dateCreated", order="DESC", limit=want + 1)
        out["olderComments"] = len(comments) > want
        out["comments"] = [{"date": c.get("dateCreated"), "by": c.get("createdUserName"), "comment": c.get("comment")}
                           for c in reversed(comments[:want])]
        timelogs = self.g.find("timelog", f"((Timelog.issueId : {i['id']}) AND (Timelog.deleted : 0))",
                               sort="Timelog.dateCreated", order="ASC", limit=self.TIMELOG_LIMIT)
        for rel, context in (("spent", "spent"), ("estimated", "est")):
            logs = [l for l in timelogs if l.get("context") == context]
            out[rel] = {"total": format_minutes(sum(log_minutes(l) for l in logs)),
                        "entries": [{"on": (l.get("spentOn") or l.get("dateCreated") or "")[:10],
                                     "by": l.get("createdUserName"), "time": format_minutes(log_minutes(l)),
                                     "description": l.get("description")} for l in logs]}
        out["files"] = [{k: f.get(k) for k in ("id", "name", "fileType", "fileSize", "dateCreated")}
                        for f in self._files(i["id"])]
        out["links"] = self.g.links_of(i["issueNumber"])
        return out

    def link_issues(self, args):
        return self.g.link_issues(args["source"], args["target"], args["type"])

    def unlink_issues(self, args):
        self.g.unlink(args["link_id"])
        return {"unlinked": args["link_id"]}

    # -- Docs -------------------------------------------------------------------------------------

    def summarize_doc(self, d):
        code = self.g.project_code(d.get("projectId"))
        out = {"id": d.get("id"), "title": d.get("title"), "project": code, "locked": d.get("locked"),
               "owner": (d.get("owner") or {}).get("name"), "modified": d.get("dateModified")}
        if self.ui:
            out["url"] = f"{self.ui}/app/project/{code}/docs/{d.get('id')}"
        return {k: v for k, v in out.items() if v is not None}

    def list_docs(self, args):
        p = self.g.project(args["project"])
        clauses = [f"(Doc.projectId : {p['id']})"]
        # Gaia's Clause parser pastes values into quoted PHQL, so only let plain text through (as list_issues).
        term = re.sub(r"[^\w\s.,:#/-]", " ", str(args.get("title") or "")).strip()
        if term:
            clauses.append(f"(Doc.title CONTAINS {term})")
        limit = max(1, min(int(args.get("limit") or 50), 100))
        page = max(1, int(args.get("page") or 1))
        rows = self.g.find("doc", "(" + " AND ".join(clauses) + ")", rels="owner", sort="Doc.title", order="ASC",
                           limit=limit, page=page if page > 1 else None)
        docs = [self.summarize_doc(d) for d in rows if not self.g.is_deleted(d)]
        return {"project": p.get("name"), "page": page, "count": len(docs), "hasMore": len(rows) == limit,
                "docs": docs}

    def get_doc(self, args):
        d = self.g.doc(args["doc"])
        out = self.summarize_doc(d)
        content = self.g.doc_content(d["id"]) or {}
        if args.get("format") == "html":
            out["html"] = content.get("html") or ""
        else:
            out["text"] = content.get("plainText") or ""
        out.update(self.g.doc_links_of(d["id"]))
        return out

    def create_doc(self, args):
        title = str(args.get("title") or "").strip()
        if not title:
            raise GaiaError("title is required.")
        content = args.get("content")
        if content is not None and (not isinstance(content, str) or not content.strip()):
            raise GaiaError("content must be Markdown text when given.")
        p = self.g.project(args["project"])
        out = self.summarize_doc(dict(self.g.create_doc(p["id"], title), projectId=p["id"]))
        if content is not None:
            try:
                # append: a new doc holds nothing yet, so a replace's checkpoint version would only save emptiness
                self.collab.write(out["id"], content, "append")
            except UnconfirmedWrite as e:
                raise UnconfirmedWrite(f"Created doc {out['id']} ({title}), but its content may not have been "
                                       f"written: {e} Check it with gaia_get_doc before gaia_update_doc_content.")
            except GaiaError as e:
                raise GaiaError(f"Created doc {out['id']} ({title}), but its content was not written: {e} "
                                "Write it with gaia_update_doc_content.")
            out["contentWritten"] = True
        return out

    def update_doc_content(self, args):
        content = args.get("content")
        if not isinstance(content, str) or not content.strip():
            raise GaiaError("content is required (Markdown).")
        return dict(self.collab.write(args["doc"], content, args.get("mode")), doc=args["doc"])

    def link_docs(self, args):
        return self.g.link_docs(args["source"], args["target"], args["type"])

    def unlink_docs(self, args):
        self.g.unlink_docs(args["link_id"])
        return {"unlinked": args["link_id"]}

    def _files(self, issue_id):
        """The issue's attachments, oldest first. GET /upload has no list action, so they come through the issue's
        files relation, in a read of their own without a limit (Gaia's limit counts the joined rows)."""
        found = self.g.find("issue", f"(Issue.id : {issue_id})", rels="files", limit=-1)
        files = [f for f in ((found[0].get("files") if found else None) or []) if str(f.get("deleted") or 0) != "1"]
        return sorted(files, key=lambda f: f.get("dateCreated") or "")

    def add_comment(self, args):
        issue = self.g.issue_by_number(args["issue_number"])
        comment = (args.get("comment") or "").strip()
        if not comment:
            raise GaiaError("comment is empty.")
        room_id = issue.get("conversationRoomId")
        if not room_id:
            # Same as Prometheus: an issue gets its conversation room on its first comment.
            # Gaia's Conversationroom model links the room back to the issue via issueId.
            self.g.request("POST", "conversationroom", body={"data": {"type": "conversationroom", "attributes": {
                "subject": f"Issue #{issue['issueNumber']}", "description": issue.get("subject"),
                "roomType": "discussion", "projectId": issue.get("projectId"),
                "projectName": (issue.get("project") or {}).get("name"), "issueId": issue["id"],
                "projectShortcode": issue.get("projectShortcode"), "issueNumber": issue["issueNumber"]}}})
            room_id = self.g.issue_by_number(args["issue_number"]).get("conversationRoomId")
            if not room_id:
                raise GaiaError("Created a conversation room, but the issue is still not linked to it.")
        self.g.request("POST", "comment", body={"data": {"type": "comment", "attributes": {
            "relatedId": room_id, "relatedTo": "conversationrooms", "comment": comment}}})
        return {"commented": True, "issueNumber": issue["issueNumber"],
                "url": summarize_issue(issue, self.ui).get("url")}

    ATTACHABLE = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".pdf", ".txt", ".md", ".log", ".csv", ".json", ".html")

    def attach_file(self, args):
        issue = self.g.issue_by_number(args["issue_number"])
        path = os.path.abspath(os.path.expanduser(args["file_path"]))
        if not os.path.isfile(path):
            raise GaiaError(f"File not found: {path}")
        if not path.lower().endswith(self.ATTACHABLE):
            raise GaiaError(f"Only these file types can be attached: {', '.join(self.ATTACHABLE)}")
        if os.path.getsize(path) > 10 * 1024 * 1024:
            raise GaiaError("File is larger than 10 MB.")
        with open(path, "rb") as f:
            self.g.upload(os.path.basename(path), f.read(), {"relatedId": issue["id"], "relatedTo": "issue"})
        return {"attached": os.path.basename(path), "issueNumber": issue["issueNumber"]}

    VIEWABLE = ("image/png", "image/jpeg", "image/gif", "image/webp")
    FILE_MAX = 10 * 1024 * 1024

    def get_file(self, args):
        issue = self.g.issue_by_number(args["issue_number"], rels=None)
        want_id, want_name = args.get("upload_id"), (args.get("name") or "").strip().lower()
        if not want_id and not want_name:
            raise GaiaError("Pass the file's name or upload_id (gaia_get_issue lists them under files).")
        files = self._files(issue["id"])
        # a name attached twice means the latest one
        match = [f for f in files if f.get("id") == want_id] if want_id else \
            [f for f in files if (f.get("name") or "").lower() == want_name]
        if not match:
            names = ", ".join(f.get("name") or f.get("id") for f in files) or "none"
            raise GaiaError(f"Issue #{issue['issueNumber']} has no attachment "
                            f"'{want_id or args.get('name')}'. Its files: {names}.")
        f = match[-1]
        if int(f.get("fileSize") or 0) > self.FILE_MAX:
            raise GaiaError(f"{f.get('name')} is larger than 10 MB.")
        content = self.g.download(f["id"])
        if len(content) > self.FILE_MAX:
            raise GaiaError(f"{f.get('name')} is larger than 10 MB.")
        about = {"issueNumber": issue["issueNumber"], "name": f.get("name"), "id": f["id"],
                 "fileType": f.get("fileType"), "fileSize": len(content)}
        if f.get("fileType") in self.VIEWABLE:
            return Content([{"type": "text", "text": json.dumps(about, ensure_ascii=False)},
                            {"type": "image", "data": base64.b64encode(content).decode(),
                             "mimeType": f["fileType"]}])
        folder = os.path.join(tempfile.gettempdir(), "gaia-mcp", str(issue["issueNumber"]))
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, re.sub(r"[^\w.-]", "_", f.get("name") or f["id"]))
        with open(path, "wb") as out:
            out.write(content)
        return dict(about, path=path)

    def log_time(self, args):
        issue = self.g.issue_by_number(args["issue_number"])
        days, hours, minutes = (int(args.get(k) or 0) for k in ("days", "hours", "minutes"))
        if min(days, hours, minutes) < 0 or days * 480 + hours * 60 + minutes == 0:
            raise GaiaError("Log a positive amount of time (days, hours and/or minutes).")
        kind = args.get("kind") or "spent"
        if kind not in ("spent", "estimate"):
            raise GaiaError("kind must be 'spent' or 'estimate'.")
        description = (args.get("description") or "").strip()
        if not description:
            raise GaiaError("description is required: say what the time was spent on.")
        attrs = {"issueId": issue["id"], "projectId": issue.get("projectId"),
                 "projectShortcode": issue.get("projectShortcode"), "days": days, "hours": hours,
                 "minutes": minutes, "description": description,
                 "context": "spent" if kind == "spent" else "est"}
        if kind == "spent":
            spent_on = args.get("spent_on") or date.today().isoformat()
            date.fromisoformat(spent_on)
            attrs["spentOn"] = spent_on
        self.g.request("POST", "timelog", body={"data": {"type": "timelog", "attributes": attrs}})
        return {"logged": format_minutes(days * 480 + hours * 60 + minutes), "kind": kind,
                "issueNumber": issue["issueNumber"], "on": attrs.get("spentOn")}

    def _resolve_fields(self, p, statuses, args, creating):
        """Map friendly tool arguments to Gaia issue attributes."""
        attrs = {}
        if args.get("subject") is not None:
            attrs["subject"] = args["subject"]
        if args.get("description") is not None:
            attrs["description"] = args["description"]
        if args.get("type") is not None or creating:
            labels = self.g.type_labels()
            attrs["typeId"] = self.g.pick(p.get("issuetypes") or [], args.get("type") or "Task", "type",
                                          alias=lambda t: labels.get(t.get("name")))["id"]
        if args.get("status") is not None or creating:
            status = self.g.pick(statuses, args.get("status") or "new", "status")
            # Send the name too, as the UI does: Gaia's status notification and activity entry look for a
            # change of `status` in the audit; a statusId-only change is copied by a DB trigger after the audit.
            attrs["statusId"], attrs["status"] = status["id"], status["name"]
        if args.get("priority") is not None or creating:
            prio = str(args.get("priority") or "medium").lower()
            if prio not in PRIORITIES:
                raise GaiaError(f"Unknown priority '{prio}'. Options: {', '.join(PRIORITIES)}.")
            attrs["priority"] = prio
        if args.get("milestone") is not None:
            attrs["milestoneId"] = ("" if args["milestone"] == "" else
                                    self.g.pick(p.get("milestones") or [], args["milestone"], "milestone")["id"])
        if args.get("assignee") is not None or creating:
            attrs["assignee"] = self.g.member(p, args.get("assignee") or "me")["id"]
        for src, dst in (("start_date", "startDate"), ("end_date", "endDate")):
            if args.get(src) is not None:
                date.fromisoformat(args[src])  # reject anything that isn't YYYY-MM-DD
                attrs[dst] = args[src]
        if args.get("parent_issue_number") is not None:
            attrs["parentId"] = self.g.issue_by_number(args["parent_issue_number"])["id"]
        return attrs

    def _ensure_milestone(self, p, name):
        """(the project's milestone `name` or with that id, whether it was just created). A missing one is created:
        in progress, from today for 30 days."""
        key = str(name).strip().lower()
        for m in p.get("milestones") or []:
            if key in ((m.get("name") or "").strip().lower(), str(m.get("id") or "").lower()):
                return m, False
        today = date.today()
        attrs = {"name": str(name).strip(), "description": f"Created by {self.g.me().get('name') or 'an agent'} "
                                                           f"for new issues.",
                 "startDate": today.isoformat(), "endDate": (today + timedelta(days=30)).isoformat(),
                 "status": "in_progress", "milestoneType": "milestone", "projectId": p["id"]}
        payload = self.g.request("POST", "milestone", body={"data": {"type": "milestone", "attributes": attrs}})
        created = self.g.flatten(payload)
        if not created or not created[0].get("id"):
            raise GaiaError(f"Gaia did not confirm the new milestone: {json.dumps(payload)[:1000]}")
        return created[0], True

    def create_milestone(self, args):
        p = self.g.project(args["project"], rels="milestones")
        name = str(args.get("name") or "").strip()
        if not name:
            raise GaiaError("A milestone needs a name.")
        milestone, created = self._ensure_milestone(p, name)
        if created and (args.get("start_date") or args.get("end_date") or args.get("description")):
            changes = {}
            for src, dst in (("start_date", "startDate"), ("end_date", "endDate")):
                if args.get(src):
                    date.fromisoformat(args[src])  # reject anything that isn't YYYY-MM-DD
                    changes[dst] = args[src]
            if args.get("description"):
                changes["description"] = args["description"]
            self.g.request("PATCH", f"milestone/{milestone['id']}",
                           body={"data": {"type": "milestone", "id": milestone["id"], "attributes": changes}})
            milestone.update(changes)
        return {"milestone": {"name": milestone.get("name"), "id": milestone.get("id"),
                              "startDate": milestone.get("startDate"), "endDate": milestone.get("endDate")},
                "created": created, "project": p.get("name")}

    def create_issue(self, args):
        p, statuses = self.g.project_options(args["project"], project_rels_for(args, creating=True))
        me = self.g.me()
        # House rule: Claude's issues go in the project's Claude milestone unless told otherwise. A milestone that
        # doesn't exist yet (the default or a named one) is created; "" means the backlog.
        wanted = args.get("milestone")
        if wanted is None:
            wanted = os.environ.get("GAIA_DEFAULT_MILESTONE", "Claude-v1")
        # Validate every field first: a call that fails must not leave a new milestone behind.
        attrs = self._resolve_fields(p, statuses, {k: v for k, v in args.items() if k != "milestone"}, creating=True)
        milestone, made = (None, False) if wanted == "" else self._ensure_milestone(p, wanted)
        attrs["milestoneId"] = milestone["id"] if milestone else ""
        attrs["description"] = with_complexity(attrs.get("description"), args.get("complexity"))
        attrs.setdefault("startDate", date.today().isoformat())
        # Prometheus requires an end date and shows "Invalid date" without one.
        attrs.setdefault("endDate", (date.fromisoformat(attrs["startDate"]) + timedelta(days=7)).isoformat())
        attrs.update({"projectId": p["id"], "projectShortcode": p.get("shortCode"),
                      "owner": me["id"], "reportedUser": me["id"]})
        try:
            payload = self.g.request("POST", "issue", body={"data": {"type": "issue", "attributes": attrs}})
            created = self.g.flatten(payload)
            if not created or not created[0].get("issueNumber"):
                raise GaiaError(f"Gaia did not confirm the new issue: {json.dumps(payload)[:1500]}")
        except GaiaError as e:
            if made:
                raise GaiaError(f"{e} (The milestone '{milestone.get('name')}' (id {milestone.get('id')}) was created "
                                f"for this issue and is left in place.)") from e
            raise
        issue = self.g.issue_by_number(created[0]["issueNumber"])
        out = {"created": summarize_issue(issue, self.ui, self.g.type_labels())}
        if made:
            out["milestoneCreated"] = milestone.get("name")
        return out

    def update_issue(self, args):
        issue = self.g.issue_by_number(args["issue_number"])
        p, statuses = self.g.project_options((issue.get("project") or {}).get("shortCode")
                                             or issue.get("projectShortcode"), project_rels_for(args, creating=False))
        attrs = self._resolve_fields(p, statuses, args, creating=False)
        if args.get("complexity") is not None:
            attrs["description"] = with_complexity(attrs.get("description", issue.get("description")),
                                                   args["complexity"])
        elif "description" in attrs and not read_complexity(attrs["description"]):
            # A new description keeps the issue's complexity unless it states one itself.
            kept = read_complexity(issue.get("description"))
            if kept:
                attrs["description"] = with_complexity(attrs["description"], kept)
        if not attrs:
            raise GaiaError("Nothing to update: pass at least one field to change.")
        self.g.request("PATCH", f"issue/{issue['id']}",
                       body={"data": {"type": "issue", "id": issue["id"], "attributes": attrs}})
        updated = self.g.issue_by_number(args["issue_number"])
        return {"updated": summarize_issue(updated, self.ui, self.g.type_labels()), "changedFields": sorted(attrs)}

    # -- Ideas ---------------------------------------------------------------------------------

    @staticmethod
    def _json_text(value, label):
        """A JSON column's text: strings pass through, lists and dicts are encoded."""
        if value is None or isinstance(value, str):
            return value
        try:
            return json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError):
            raise GaiaError(f"{label} must be JSON.")

    def _created(self, payload, what):
        created = self.g.flatten(payload)
        if not created or not created[0].get("id"):
            raise GaiaError(f"Gaia did not confirm the new {what}: {json.dumps(payload)[:1000]}")
        return created[0]

    def _idea(self, idea_id, rels=None):
        found = self.g.find("idea", f"(Idea.id : {idea_id})", rels=rels, limit=1)
        if not found:
            raise GaiaError(f"Idea '{idea_id}' was not found or is not visible to {self.g.email}.")
        return found[0]

    def get_idea(self, args):
        # messages and plans have their own unlimited queries: through `rels` on this limit=1 read, Gaia caps the
        # related records too, and a thread would be cut short
        idea = self._idea(args["idea"], rels="project")
        messages = self.g.find("ideamessage", f"(Ideamessage.ideaId : {idea['id']})", limit=-1)
        plans = self.g.find("ideaplan", f"(Ideaplan.ideaId : {idea['id']})", limit=-1)
        plan_issues = self.g.find("ideaplanissue", f"(Ideaplanissue.ideaId : {idea['id']})", rels="issue", limit=-1)
        return {
            "id": idea["id"], "title": idea.get("title"), "description": idea.get("description"),
            "status": idea.get("status"), "projectId": idea.get("projectId"), "createdUser": idea.get("createdUser"),
            "projectShortCode": (idea.get("project") or {}).get("shortCode"),
            "messages": sorted(messages, key=lambda r: r.get("dateCreated") or ""),
            "plans": sorted(plans, key=lambda r: int(r.get("version") or 0)),
            "planIssues": [{"id": r.get("id"), "ideaplanId": r.get("ideaplanId"), "key": r.get("key"),
                            "issueId": r.get("issueId"),
                            "issueNumber": (r.get("issue") or {}).get("issueNumber"),
                            "projectShortcode": (r.get("issue") or {}).get("projectShortcode")} for r in plan_issues],
        }

    def list_ideas(self, args):
        p = self.g.project(args["project"])
        clauses = [f"(Idea.projectId : {p['id']})"]
        if args.get("status"):
            # Gaia's Clause parser pastes values into quoted PHQL, so only let plain text through.
            status = re.sub(r"[^\w.-]", "", str(args["status"]))
            clauses.append(f"(Idea.status : {status})")
        rows = self.g.find("idea", "(" + " AND ".join(clauses) + ")", sort="Idea.dateCreated", order="DESC", limit=-1)
        return {"project": p.get("name"), "count": len(rows),
                "ideas": [{"id": r.get("id"), "title": r.get("title"), "status": r.get("status"),
                           "dateCreated": r.get("dateCreated")} for r in rows]}

    def add_idea_message(self, args):
        body = (args.get("body") or "").strip()
        if not body:
            raise GaiaError("body is empty.")
        attrs = {"ideaId": args["idea"], "body": body, "kind": args.get("kind") or "message"}
        for key in ("steps", "screens"):
            if args.get(key) is not None:
                attrs[key] = self._json_text(args[key], key)
        if args.get("ideaplanId"):
            attrs["ideaplanId"] = args["ideaplanId"]
        if args.get("costUsd") is not None:
            attrs["costUsd"] = float(args["costUsd"])
        payload = self.g.request("POST", "ideamessage", body={"data": {"type": "ideamessage", "attributes": attrs}})
        return {"id": self._created(payload, "idea message")["id"], "ideaId": args["idea"]}

    def add_idea_plan(self, args):
        body = self._json_text(args.get("body"), "body")
        if not body:
            raise GaiaError("body is empty.")
        payload = self.g.request("POST", "ideaplan", body={"data": {"type": "ideaplan", "attributes": {
            "ideaId": args["idea"], "body": body}}})
        plan = self._created(payload, "idea plan")
        if plan.get("version") is None:  # Gaia numbers the plan when it saves it
            found = self.g.find("ideaplan", f"(Ideaplan.id : {plan['id']})", limit=1)
            plan = found[0] if found else plan
        return {"id": plan["id"], "version": plan.get("version"), "status": plan.get("status")}

    def update_idea_plan(self, args):
        attrs = {k: args[k] for k in ("status", "error") if args.get(k) is not None}
        if not attrs:
            raise GaiaError("Nothing to update: pass a status and/or an error.")
        self.g.request("PATCH", f"ideaplan/{args['plan']}",
                       body={"data": {"type": "ideaplan", "id": args["plan"], "attributes": attrs}})
        return {"updated": args["plan"], "changedFields": sorted(attrs)}

    def add_idea_plan_issue(self, args):
        p = self.g.project(args["project"])
        issue = self.g.issue_by_number(args["issue_number"])
        if issue.get("projectId") not in (None, p["id"]):
            raise GaiaError(f"Issue #{args['issue_number']} is not in project {p.get('name')}.")
        plan = self.g.find("ideaplan", f"(Ideaplan.id : {args['plan']})", limit=1)
        if not plan:
            raise GaiaError(f"Idea plan '{args['plan']}' was not found or is not visible to {self.g.email}.")
        payload = self.g.request("POST", "ideaplanissue", body={"data": {"type": "ideaplanissue", "attributes": {
            "ideaId": plan[0]["ideaId"], "ideaplanId": plan[0]["id"], "key": args["key"], "issueId": issue["id"]}}})
        return {"id": self._created(payload, "idea plan issue")["id"], "key": args["key"],
                "issueNumber": issue.get("issueNumber")}

    def upload_idea_screen(self, args):
        key = str(args.get("key") or "").strip()
        if not key:
            raise GaiaError("key is required.")
        idea = self._idea(args["idea"])
        name = re.sub(r"[^\w.-]", "_", key)
        if not name.lower().endswith(".png"):
            name += ".png"
        if args.get("path"):
            path = os.path.abspath(os.path.expanduser(args["path"]))
            if not os.path.isfile(path):
                raise GaiaError(f"File not found: {path}")
            with open(path, "rb") as f:
                content = f.read()
        elif args.get("png_base64"):
            try:
                content = base64.b64decode(args["png_base64"], validate=True)
            except ValueError:
                raise GaiaError("png_base64 is not valid base64.")
        else:
            raise GaiaError("Pass the PNG as path or png_base64.")
        if not content.startswith(b"\x89PNG"):
            raise GaiaError("The screen must be a PNG.")
        if len(content) > 10 * 1024 * 1024:
            raise GaiaError("File is larger than 10 MB.")
        reply = self.g.upload(name, content, {"relatedId": idea["id"], "relatedTo": "idea"})
        return {"uploadId": self._created(reply, "upload")["id"], "key": key, "name": name, "ideaId": idea["id"]}

    # -- Agent memory --------------------------------------------------------------------------

    SUBJECT_TYPES = ("idea", "issue")
    LESSON_KINDS = ("preference", "practice", "mistake")
    LESSON_STATUSES = ("candidate", "active", "retired")
    STATE_MAX = 8000
    LESSON_TEXT_MAX = 300

    @classmethod
    def _lesson_text(cls, value):
        text = str(value or "").strip()
        if not text or len(text) > cls.LESSON_TEXT_MAX:
            raise GaiaError(f"text is required and at most {cls.LESSON_TEXT_MAX} characters.")
        return text

    def _agent_id(self, args):
        return self.g.agent(args["agent"])["id"]

    def _subject(self, args):
        if args.get("subject_type") not in self.SUBJECT_TYPES:
            raise GaiaError("subject_type must be idea or issue.")
        if not str(args.get("subject_id") or "").strip():
            raise GaiaError("subject_id is required.")
        return args["subject_type"], str(args["subject_id"]).strip()

    @staticmethod
    def _state_view(row):
        return {"id": row.get("id"), "version": int(row.get("version") or 0), "sessionId": row.get("sessionId"),
                "state": json.loads(row.get("body") or "{}"), "dateModified": row.get("dateModified")}

    def get_agent_state(self, args):
        subject_type, subject_id = self._subject(args)
        row = self.g.agent_state(self._agent_id(args), subject_type, subject_id)
        if not row:
            return {"exists": False, "version": None, "state": None}
        return dict(self._state_view(row), exists=True)

    def put_agent_state(self, args):
        """Create the state (no version given) or replace it (the version read last); a stale or missing version is
        a conflict to resolve by rereading, not an error to retry blindly."""
        subject_type, subject_id = self._subject(args)
        agent_id = self._agent_id(args)
        body = self._json_text(args.get("state"), "state")
        try:
            parsed = json.loads(body) if body else None
        except ValueError:
            parsed = None
        if not isinstance(parsed, dict):
            raise GaiaError("state must be a JSON object.")
        if len(body) > self.STATE_MAX:
            raise GaiaError(f"state is {len(body)} characters; at most {self.STATE_MAX}.")
        attrs = {"body": body}
        if args.get("session_id"):
            attrs["sessionId"] = args["session_id"]
        version = args.get("version")
        if version is not None:
            try:
                version = int(version)
            except (TypeError, ValueError):
                raise GaiaError("version must be the integer from gaia_get_agent_state.")
        try:
            if version is None:
                attrs.update(agentId=agent_id, subjectType=subject_type, subjectId=subject_id)
                payload = self.g.request("POST", "agentstate", body={"data": {"type": "agentstate", "attributes": attrs}})
            else:
                row = self.g.agent_state(agent_id, subject_type, subject_id)
                if not row:
                    raise GaiaError("No working state exists for this subject yet: write it without a version.")
                attrs["version"] = version
                payload = self.g.request("PATCH", f"agentstate/{row['id']}", body={"data": {
                    "type": "agentstate", "id": row["id"], "attributes": attrs}})
        except GaiaError as e:
            if e.status == 409:
                what = "the working state changed since you read it" if version is not None \
                    else "a working state exists already for this subject"
                raise GaiaError(f"Version conflict: {what}. Call gaia_get_agent_state, merge, and write again "
                                "with its version.", 409)
            raise
        saved = self.g.flatten(payload)
        row = saved[0] if saved and saved[0].get("version") is not None else \
            self.g.agent_state(agent_id, subject_type, subject_id)
        return {"id": row["id"], "version": int(row.get("version") or 0)}

    @staticmethod
    def _lesson_view(row):
        try:
            evidence = json.loads(row.get("evidence") or "[]")
        except ValueError:
            evidence = []
        return {"id": row.get("id"), "kind": row.get("kind"), "text": row.get("text"), "status": row.get("status"),
                "weight": int(row.get("weight") or 0), "mergedInto": row.get("mergedInto"), "evidence": evidence}

    def list_agent_lessons(self, args):
        status = args.get("status")
        if status and status not in self.LESSON_STATUSES:
            raise GaiaError("status must be candidate, active or retired.")
        rows = self.g.agent_lessons(self._agent_id(args), status)
        return {"count": len(rows), "lessons": [self._lesson_view(r) for r in rows]}

    @staticmethod
    def _same_text(a, b):
        return " ".join(str(a or "").lower().split()) == " ".join(str(b or "").lower().split())

    def add_agent_lesson(self, args):
        """A candidate lesson for the agent; text matching an existing lesson (ignoring case and spacing) adds the
        evidence to that lesson instead."""
        agent_id = self._agent_id(args)
        if args.get("kind") not in self.LESSON_KINDS:
            raise GaiaError("kind must be preference, practice or mistake.")
        text = self._lesson_text(args.get("text"))
        subject_type, subject_id = self._subject(args)
        ref = {"type": subject_type, "id": subject_id}
        match = next((r for r in self.g.agent_lessons(agent_id) if r.get("status") != "retired"
                      and self._same_text(r.get("text"), text)), None)
        if match:
            evidence = self._lesson_view(match)["evidence"]
            if ref not in evidence:
                evidence.append(ref)
                self._patch_lesson(match["id"], {"evidence": json.dumps(evidence, ensure_ascii=False)})
            return {"id": match["id"], "created": False, "evidenceCount": len(evidence)}
        payload = self.g.request("POST", "agentlesson", body={"data": {"type": "agentlesson", "attributes": {
            "agentId": agent_id, "kind": args["kind"], "text": text, "status": "candidate", "weight": 0,
            "evidence": json.dumps([ref], ensure_ascii=False)}}})
        return {"id": self._created(payload, "lesson")["id"], "created": True, "evidenceCount": 1}

    def _patch_lesson(self, lesson_id, attrs):
        self.g.request("PATCH", f"agentlesson/{lesson_id}",
                       body={"data": {"type": "agentlesson", "id": lesson_id, "attributes": attrs}})

    def update_agent_lesson(self, args):
        """Consolidation: set a lesson's status, weight, text or mergedInto."""
        attrs = {}
        for key, attr in (("status", "status"), ("weight", "weight"), ("text", "text"), ("merged_into", "mergedInto")):
            if args.get(key) is not None:
                attrs[attr] = args[key]
        if not attrs:
            raise GaiaError("Nothing to update: pass status, weight, text and/or merged_into.")
        if "status" in attrs and attrs["status"] not in self.LESSON_STATUSES:
            raise GaiaError("status must be candidate, active or retired.")
        if "weight" in attrs:
            try:
                attrs["weight"] = int(attrs["weight"])
            except (TypeError, ValueError):
                raise GaiaError("weight must be an integer.")
        if "text" in attrs:
            attrs["text"] = self._lesson_text(attrs["text"])
        if not str(args.get("lesson") or "").strip():
            raise GaiaError("lesson (the lesson id) is required.")
        if attrs.get("mergedInto") == args["lesson"]:
            raise GaiaError("A lesson cannot be merged into itself.")
        self._patch_lesson(args["lesson"], attrs)
        return {"updated": args["lesson"], "changedFields": sorted(attrs)}


IDEA_ARG = {"type": "string", "description": "The idea's id."}
AGENT_ARG = {"type": "string", "description": "The agent's name, email or id (gaia_list_agents)."}
SUBJECT_TYPE_ARG = {"type": "string", "enum": ["idea", "issue"]}
LESSON_KINDS = Tools.LESSON_KINDS
LESSON_STATUSES = Tools.LESSON_STATUSES
DOC_ARG = {"type": "string", "description": "The doc's id (gaia_list_docs lists them)."}
MARKDOWN_ARG = {"type": "string",
                "description": "Markdown (CommonMark with tables and strikethrough; raw HTML is escaped). A ```mermaid "
                               "fence becomes a diagram block, any other fence a code block."}
PROJECT_ARG = {"type": "string",
               "description": "Project name or short code. Gaia work goes in 'A Gaia', Prometheus work in 'A Prometheus'."}
DESCRIPTION_ARG = {"type": "string",
                   "description": "Issue description as HTML (Prometheus renders HTML), e.g. <p>…</p><ul><li>…</li></ul>."}
COMPLEXITY_ARG = {"type": "string", "enum": list(COMPLEXITIES),
                  "description": "Recommended model for the agent that works it. complex (Opus) only when the work "
                                 "itself needs judgement: an open design decision, a contract or cross-repo change, a "
                                 "migration, or an unclear root cause. simple (Sonnet) when the issue already fixes "
                                 "the design and contract, even if the change is large or touches several files "
                                 "(size is not complexity). Stored as a 'Complexity: <value>' line at the end of the "
                                 "description."}
FIELD_ARGS = {
    "type": {"type": "string", "description": "Issue type label or value, any case, e.g. Task, Bug, Story, Epic, Sub Task (sub_task), Research, "
                                       "Change Request (change_request)."},
    "status": {"type": "string", "description": "Status name, e.g. new, in_progress, in_review, feedback, pending, deferred, done, wont_fix."},
    "priority": {"type": "string", "enum": list(PRIORITIES)},
    "milestone": {"type": "string", "description": "Milestone name or id. Empty string means backlog."},
    "assignee": {"type": "string", "description": "Project member email, name or id, or 'me'."},
    "start_date": {"type": "string", "description": "YYYY-MM-DD"},
    "end_date": {"type": "string", "description": "YYYY-MM-DD"},
    "parent_issue_number": {"type": "integer", "description": "Make this a child of another issue."},
}

TOOLS = [
    ("gaia_whoami", "whoami", "Show which Gaia user this server signs in as and which projects it belongs to.",
     {"type": "object", "properties": {}}),
    ("gaia_list_agents", "list_agents",
     "List the agents visible to the caller: id, name, email, purpose and account status.",
     {"type": "object", "properties": {}}),
    ("gaia_get_agent_spec", "get_agent_spec",
     "Get an agent's spec (role prompt, model config, limits, permission mode, tool grants, skills) by the agent's "
     "name, email or id. Needs the agentspec.get permission.",
     {"type": "object", "properties": {"agent": {"type": "string", "description": "The agent's name, email or id."}},
      "required": ["agent"]}),
    ("gaia_list_projects", "list_projects", "List projects visible to the Claude user, optionally filtered by name or short code.",
     {"type": "object", "properties": {"search": {"type": "string"}}}),
    ("gaia_project_options", "project_options",
     "Show a project's issue types, statuses, priorities, milestones and members. Use before creating or updating issues.",
     {"type": "object", "properties": {"project": PROJECT_ARG}, "required": ["project"]}),
    ("gaia_list_issues", "list_issues", "List a project's issues, newest first, with optional filters.",
     {"type": "object", "properties": {
         "project": PROJECT_ARG,
         "status": {"type": "string"},
         "search": {"type": "string", "description": "Text the subject contains."},
         "assigned_to_me": {"type": "boolean"},
         "milestone": {"type": "string", "description": "Milestone name or id, within the project."},
         "limit": {"type": "integer", "minimum": 1, "maximum": 100},
         "page": {"type": "integer", "minimum": 1,
                  "description": "Page of `limit` issues (default 1); keep going while hasMore is true."}},
      "required": ["project"]}),
    ("gaia_list_milestones", "list_milestones",
     "List a project's milestones (latest end date first): name, id, status, type, start and end dates. "
     "Optionally only those with a status, e.g. completed.",
     {"type": "object", "properties": {"project": PROJECT_ARG, "status": {"type": "string"}},
      "required": ["project"]}),
    ("gaia_get_milestone", "get_milestone",
     "Get one milestone by name or id: its dates, status, description and issue counts per status. "
     "Read its issues with gaia_list_issues and the milestone argument.",
     {"type": "object", "properties": {"project": PROJECT_ARG,
                                       "name": {"type": "string"},
                                       "id": {"type": "string", "description": "The milestone's id (instead of name)."}},
      "required": ["project"]}),
    ("gaia_add_comment", "add_comment",
     "Add a comment to an issue's thread (HTML). Use it to record what was done, findings, decisions and next steps.",
     {"type": "object", "properties": {"issue_number": {"type": "integer"},
                                       "comment": {"type": "string", "description": "HTML, e.g. <p>…</p><ul><li>…</li></ul>."}},
      "required": ["issue_number", "comment"]}),
    ("gaia_attach_file", "attach_file",
     "Attach a local file (screenshot, PDF, text, log) to an issue; it shows in the issue's Files box. Max 10 MB.",
     {"type": "object", "properties": {"issue_number": {"type": "integer"},
                                       "file_path": {"type": "string", "description": "Absolute path to the local file."}},
      "required": ["issue_number", "file_path"]}),
    ("gaia_log_time", "log_time",
     "Log time against an issue: time spent on work (default), or an estimate. A day is 8 hours.",
     {"type": "object", "properties": {
         "issue_number": {"type": "integer"},
         "hours": {"type": "integer", "minimum": 0},
         "minutes": {"type": "integer", "minimum": 0},
         "days": {"type": "integer", "minimum": 0},
         "description": {"type": "string", "description": "What the time was spent on."},
         "spent_on": {"type": "string", "description": "YYYY-MM-DD, defaults to today. Ignored for estimates."},
         "kind": {"type": "string", "enum": ["spent", "estimate"]}},
      "required": ["issue_number", "description"]}),
    ("gaia_get_issue", "get_issue",
     "Get one issue by its issue number, with description, its latest comments (oldest first; olderComments says "
     "whether there are more), logged/estimated time, its attached files (read them with gaia_get_file) and its links "
     "(blocks, blockedBy, relates, splitInto, splitFrom, parent, children).",
     {"type": "object", "properties": {
         "issue_number": {"type": "integer"},
         "comments": {"type": "integer", "minimum": 1, "maximum": 100, "description": "Latest comments to return (default 10)."}},
      "required": ["issue_number"]}),
    ("gaia_link_issues", "link_issues",
     "Link two issues (they may be in different projects of one workspace): `source` blocks `target` (type blocks), "
     "relates to it (relates) or was split into it (splits). Gaia refuses a cycle, a duplicate or another workspace; "
     "the message says why. Read an issue's links with gaia_get_issue.",
     {"type": "object", "properties": {
         "source": {"type": "integer", "description": "Issue number of the blocking / splitting / first issue."},
         "target": {"type": "integer", "description": "Issue number of the blocked / split-off / second issue."},
         "type": {"type": "string", "enum": ["blocks", "relates", "splits"]}},
      "required": ["source", "target", "type"]}),
    ("gaia_unlink_issues", "unlink_issues",
     "Remove an issue link by its id (gaia_get_issue lists each link's linkId under links).",
     {"type": "object", "properties": {"link_id": {"type": "string"}}, "required": ["link_id"]}),
    ("gaia_get_file", "get_file",
     "Read a file attached to an issue (gaia_get_issue lists them under files), e.g. a mockup. An image comes back "
     "as an image you can see; any other file is saved locally and its path returned. Max 10 MB.",
     {"type": "object", "properties": {
         "issue_number": {"type": "integer"},
         "name": {"type": "string", "description": "The attachment's file name, e.g. agents-list.png."},
         "upload_id": {"type": "string", "description": "The attachment's id (instead of name)."}},
      "required": ["issue_number"]}),
    ("gaia_create_issue", "create_issue",
     "Create an issue in a Projects4Me project. Defaults: type Task, status new, priority medium, assignee me, "
     "start date today, end date a week later, milestone Claude-v1. A milestone the project doesn't have yet "
     "(Claude-v1 or the one you name) is created; an empty milestone means the backlog. "
     "Always judge its complexity: it picks the model the agent works it with.",
     {"type": "object", "properties": dict({"project": PROJECT_ARG, "subject": {"type": "string"},
                                            "description": DESCRIPTION_ARG, "complexity": COMPLEXITY_ARG},
                                           **FIELD_ARGS),
      "required": ["project", "subject", "complexity"]}),
    ("gaia_create_milestone", "create_milestone",
     "Create a milestone in a project (or return the existing one with that name). Defaults: in progress, from today "
     "for 30 days.",
     {"type": "object", "properties": {"project": PROJECT_ARG, "name": {"type": "string"},
                                       "start_date": {"type": "string", "description": "YYYY-MM-DD"},
                                       "end_date": {"type": "string", "description": "YYYY-MM-DD"},
                                       "description": {"type": "string"}},
      "required": ["project", "name"]}),
    ("gaia_update_issue", "update_issue",
     "Update an existing issue by number: status, priority, type, subject, description, complexity, assignee, "
     "milestone, dates or parent.",
     {"type": "object", "properties": dict({"issue_number": {"type": "integer"}, "subject": {"type": "string"},
                                            "description": DESCRIPTION_ARG, "complexity": COMPLEXITY_ARG},
                                           **FIELD_ARGS),
      "required": ["issue_number"]}),
    ("gaia_list_docs", "list_docs",
     "List a project's docs (Gaia Docs) by title: id, title, owner, locked, last change and link. "
     "Optionally only titles containing some text.",
     {"type": "object", "properties": {
         "project": PROJECT_ARG,
         "title": {"type": "string", "description": "Text the title contains."},
         "limit": {"type": "integer", "minimum": 1, "maximum": 100},
         "page": {"type": "integer", "minimum": 1,
                  "description": "Page of `limit` docs (default 1); keep going while hasMore is true."}},
      "required": ["project"]}),
    ("gaia_get_doc", "get_doc",
     "Get one doc by id: title, project, owner, locked, its saved content as plain text (or HTML), its links "
     "(the docs it references / relates to) and backlinks (the docs linking to it), each with the link's linkId.",
     {"type": "object", "properties": {
         "doc": DOC_ARG,
         "format": {"type": "string", "enum": ["text", "html"], "description": "Content as plain text (default) or HTML."}},
      "required": ["doc"]}),
    ("gaia_create_doc", "create_doc",
     "Create a doc in a project, owned by me, optionally with Markdown content (written through the collab server "
     "like gaia_update_doc_content). Returns its id.",
     {"type": "object", "properties": {"project": PROJECT_ARG, "title": {"type": "string"}, "content": MARKDOWN_ARG},
      "required": ["project", "title"]}),
    ("gaia_update_doc_content", "update_doc_content",
     "Write Markdown into a doc through the collab server, as my own edit (open editors see it at once): replace "
     "its content (a checkpoint version is taken first) or append to it. Refused when the doc is locked or I may not "
     "edit it; any refusal leaves the doc as it was. Don't resend an append that may have landed.",
     {"type": "object", "properties": {
         "doc": DOC_ARG, "content": MARKDOWN_ARG,
         "mode": {"type": "string", "enum": ["replace", "append"]}},
      "required": ["doc", "content", "mode"]}),
    ("gaia_link_docs", "link_docs",
     "Link two docs, possibly in different projects: `source` references `target` (type references) or relates to "
     "it (relates). Gaia refuses a self link, a duplicate or a missing doc; the message says why. Read a doc's links "
     "with gaia_get_doc.",
     {"type": "object", "properties": {
         "source": {"type": "string", "description": "Id of the doc that links."},
         "target": {"type": "string", "description": "Id of the doc linked to."},
         "type": {"type": "string", "enum": ["references", "relates"]}},
      "required": ["source", "target", "type"]}),
    ("gaia_unlink_docs", "unlink_docs",
     "Remove a doc link by its id (gaia_get_doc lists each link's linkId under links and backlinks).",
     {"type": "object", "properties": {"link_id": {"type": "string"}}, "required": ["link_id"]}),
    ("gaia_get_idea", "get_idea",
     "Get an idea with its messages, plans and plan issues, and the project's short code.",
     {"type": "object", "properties": {"idea": IDEA_ARG}, "required": ["idea"]}),
    ("gaia_list_ideas", "list_ideas", "List a project's ideas, newest first, optionally by status.",
     {"type": "object", "properties": {"project": PROJECT_ARG, "status": {"type": "string"}}, "required": ["project"]}),
    ("gaia_add_idea_message", "add_idea_message",
     "Post a message to an idea's thread. screens: list of {uploadId, key, title, version, width, height} from "
     "gaia_upload_idea_screen.",
     {"type": "object", "properties": {
         "idea": IDEA_ARG, "body": {"type": "string"}, "kind": {"type": "string", "description": "Default 'message'."},
         "steps": {"type": ["array", "string"], "description": "Progress steps (JSON)."},
         "ideaplanId": {"type": "string"}, "costUsd": {"type": "number"},
         "screens": {"type": ["array", "string"]}},
      "required": ["idea", "body"]}),
    ("gaia_add_idea_plan", "add_idea_plan", "Propose a plan for an idea. Returns the plan's id and version.",
     {"type": "object", "properties": {"idea": IDEA_ARG,
                                       "body": {"type": ["object", "array", "string"], "description": "The plan, as JSON."}},
      "required": ["idea", "body"]}),
    ("gaia_update_idea_plan", "update_idea_plan", "Set an idea plan's status and/or error.",
     {"type": "object", "properties": {"plan": {"type": "string", "description": "The plan's id."},
                                       "status": {"type": "string"}, "error": {"type": "string"}},
      "required": ["plan"]}),
    ("gaia_add_idea_plan_issue", "add_idea_plan_issue",
     "Record the issue created for a plan's key. Resolves the issue by number.",
     {"type": "object", "properties": {"plan": {"type": "string", "description": "The plan's id."},
                                       "key": {"type": "string"}, "issue_number": {"type": "integer"},
                                       "project": PROJECT_ARG},
      "required": ["plan", "key", "issue_number", "project"]}),
    ("gaia_upload_idea_screen", "upload_idea_screen",
     "Upload a PNG screen to an idea. Returns the upload id to use in a message's screens.",
     {"type": "object", "properties": {"idea": IDEA_ARG, "key": {"type": "string"},
                                       "path": {"type": "string", "description": "Absolute path to a PNG."},
                                       "png_base64": {"type": "string", "description": "PNG bytes, base64 (instead of path)."}},
      "required": ["idea", "key"]}),
    ("gaia_get_agent_state", "get_agent_state",
     "Read an agent's working state for one subject (an idea or issue): its version and the state object. "
     "exists is false when there is none yet.",
     {"type": "object", "properties": {"agent": AGENT_ARG, "subject_type": SUBJECT_TYPE_ARG,
                                       "subject_id": {"type": "string"}},
      "required": ["agent", "subject_type", "subject_id"]}),
    ("gaia_put_agent_state", "put_agent_state",
     "Write an agent's working state for a subject. Omit version to create it; to replace it pass the version "
     "gaia_get_agent_state returned. A stale version is refused as a conflict: reread, merge and write again. "
     "Returns the new version.",
     {"type": "object", "properties": {"agent": AGENT_ARG, "subject_type": SUBJECT_TYPE_ARG,
                                       "subject_id": {"type": "string"},
                                       "state": {"type": ["object", "string"], "description": "The state, a JSON object (at most 8,000 characters)."},
                                       "version": {"type": "integer"}, "session_id": {"type": "string"}},
      "required": ["agent", "subject_type", "subject_id", "state"]}),
    ("gaia_list_agent_lessons", "list_agent_lessons",
     "List an agent's lessons, highest weight first, optionally by status (candidate, active, retired).",
     {"type": "object", "properties": {"agent": AGENT_ARG, "status": {"type": "string", "enum": list(LESSON_STATUSES)}},
      "required": ["agent"]}),
    ("gaia_add_agent_lesson", "add_agent_lesson",
     "Propose a lesson candidate for an agent, with the subject it came from as evidence. Text matching an "
     "existing lesson (ignoring case and spacing) adds the evidence to it instead of creating a row.",
     {"type": "object", "properties": {"agent": AGENT_ARG, "kind": {"type": "string", "enum": list(LESSON_KINDS)},
                                       "text": {"type": "string", "description": "At most 300 characters, phrased as an instruction."},
                                       "subject_type": SUBJECT_TYPE_ARG, "subject_id": {"type": "string"}},
      "required": ["agent", "kind", "text", "subject_type", "subject_id"]}),
    ("gaia_update_agent_lesson", "update_agent_lesson",
     "Consolidation: set a lesson's status, weight, text and/or mergedInto (the id of the lesson it was merged into).",
     {"type": "object", "properties": {"lesson": {"type": "string", "description": "The lesson's id."},
                                       "status": {"type": "string", "enum": list(LESSON_STATUSES)},
                                       "weight": {"type": "integer"}, "text": {"type": "string"},
                                       "merged_into": {"type": "string"}},
      "required": ["lesson"]}),
]


# ---------------------------------------------------------------------------------------------
# MCP over stdio
# ---------------------------------------------------------------------------------------------

class Server:
    def __init__(self):
        self.tools = Tools(Gaia())
        self.by_name = {name: method for name, method, _, _ in TOOLS}

    def handle(self, msg):
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "initialize":
            requested = params.get("protocolVersion")
            return {"protocolVersion": requested if requested in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0],
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                    "instructions": ("Projects4Me issue tracker (Gaia). Every piece of work needs an issue: "
                                     "Gaia work goes in project 'A Gaia', Prometheus work in 'A Prometheus'. "
                                     "Search with gaia_list_issues before creating to avoid duplicates. "
                                     "Issues go in the Claude-v1 milestone. While working, log time with "
                                     "gaia_log_time and record details with gaia_add_comment. Project docs "
                                     "(gaia_*_doc*) take Markdown; a ```mermaid fence is a diagram.")}
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": [{"name": n, "description": d, "inputSchema": s} for n, _, d, s in TOOLS]}
        if method == "tools/call":
            name = params.get("name")
            if name not in self.by_name:
                raise LookupError(f"Unknown tool: {name}")
            try:
                result = getattr(self.tools, self.by_name[name])(params.get("arguments") or {})
                if isinstance(result, Content):
                    return {"content": list(result)}
                return {"content": [{"type": "text", "text": json.dumps(result, indent=2, ensure_ascii=False)}]}
            except (GaiaError, ValueError, KeyError) as e:
                msg = f"Missing argument: {e}" if isinstance(e, KeyError) else str(e)
                return {"content": [{"type": "text", "text": msg}], "isError": True}
        raise LookupError(f"Method not found: {method}")

    def run(self):
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                self.send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
                continue
            if "id" not in msg:
                continue  # notification (e.g. notifications/initialized)
            try:
                self.send({"jsonrpc": "2.0", "id": msg["id"], "result": self.handle(msg)})
            except LookupError as e:
                self.send({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": str(e)}})
            except Exception as e:  # keep the server alive on unexpected errors
                log(f"error handling {msg.get('method')}: {e!r}")
                self.send({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32603, "message": str(e)}})

    @staticmethod
    def send(obj):
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    load_env_file(os.environ.get("GAIA_MCP_ENV", os.path.join(LOCAL_DIR, "gaia-mcp.env")))
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stdin.reconfigure(encoding="utf-8")
    Server().run()
