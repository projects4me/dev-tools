# gaia-mcp — Projects4Me issues and docs for Claude Code

An MCP server that lets Claude Code find, create and update Projects4Me issues and docs through Gaia's REST API
(doc content through the docs collab server).
It signs in as a dedicated Claude user (OAuth2 client_credentials grant), so Gaia's ACL applies to everything it does.
Pure Python standard library, like `p4m`: nothing to install.

## Tools

| Tool | What it does |
|---|---|
| `gaia_whoami` | Which user it signs in as, and which projects that user belongs to |
| `gaia_list_agents` | The agents visible to the user: id, name, email, purpose and account status |
| `gaia_get_agent_spec` | An agent's spec (role prompt, model config, limits, permission mode, tool grants, skills) by name, email or id; needs `agentspec.get`. Python callers (Talos) use `Gaia.agent_spec(name_or_id)` |
| `gaia_list_projects` | Projects visible to the user, filterable by name or short code |
| `gaia_project_options` | A project's issue types, statuses, priorities, milestones and members |
| `gaia_list_issues` | A project's issues, newest first; filter by status, subject text, milestone (name or id) or assigned to me; `page` reads past the first 100 (`hasMore`) |
| `gaia_list_milestones` | A project's milestones with status, type and dates; optionally only one status (e.g. completed) |
| `gaia_get_milestone` | One milestone by name or id: dates, status, description and issue counts per status |
| `gaia_get_issue` | One issue by number, with its description, complexity, comments, logged/estimated time, attached files and links (`blocks`, `blockedBy`, `relates`, `splitInto`, `splitFrom`, `parent`, `children`) |
| `gaia_link_issues` | Link two issues (`source`, `target`, `type` = blocks / relates / splits); Gaia's refusal (cycle, duplicate, other workspace) comes back as its own message |
| `gaia_unlink_issues` | Remove a link by its `link_id` (listed under `links` by `gaia_get_issue`) |
| `gaia_get_file` | Read a file attached to an issue, by name or id: an image (PNG, JPEG, GIF, WebP) comes back as an image the agent sees; any other file is saved under the system temp folder (`gaia-mcp/<issue>/`) and its path returned. Max 10 MB |
| `gaia_create_issue` | Create an issue (defaults: Task, `new`, `medium`, assigned to me, starts today, ends a week later, milestone Claude-v1); `complexity` is required. A milestone the project doesn't have yet (Claude-v1 or the one named) is created; `""` means the backlog |
| `gaia_create_milestone` | Create a milestone in a project, or return the existing one with that name (defaults: in progress, from today for 30 days) |
| `gaia_add_comment` | Add an HTML comment to the issue's thread (creates the thread on first comment, like Prometheus) |
| `gaia_attach_file` | Attach a local screenshot, PDF or text file to an issue (shows in its Files box; max 10 MB) |
| `gaia_log_time` | Log spent time (default) or an estimate, with a description; a day is 8 hours |
| `gaia_update_issue` | Change status, priority, type, subject, description, complexity, assignee, milestone, dates or parent |
| `gaia_get_agent_state` / `gaia_put_agent_state` | An agent's working state for one subject (idea or issue): read it with its `version`; write it without a version to create, or with the version read to replace it. A stale version comes back as a clear "Version conflict" (HTTP 409): reread, merge, write again |
| `gaia_list_agent_lessons` | An agent's lessons, heaviest first, optionally by status (candidate, active, retired) |
| `gaia_add_agent_lesson` | A lesson candidate with the subject as evidence; a text matching an existing lesson (ignoring case and spacing) adds evidence to it instead |
| `gaia_update_agent_lesson` | Consolidation: set a lesson's status, weight, text or `mergedInto` |
| `gaia_list_docs` | A project's docs by title (filter by text the title contains): id, title, owner, locked, last change, link; `page` past the first 100 (`hasMore`) |
| `gaia_get_doc` | One doc by id: its metadata, saved content as plain text (or `format: html`), `links` (docs it references / relates to) and `backlinks`, each with its `linkId` and the other doc's project |
| `gaia_create_doc` | Create a doc in a project, owned by me, optionally with Markdown `content` (appended through the collab server) |
| `gaia_update_doc_content` | Write Markdown into a doc through the collab server: `mode` `replace` (after a checkpoint version) or `append`. ```` ```mermaid ```` fences become diagram blocks |
| `gaia_link_docs` | Link two docs, across projects too (`source`, `target`, `type` = references / relates); Gaia's refusal (self link, duplicate, missing doc) comes back as its own message |
| `gaia_unlink_docs` | Remove a doc link by its `link_id` (listed by `gaia_get_doc`) |

Python callers use `Gaia.links_of(number)`, `Gaia.blockers_in_project(project_id)` (`{target number: [source numbers]}` in one query), `Gaia.link_issues(source, target, type)` and `Gaia.unlink(link_id)`; a 422 from Gaia is raised as `GaiaValidationError` (a `GaiaError` with Gaia's message), so a refused link differs from Gaia being down.

Projects are given by name or short code: Gaia work goes in **A Gaia** (`agaia`), Prometheus work in
**A Prometheus** (`aprom`). Types, statuses, milestones and members are given by name. Descriptions are HTML,
because that's what Prometheus renders.

**Complexity** (`simple` or `complex`) is the recommended model for the agent that works the issue:
Talos runs `complex` issues on Opus and `simple` ones on Sonnet. Gaia has no field for it, so it is stored as a
`Complexity: <value>` line at the end of the description (type the same line in Prometheus to set it by hand).
Updating the description keeps the existing marker unless the new text has one.

**Doc content** is never written to Gaia directly (Gaia Docs D-017): `gaia_create_doc` and
`gaia_update_doc_content` send the Markdown with the agent's own token to the collab server's
`PUT /api/docs/<docId>/content` (Hermes ADR D-041, `hermes/collab/README.md`), which converts it, merges it into
open editors as the agent's edit and saves it. `COLLAB_URL` names the server (default the local stack,
`https://collab.local-projects4.me`; set the live one with the live `GAIA_URL`). A refused write (locked doc, no
`doccontent.update`, content that doesn't fit) leaves the doc as it was and comes back with the server's reason; a
`409 conflict` on a replace can be sent again. Only a write whose answer was lost or unconfirmed (a timeout, a 5xx, a
reply that isn't the server's JSON) can have landed; the tool says so, so read the doc with `gaia_get_doc` before
resending an `append`. Images, attachments and doc hierarchy are not covered.

## Setup

`dev-tools/installer/p4m configure` does all of this. By hand:

1. Copy `gaia-mcp.env.example` to `gaia-mcp.env` (git-ignored) and fill in `GAIA_EMAIL` (the agent's email, to find its user),
   `GAIA_CLIENT_ID` and `GAIA_CLIENT_SECRET` (the agent's own OAuth credentials). In the Pr4M workspace these are
   the shared **Agent Odysseus** credentials.
2. Register it with Claude Code once, at user scope so it works in the workspace and in every repo:

   ```bash
   claude mcp add --scope user gaia -- python3 "<workspace>/dev-tools/gaia-mcp/server.py"
   ```

3. Restart Claude Code (or run `/mcp`) and ask it to run `gaia_whoami`.

## Local or live

`GAIA_URL` (API) and `GAIA_UI_URL` (Prometheus, for issue links) pick the environment; they default to the local
p4m stack (`https://api.local-projects4.me`). To work against **live**, point them at the live API and app, and use
the agent's **live** client id and secret.

`COLLAB_URL` picks the docs collab server the same way.

To keep both, give each its own env file and register two servers; `GAIA_MCP_ENV` names the file to read
(`dev-tools/ai` honours it too):

```bash
claude mcp add --scope user gaia       -e GAIA_MCP_ENV="<workspace>/dev-tools/gaia-mcp/live.env"  -- python3 "<workspace>/dev-tools/gaia-mcp/server.py"
claude mcp add --scope user gaia-local -e GAIA_MCP_ENV="<workspace>/dev-tools/gaia-mcp/gaia-mcp.env" -- python3 "<workspace>/dev-tools/gaia-mcp/server.py"
```

Talos reads the file named by `gaiaEnv` in `talos/agents/<name>/agent.json` (default `gaia-mcp/gaia-mcp.env`), so
point that file at the environment whose Hermes Talos listens to (`hermesUrl` in `talos/config.local.json`).

The local p4m CA comes from the system store (`p4m trust`); set `GAIA_CA_FILE` if your proxy's CA isn't there.
Live uses a public certificate and needs nothing.

## Service clients (`service_client.py`)

For a service that acts as itself rather than as an agent user (Talos as a runtime: `talos/lib/service_identity.py`):

- `Enrollment(gaia).request(name, kind, enrollment_token=None)` makes the anonymous enrollment request (user code,
  expiry, poll token); `wait(requested)` polls until an admin approves (or at once with a valid enrollment token) and
  returns `clientId`, `clientSecret` and `serviceClientId`, delivered once. Denied, expired and already-delivered
  requests raise `GaiaError`.
- `service_gaia(base, client_id, client_secret)` is a `Gaia` signed in with client_credentials and no user; it asks
  for a new token when the current one expires.
- `rotate_secret(gaia, service_client_id)` rotates the signed-in service's own secret and returns the new one.
- `delegable_agents(gaia)` lists the agents a runtime may run; `delegated_token(gaia, agent_id)` gets a token acting
  as one of them with the agent-delegation grant (`{accessToken, expiresIn}`), raising `DelegationRefused` when Gaia
  says no.

A process that acts on a token someone else keeps fresh (a Talos run of a Gaia-declared agent) sets
`GAIA_TOKEN_FILE` to the file holding it: `Gaia.token()` reads the file on every call and never signs in. In the
same process, `Gaia.token_source` (a function returning the token) does the same.

Stdlib only; errors carry Gaia's message, never the request (secrets, poll tokens).

## Notes

- The Claude user must be a member of a project to create issues in it (Gaia's project-scoped ACL).
- Search text is limited to letters, digits, spaces and `.,:#/-`, because Gaia's query parser inserts
  values into PHQL without binding them.
- The client secret and tokens never leave this process except in the request to Gaia's `/api/v1/token`.
