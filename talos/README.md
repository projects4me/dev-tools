# Talos: Projects4Me issues → headless Claude Code agents

Talos listens to **Hermes** for issue assignments and hands each one to the right agent, running
`claude -p` headless. The tracker is the only channel: work, questions, blockers and failures all end up
on the issue, and **the assignee is the baton**: whoever an issue is assigned to has the next move.

```
Gaia ──publish──▶ Hermes ──issue.assignee.changed──▶ Talos ──claude -p──▶ agent (e.g. Odysseus)
                                                       │                     │
                                                       └── re-reads issue ◀──┴── comments / PR / hand-off
```

Agents come in two kinds (`kind` in agent.json): **issues** (the default; Odysseus), described below, and
**ideas** (Nestor), which brainstorm ideas with an engineer; see [Ideas agents](#ideas-agents-agent-nestor).

## Run

```bash
dev-tools/talos/talos check                    # Claude CLI (and agy when used), node + socket.io-client, Hermes, agent sign-in
dev-tools/talos/talos agents                   # the registry, with Gaia user and project ids resolved
dev-tools/talos/talos permissions [--json]     # programs Talos' Claude runs used, marked by whether agy's profile allows them
dev-tools/talos/talos enroll                   # register Talos in Gaia as a runtime service client (once per machine)
dev-tools/talos/talos run [--dry-run]          # listen until Ctrl+C (Windows: talos.cmd)
dev-tools/talos/talos dispatch odysseus 3714 [--dry-run] [--engine agy]   # work one issue now, as if just assigned
dev-tools/talos/talos status [--steps 20]                  # what is running now (issues, idea turns) + the latest steps
dev-tools/talos/talos restart --when-idle [--update-runtime]  # drain, then restart (see "Restart when idle")
dev-tools/talos/talos restart --cancel                     # end a drain without restarting
dev-tools/talos/talos runs [--issue 3714] [--limit 50]     # per-run stats (issues and idea turns): model, outcome, cost, turns, context
dev-tools/talos/talos idea-replay nestor 7 [--upto MSG] [--keep-map]  # replay an idea turn on a map copy; writes go to replay.json, not Gaia
dev-tools/talos/talos reset odysseus 3714 [--model]        # after a manual look: fresh iteration allowance
dev-tools/talos/talos clean 3714 [--force]                 # issue finished: remove its .runs/issue-N workspace
dev-tools/talos/talos gc [--dry-run]                       # remove finished issues' workspaces and their p4m test containers, then the Prometheus test images and node_modules volumes no container uses (that prune only on a full gc, not the per-issue one) (also when `talos run` starts and when an issue turns done; a closed issue is removed even with uncommitted changes, the test containers go even when the workspace stays)
python -m unittest discover -s dev-tools/talos/tests       # unit tests (from dev-tools/talos: -s tests)
```

Only one `talos run` per workspace (`--dry-run` too): a second one exits with "Talos is already running (pid N ...); stop it first".

`--dry-run` decides and logs everything but never starts Claude or writes to the tracker. First-time setup:
`npm install` in this folder (the listener needs `socket.io-client`); `p4m runtime setup` does it for the runtime copy.

### Restart when idle

A setting that isn't live, or a merged dev-tools PR, needs a restart of `talos run`, and stopping it interrupts the
runs in flight. `talos restart --when-idle` restarts it without that (`lib/drain.py`):

- It writes a request to `state/restart-request.json`; `talos run` sees it within 5 seconds and **drains**: no worker
  starts a new job (issue runs, workflow steps, idea turns, events runs, orchestrator sweeps), and the running ones
  finish, an issue run with its fresh ship session and PR hand-off. New assignments wait in their worker; nothing is
  lost, because every worker picks its work up again when Talos starts (assigned issues, pending steps, unanswered
  ideas, queued events).
- With `--update-runtime`, once drained it runs `p4m runtime update` (which refuses while a run is active, so it can
  only run now). A failed update is logged and Talos restarts on the current copy.
- Then it exits with code **75**. `talos status` shows `DRAINING (N running)` meanwhile; `talos restart --cancel`
  withdraws the request and the held jobs start. A request left over when Talos starts (it was stopped while
  draining) is dropped.

The restart itself is the service manager's: run Talos as a service that restarts it on a non-zero exit. With
systemd (a user unit, e.g. `~/.config/systemd/user/talos.service`):

```ini
[Service]
ExecStart=/path/to/Pr4M/dev-tools/talos/talos run
Restart=on-failure
RestartSec=5
```

On Windows, or when `talos run` is started by hand in a terminal, it only drains: it exits with code 75 and logs
`restarting: exit 75 ...`; start `talos run` again (a scheduled task or service wrapper with restart on failure
gives the same behaviour as systemd).

### Talos as a runtime service client in Gaia

Talos registers itself in Gaia (`gaiaUrl` in config.json) as a service client of kind `runtime`, without a
hand-copied secret (Gaia rbac decisions D-066, D-068, D-070), the first step towards running agents Gaia declares.
`lib/service_identity.py` does it through gaia-mcp's `service_client.py`; `lib/service_credential.py` keeps the file:

- **Enrollment**: `talos enroll`, or `talos run` when there is no credential (in the background; the agents start
  anyway). With `TALOS_ENROLLMENT_TOKEN` set (a single-use token an admin issued, `POST serviceenrollmenttoken`,
  valid 15 minutes) the request is approved at once. Otherwise Talos prints a user code (`XXX-XXX`) and the expiry;
  an admin approves that code in Prometheus and Talos, polling every 5 seconds, receives the
  client id and secret once (a few failed polls in a row are retried, so a network blip doesn't waste the approval or
  token). The name is `Talos on <hostname>`. Only one process enrolls at a time (a lock file next to the credential).
- **Credential**: `<workspace>/dev-tools/talos/state/service-client.json` (git-ignored), readable only by its owner
  (`chmod 600`; on Windows `icacls` removes inherited access and grants the current user alone). It holds the Gaia
  URL, client id and secret, the Serviceclient id and when the secret was issued; a credential for another Gaia URL
  counts as none. If the permissions can't be set, the credential is still kept (Gaia delivers it once) and Talos
  says so. Neither the secret nor the poll token is ever logged or printed. A restart reuses it.
- **Token**: client_credentials, no user; a new token is requested when the current one is about to expire
  (service tokens have no refresh token).
- **Rotation**: `talos run` checks hourly and rotates the secret once it is a week old (`PATCH serviceclient/{id}`
  with `rotateSecret`); the new secret is stored at once (the previous one is valid only 10 more minutes), and kept in
  memory and saved again on the next check when the write fails. Rotation
  needs the Serviceclient id from the enrollment delivery; without it Talos logs once and keeps the secret.

### Blocks and hand-offs reported to Gaia (`lib/block_reports.py`)

An agent declared in Gaia reports what happened to Gaia's `agentblock` and `agentevent` records (Agent runtime
AR-006), posted as Talos' service client (the runtime Gaia knows), in addition to the comments:

- **A run that ends `blocked`** (any handback reason, `base_test_failed` included, and a run that changed the runtime
  copy) posts an `agentblock`: the issue, the agent, the step (`implement`, or `review_fix` on an address-review run),
  the reason, and the last 8 KB of the run log with tokens, passwords and secret-looking assignments masked. Gaia
  classifies the block and computes its signature. No `blockerIssueId` yet: Agamemnon files the base blocker after the
  handback, so Talos has none at report time.
- **A hand-off to a person after a run** (`needs_input`, `blocked`, `failed`) posts an `agentevent` of kind
  `handed_off` (with `blockId` after a reported block). One Gaia refused is reported when the retry goes through.
  The iteration-limit hand-off is not reported.
- A failed report is logged (`block not reported to Gaia: ...`) and never fails or delays the run. Agents from
  `agent.json` (no Gaia agent id) and workflow steps report nothing.

### Gaia retries reported blocks (`lib/block_retries.py`)

Gaia decides when a reported block is retried (Agent runtime AR-004, D-004), and Talos no longer retries such blocks
itself:

- **A `contention` or `service_down` block** (the class in Gaia's answer to the report) is not handed off. The issue
  stays assigned to the agent in its status, with a comment ("... is blocked (contention), Gaia retries it"). So it
  never reaches Agamemnon's holds and retries (`hold-until-docker`, `hold-until-tomorrow`). Gaia's timer either
  publishes `agent.retry.requested` or, once its caps are reached, escalates the issue to the agent's sponsor.
  The block is kept in the issue's session row (`gaia_block`), so a reconcile (start, reconnect) does not re-run the
  issue while it waits for Gaia; a person's change to the issue still runs it.
- **`agent.retry.requested`** `{blockId, issueId, agentId, attempt}` comes in on the runtime's `runtimes` socket
  (`lib/runtime_requests.py`), and goes to the retrier of the agent it names. The retrier reads the block (it must
  still be this agent's and `retry_due`, so a repeated or late request does nothing), checks that the issue is still
  assigned to the agent, moves the block to `retrying` and queues the issue on the agent's dispatcher (same agent,
  branch and resumed session, with the status's own action; `gaia_retrying` marks the run as the retry). If the move
  fails, nothing is queued: the block stays `retry_due` for the next catch-up. If the issue is already queued or
  running, that run is not the retry: the block is moved back to `retry_due`.
- **Catch-up:** when an agent starts and whenever the socket reconnects, the agent's blocks Gaia left `retry_due` are
  read and retried the same way (Hermes keeps no history).
- **The retry's outcome** is reported as usual. A new block report is the retry failing (Gaia counts it and plans the
  next retry). A run that hands the issue on (`done`, a PR routed, or a hand-off such as `needs_input`) posts a
  `handed_off` event naming the block, which Gaia resolves as `retried_ok`.
- Every other block (`broken`, `other`, no class, or one Gaia could not be told about) is handed off as before. So
  Agamemnon's triage, holds, `ci_fix` and `conflict_fix` flows still cover it, and they still cover agents from
  `agent.json`, which report nothing.

### Agents declared in Gaia

Talos asks Gaia which agents it may run instead of naming them locally (D-067, D-069; `lib/gaia_agents.py`).
agent.json stays for Talos' own agents (Odysseus, Nestor, Agamemnon), which keep their own credentials.

- **Discovery.** Every `gaiaAgentsPollSeconds` (config.json, default 300) `talos run` lists the agents with its
  service token (`GET agent`: Gaia answers a runtime with the delegable agents only) and reads each one's spec
  (`GET agentspec/{id}`). An agent new in the list starts. One gone from it (disabled, its user locked, its delegation
  emptied) takes no new runs: its listener disconnects and its step intake stops, so its steps stay pending in
  Gaia, and a run in progress finishes. It starts again when it is listed again. Edits to a running agent's spec
  apply from its next run; a spec Talos can't run keeps the last good one (and a new agent with one does not start).
  When the list can't be read, nothing changes.
- **Settings.** Gaia owns the name, role prompt, models, limits, tool grants and skills; `lib/agent_spec.py` maps
  them:

  | Spec | Talos setting |
  |---|---|
  | `agent.name` | `gaia-<name>` in state folders and logs (with the id's start when two names collide); the display name |
  | `config.rolePrompt` | the role prompt (required), followed by the granted `skills` (name, description, content) |
  | `config.modelConfig.model` | the model (required); `escalate` and `byComplexity` work as `model.escalate` and `model.byComplexity` in agent.json |
  | `config.maxTurns`, `config.maxRunsPerIssue` | the turn cap and `maxIterations`; null = the template's |
  | `config.permissionMode` | `claude --permission-mode`, one of `default`, `acceptEdits`, `plan`, `auto`, `dontAsk`, `bypassPermissions`; null = the template's |
  | `toolGrants` | added to the template's `allowedTools` (an MCP server or tool, a runtime tool's permission rule) |
  | `config.allowedCommands` | permission rules (`Bash(git status:*)`, a tool name) added to the session settings' `permissions.allow`, after what the repo's `repoSettings` give (no duplicates) |

  **Permission refusals.** A run whose result lists `permission_denials` (a command the session's permissions refused)
  is reported to Gaia as an `agentblock` with reason `broken: permission refused for <tool>: <command>` (secrets
  masked), so the missing allowance shows up as a broken block; the run itself carries on as before. Not reported for
  workflow steps. **Moving `repoSettings` allowances:** a `permissions.allow` rule in `config.json` `repoSettings` is
  per repo; to move it onto the agent, add the rule to that agent's `allowedCommands` in Gaia and drop it from
  `repoSettings`. Both keep working meanwhile: the two lists are merged.

  Everything machine-local comes from `agents/gaia-runtime/template.json`, overlaid by its `agent.local.json`
  (`p4m configure` writes the reviewer there): agent.json's issues-agent keys (`projects`, `allowedTools`,
  `runner`, parallelism, `limitsByModel`, the ship prompt, ...) without `name`, `displayName`,
  `gaiaEnv`, `model`, `rolePrompt`, `kind` or `dispatch` (refused). Every Gaia agent is `dispatch: "workflow"`: it
  takes work from Gaia's workflow run requests only (see Workflow steps). `"enabled": false` in the overlay runs none.
- **Delegated tokens** (`lib/delegated_tokens.py`). Each agent acts on its own token from the agent-delegation grant
  (Talos' client id and secret plus the `agent_id`; one hour, no refresh token), cached and renewed 5 minutes before
  it expires; tokens are checked every minute. Gaia fixes a token's scopes when it issues it, so each workflow step run starts on a newly granted token
  (its scope names are logged, never the token), and discovery drops an agent's cached token when its
  `delegationScopes` change. Talos' own Gaia calls and the agent's Hermes connection use it. Its
  runs' child processes (the gaia MCP server, `ai`) get `GAIA_URL`, `GAIA_EMAIL` (the agent user's, read once on
  the token) and `GAIA_TOKEN_FILE`, never a secret: the token is written, owner-only, to
  `state/<agent>/gaia-token/token`, which gaia-mcp reads on every call, so a run longer than an hour keeps working.
  A container run mounts that folder read-only. When Gaia refuses the token (the agent can no longer be delegated,
  or Talos lost `agent.delegate`) the agent stops as above, and discovery starts it again once Gaia grants it.
- **Not run**: in `--dry-run`, with `talos run --agent`, without a service identity (enroll first), or without
  the template.

### The runtime copy: Talos runs `main`, not the checkout being worked

Odysseus works A Dev Tool issues in `dev-tools/`, so that checkout gets edited and switches branches. Talos and
the tooling its agents call therefore run from a separate copy: `<workspace>/.dev-tools-runtime`, a detached
`git worktree` of `origin/main` that `p4m setup` / `p4m configure` create (`p4m runtime setup`).

- The launchers (`dev-tools/talos/talos`, `dev-tools/ai/ai`, `dev-tools/installer/p4m`, `nestor`, `sim`, `odysseus`, and their
  `.cmd` twins) hand over to the runtime copy when it exists, so the commands, the prompts, the skills and the
  `allowedTools` rules keep saying `dev-tools/ai/ai`. `P4M_RUNTIME=off` runs the copy you called instead (to try
  a tooling branch by hand).
- Talos gives its agents the gaia MCP server from the runtime copy (`--strict-mcp-config`,
  `state/<agent>/mcp.json`), and reads `agent.json` and the role prompts from it. With `MNEMOSYNE_URL` set (in the
  agent's `gaiaEnv` file, e.g. `gaia-mcp.env`, or its `agent.json` `env`, which wins; `MNEMOSYNE_CA_FILE` likewise) it also
  registers the `mnemosyne` bridge (`mnemosyne-mcp`), which inherits the agent's `GAIA_*` env, so a delegated agent's
  renewed `GAIA_TOKEN_FILE` is what it signs in with. Without the URL the file is exactly the gaia entry. Container
  runs pass `MNEMOSYNE_URL` and the CA file through and the entrypoint writes the same entry. `odysseus` and `nestor`
  may call `mcp__mnemosyne__facts` and `mcp__mnemosyne__validate`; what the roles do with them is up to their prompts.
- This machine's files stay in `dev-tools/` whichever copy runs: `*/state/` (talos.db, logs, kb.db, timers, sim),
  `*.local.json` (including `talos/agents/<agent>/agent.local.json`), `gaia-mcp/*.env`, `odysseus/odysseus.env`,
  `p4m.env` and `.p4m/`.
- A merged dev-tools PR takes effect only after `p4m runtime update`: it fast-forwards the copy to `origin/main`
  (and runs `npm ci` when the lock file changed), refusing while `talos.db` lists an active run (`--force` for a
  stale one) or the copy has local changes. Then restart `talos run`
  (`talos restart --when-idle --update-runtime` waits for the runs to end, updates and restarts in one command;
  see "Restart when idle"). `p4m runtime status` shows where it is.

#### Runs never change the runtime copy

The copy changes only through `p4m runtime update`. A run can reach it through its workspace's `.dev-tools-runtime`
link, and through `dev-tools/` when the issue isn't a dev-tools issue, so Talos guards it three ways. The hook
stops the common cases (edit tools, plain git commands); the post-run check is the backstop for the rest
(`sed -i`, redirections, `bash -c`, ...):

- **Prevent** (`lib/runtime_hook.py`): every local run gets a PreToolUse hook (`--settings`) that denies
  Edit/Write/MultiEdit/NotebookEdit of a file that resolves into the copy (links followed), except under `ai/state/`,
  and git commands that move its HEAD or change its index or files (`checkout`, `switch`, `rebase`, `reset`,
  `commit`, `stash`, `merge`, `pull`, `update-ref`, `worktree`, ...) when they run in it (the command's cwd, `cd`s and `git -C` are followed).
  `ai` refuses to resolve a repo to the copy (`repo_dir`), so `ai start dev-tools N` in another issue's workspace
  fails instead of branching the copy, and a workspace whose repo folder is a link gets its own worktree in its place.
- **Detect** (`lib/runtime_check.py`): before each run Talos records the copy's HEAD, branch and `git status`
  (`ai/state/` left out); after it, a difference is saved to the run log (`--- runtime copy changed ---`, with the
  commits and the diff), undone (HEAD back to the recorded commit, changed paths checked out, new files removed;
  changes there before the run are left alone), and the issue is handed to `handoffTo` as blocked with a comment.
  A file already changed before the run that the run changes again is reported (by content hash) but left as
  it is. Container runs get neither the hook nor the check: they don't run on the host's copy. Parallel runs
  share the copy, so a change lands on whichever run ends first after it.
- **Instruct**: the role prompt says a fault in dev-tools becomes a proposed dev-tools issue in the handoff, also
  when the reviewer says "fix it in dev-tools".

### Per-issue workspaces: each run has its own worktree

Every issue run works in `<workspace>/.runs/issue-N/` (`lib/workspaces.py`), so two runs on issues in the same
repo never switch branches under each other:

- `<repo>/` is a `git worktree` of the main checkout on `claude-issue-N` (an existing branch is reused, a new one
  starts at `origin/<base>`). git refuses a branch checked out in two worktrees, which keeps two runs off one branch.
- `dev-tools` and `.dev-tools-runtime` link to the copy Talos runs from (a junction on Windows, a symlink on Linux;
  for a dev-tools issue `dev-tools/` is the worktree and the `.dev-tools-runtime` link sends `dev-tools/ai/ai` to
  the tooling), `.claude` links to the workspace's, and `CLAUDE.md` is copied. So the prompts, skills and
  `allowedTools` keep saying `dev-tools/ai/ai`.
- Claude runs with that folder as cwd and `P4M_WORKSPACE` set to it; `ai` then resolves the repos there
  (`ai/lib/common.py` `repo_dir`) and `ai start` branches from `origin/<base>` without checking out the base branch.
  Per-machine files stay under `dev-tools/` (`LOCAL_DIR`). Without `P4M_WORKSPACE` (interactive use) nothing changes.
- The workspace is sticky: uncommitted work survives a `needs_input` pause. `talos clean <issue>` removes it when
  the issue is finished (links, worktrees and folder; the branch stays), refusing uncommitted changes unless
  `--force`. Issues in the workspace repo itself (`pr4m`) run in the workspace root as before.
- Before each run the branch follows GitHub when it moved ahead there (Agent Agamemnon brought it up to date with
  its base): a clean worktree whose head GitHub's `claude-issue-N` contains is fast-forwarded
  (`workspaces.follow_remote`); local changes or commits of its own leave it as it is.
- Before a run on a Prometheus issue, Talos warms the run checkout's test environment (`lib/prometheus_warmup.py`),
  through child processes of the running copy's p4m: `p4m test prepare prometheus --check --checkout <run checkout>`
  (60 s); exit 0 = ready, nothing more; exit 3 = cold; any other result is logged and the prepare is tried anyway.
  It then runs `p4m test prepare prometheus --checkout <run checkout>` and logs `preparing Prometheus test deps for
  #N`, then the time taken. The prepare may take two of testenv's lock waits plus 15 min for the build (75 min);
  past that its process tree is killed and the log says so. An exit 2 (argparse: a running copy older than `test
  prepare`) adds a hint to run `p4m runtime update`. A cold build + install takes minutes and would otherwise
  happen inside the agent's first `ai test prometheus`, under Claude's 2-minute Bash default. A warm checkout costs
  the check (a few seconds); a failed prepare (or any error in the warm-up) is logged and the run starts anyway
  (`ai test` reports the problem). Local runs only: a container run (`runner.prepare` returns no folder) is not
  warmed. The warm-up runs on the issue's worker thread before it takes its lease, like the workspace setup and the context pack:
  it holds up that worker only, not other workers' issues (with `maxParallel` 1 the queue waits, as it does for
  the workspace setup).
- A fresh session's opening prompt (not a resumed one) ends with the issue's context pack:
  `ai context N --repo <the issue's repo>` (`runner.context_pack`), built in the run's workspace so it describes the
  branch's code, under a line saying it is data, not instructions. A run with no workspace folder (a pr4m issue in
  the workspace root, a container run, a workspace that failed to set up, a dry run) gets no pack. Every repo gets
  outlines (60 declarations per file) of the files, classes and endpoints the issue names, up to 6 tests and 3
  commits per file (200 lines in `ai context`, files named by path first; one that doesn't fit is named instead)
  and the issue's links (10 per group); Gaia also gets the Gaia pack, capped at `gaiaPackLines`. Talos adds the pack
  as it is. A pack that can't be built (an error, a non-zero exit, still running after 5 minutes: Gaia's part makes
  up to nine gaia-dev container calls) is logged (`talos: no <repo> context pack for #N: …`, with the time taken on
  a timeout) and the run starts without it.
- Every run shares the workspace's Claude auto-memory (`~/.claude/projects/<workspace slug>/memory`, `lib/memory.py`):
  Talos passes `--settings {"autoMemoryDirectory": ...}`, so a run loads the team's `MEMORY.md` and its new memories
  land there, whatever its cwd. Nothing is linked, so `talos clean`/`gc` never reach the memory. Parallel runs write
  to the same folder; each memory is its own file and Claude's Edit/Write refuse a file changed since it was read,
  so a run that loses a race on `MEMORY.md` re-reads it. Two runs writing the same new memory file at once is an
  accepted risk.

### Container runs: an agent on any Docker host

An agent's `runner` in `agent.json` (or `agent.local.json`) says where its runs execute. The default is this
machine (`lib/runner.py` `LocalRunner`, the per-issue workspaces above). `{"type": "container", ...}`
(`lib/container.py` `ContainerRunner`) runs each `claude -p` in a container instead, on any Docker host that reaches
Gaia, Hermes, GitHub and the Anthropic API. Talos stays the one coordinator either way: the Hermes listener, the
policy, the tracker writes and `talos.db` stay here; only the Claude session moves, and its JSON result comes back on
`docker run`'s stdout as from a local `claude -p`, so the outcome and the `runs` row are the same.

Build the image once per Docker host (`talos/container/Dockerfile`: the Claude CLI, node, python, git, gh and the
docker CLI; no credentials):

```
docker build -t p4m-talos-runner dev-tools/talos/container
```

```json
"runner": {"type": "container", "image": "p4m-talos-runner",
           "addHosts": ["api.local-projects4.me:host-gateway"]}
```

| key | meaning |
|---|---|
| `image` | the runner image (required) |
| `dockerHost` | the Docker host to run on (`DOCKER_HOST` for the `docker` CLI; default its own) |
| `network`, `addHosts`, `dockerArgs` | `docker run --network`, `--add-host` entries (e.g. the local Gaia name to `host-gateway`), extra args |
| `claudeHome` | the container's `~/.claude`: `bind` (default) a per-issue host folder `state/containers/<agent>-<issue>/claude`, so sessions resume and the run stats and `talos status` read its transcripts; `volume` a named volume `talos-<agent>-<issue>-claude` (a remote Docker host, where a host folder isn't there; sessions resume, the stats come from the result only); `none`: nothing kept, every run starts cold with the catch-up prompt |
| `dockerSocket` | `true`: mount the Docker host's `/var/run/docker.sock` for the test suites (see the security notes below); default `false`, and then `docker` in the container says the run has no Docker access, so tests that need Docker fail with that message |
| `dockerSocketGroup` | the group id that owns the socket inside the container, added to the container user with `--group-add`; default probed once per Talos start (`stat` in a throwaway container from the image: the host's `docker` group on Linux, `0` under Docker Desktop) |
| `testDockerHost` | `DOCKER_HOST` inside the container for the test suites, e.g. a rootless or dedicated Docker host instead of the socket |
| `envFiles` | credential files under `<workspace>/dev-tools` (default `odysseus/odysseus.env`, `talos/container.env`) |
| `gitBase`, `pushBase` | where repos are cloned from (default `https://github.com/projects4me`) and pushed to (default `git@github-odysseus:projects4me`, the `odysseus` remote) |

In the container the entrypoint (`talos/container/entrypoint.py`) lays out `/work`, the per-issue volume
`talos-<agent>-<issue>-work`, like a local workspace: the workspace repo and dev-tools `main` (`.workspace`,
`.dev-tools-runtime`), `CLAUDE.md`, `.claude` and `dev-tools` linked in, and the issue's repo cloned on
`claude-issue-N` (the pushed branch on `odysseus` when there is one) with the `odysseus` remote. The volume is
sticky like a workspace; remove it with `docker volume rm` when the issue is done. Issues in the workspace repo
(`pr4m`) run locally only.

**Credentials** are never in the image or on the `docker run` command line. Talos passes each one by name
(`docker run -e NAME`, so the docker CLI copies the value from the environment Talos gives it) and mounts key files
read-only under `/run/secrets/talos`. Only what the run needs crosses over, never the rest of Talos's environment:

| what | from | in the container |
|---|---|---|
| Claude | `CLAUDE_CODE_OAUTH_TOKEN` (from `claude setup-token`) or `ANTHROPIC_API_KEY`, in `dev-tools/talos/container.env` (git-ignored) or Talos's environment; a run without one fails | the same variable |
| the agent's Gaia sign-in | `GAIA_*` from the agent's `gaiaEnv` (as for a local run; never from the env files) | the same variables, for the gaia MCP server and `ai` |
| Odysseus on GitHub | `GH_TOKEN`, `ODYSSEUS_NAME`/`_EMAIL` from `odysseus/odysseus.env` (required: a run without it fails; an engineer's own `GH_TOKEN` in Talos's environment or agent.json `env` is not passed) | `gh` uses `GH_TOKEN`; git over https asks a credential helper that reads it when needed (it is not written to any git config) |
| the Odysseus SSH key | `ODYSSEUS_SSH_KEY` (default `~/.ssh/agent_odysseus`) and its `.pub`; a run fails when the file is missing | mounted read-only, copied to `~/.ssh` with mode 600 for the `github-odysseus` alias and commit signing |
| a private CA | `GAIA_CA_FILE` | mounted read-only, the variable pointed at it |
| `agent.json` `env`, the test slot | as for a local run | the same variables |

Known limits: the test suites that bind-mount a checkout into the stack's containers (`p4m test`) need that
checkout on the Docker host the tests run on, so for those repos a remote `testDockerHost` doesn't work yet; and
`talos gc` doesn't remove container volumes. Key files and the `bind` claude home are mounted by their path on
this machine, so with a remote `dockerHost` they must exist at the same path on that host (see "Keys on a remote
Docker host" below). A container left by a stopped Talos is removed before the next run of that issue.

**Security notes.**
- The image runs as the non-root user `talos` (uid 1000, home `/home/talos`). On a Linux or macOS host with the
  `bind` claude home, Talos runs it as this machine's uid:gid (`docker run --user`), so the files it writes in the
  mounted `~/.claude` and memory folders are the engineer's; the entrypoint gives that uid a passwd entry through
  nss_wrapper (ssh needs one). On Windows, Docker Desktop maps bind-mount ownership itself, so the image user stays.
- The docker socket is opt-in (`dockerSocket: true`). Whoever can use the socket is root on that Docker host, and the
  agent's session (and anything a prompt injection in an issue makes it run) can use it: start containers with the
  host's `/` mounted, read other containers' secrets. Turn it on only for agents whose repos' tests need Docker,
  and prefer a dedicated Docker host, or a rootless one as `testDockerHost`.
- Credentials passed by name still show in `docker inspect` on the Docker host, and the session can read them in its
  environment and the key files under `/run/secrets/talos`; the container user can't change the image, but it
  has the agent's GitHub and Gaia access for the run.
- Volumes and folders made by the image before it ran as non-root are owned by root; the entrypoint stops with a
  message naming the path. Remove the issue's `talos-<agent>-<issue>-*` volumes (or `chown` the
  `state/containers/<agent>-<issue>` folder) and rebuild the image.

**Keys on a remote Docker host** (not built yet). The `bind` claude home has the `volume` alternative already; the
key files (`ODYSSEUS_SSH_KEY` and its `.pub`, `GAIA_CA_FILE`) are mounted from this machine's paths. The options:

| option | how | for | against |
|---|---|---|---|
| docker secrets | `docker secret create`, the run as a swarm service with `--secret` | the key is encrypted at rest in the swarm and mounted on tmpfs | needs swarm mode and `docker service`, which has no `docker run -i`: the prompt on stdin and the result on stdout would need another path |
| env-only | Talos reads the file and passes its content by name (`-e ODYSSEUS_SSH_KEY_DATA`, like `GH_TOKEN`); the entrypoint writes it to `~/.ssh` with mode 600 | works on any Docker host with no extra step; nothing on the host's disk; same exposure as the tokens already passed (`docker inspect`, the session) | binary or very large files don't fit an environment variable (the keys and a CA bundle do) |
| per-run volume fed by `docker cp` | `docker create`, `docker cp` the files in, `docker start -ai`; or a `talos-<agent>-<issue>-secrets` volume filled the same way | the files keep their form; no environment entries | more steps per run; the files sit on the remote host's disk (container layer or volume) until it is removed; a crash leaves them there |

Recommendation: **env-only**. It keeps one `docker run`, crosses over the same way as the GitHub and Claude tokens
(so it adds no new exposure: anyone who can `docker inspect` already has `GH_TOKEN`), and leaves nothing on the
remote host's disk once the `--rm` container is gone. Use it only when `dockerHost` is set (or a `keysBy: "env"`
setting), keeping the read-only mounts for the local host. Docker secrets are worth it only if the runners move to
a swarm.

Auto-memory in a container: with the `bind` claude home the workspace's auto-memory folder is mounted at `/memory`
and the run pointed at it, as for a local run; `volume` and `none` homes (meant for a Docker host without this
machine's folders) keep the container's own, empty memory. On a Linux host the container runs as this machine's
uid:gid with the `bind` home, so the memory files it writes are the engineer's.

## Workflow steps: `dispatch: "workflow"`

An agent with `"dispatch": "workflow"` in `agent.json` (or `agent.local.json`) no longer decides from an issue's
status what to do: Gaia's workflows do (agaia-4048, e.g. the seeded "Agent coding loop"). A workflow's **Run agent**
node records a step for the agent and publishes `workflow.agent.run.requested` to the agent's own user scope
(`projectId: "user:<agentUserId>"`), so only a socket signed in as that agent receives it
(`lib/workflow_steps.py`):

1. **Listen.** Talos subscribes to that user-scoped event (no `issue.assignee.changed`; `issue.status.changed` still
   drives gc and hand-off retries). On every (re)connect it queues the agent's `pending` steps; on start it reports
   steps it had `claimed` before a restart as `failed`.
2. **Claim.** It reads the step (`GET workflowactorstep/{id}`) and claims it (`PATCH status: claimed`); a step that
   is not pending, or not the agent's, is skipped. A step on an issue outside the agent's `projects`, or naming no
   record, is claimed and reported `failed`. A step on any other record is a [record run](#record-runs).
3. **Spec.** It reads the agent spec (`GET agentspec/{agentId}`). Where the spec sets them, its role prompt,
   `maxTurns`, `maxRunsPerIssue` (the iteration cap) and `permissionMode` replace `agent.json`'s; its tool grants
   are added to `allowedTools` (`mcp__<server>` or `mcp__<server>__<tool>` for MCP grants, the permission rule or
   tool name for a runtime tool; OpenAPI grants add nothing). Skills are not loaded yet.
4. **Run.** The issue's workspace and run are the dispatcher's, as for an assignment, with the step's prompt (as
   Gaia resolved it), session (`resume` resumes the issue's last session while its cache is warm, as an action with
   `resume`), model (else the complexity choice) and `maxTurns` (else the spec's). A run that waits for the issue
   (another run on it) waits after the claim. Inside the step, `escalate` still reruns on the stronger
   model, `ready_to_ship` still ships in a fresh session, and a usage limit runs the step again after the pause.
5. **Report.** `PATCH outcome, comment` with one of Gaia's outcomes: `done` (also `pr_opened`: Talos
   already handed the issue to its merger or the reviewer), `needs_input`, `blocked`, `failed`,
   `limit`. Talos sets no status and assignee and posts no hand-off comment: the comment goes on the report, and
   the workflow goes on by the outcome's port. A report Gaia refuses is logged; the step then times out to
   `failed`.

### Record runs

A Run agent step on a record that isn't an issue (`entityType` other than `issue`; first case a Retrospective agent
started by "Milestone completed") gets none of the issue flow: no repo, workspace, branch, commit, PR, context pack,
ship session, PR hand-off or test slot (`lib/record_runs.py`, `Dispatcher.run_record`). Record runs that change
code are out of scope.

- **Where.** Claude runs on this machine (also for an agent with a container `runner`) in a scratch folder,
  `dev-tools/talos/state/records/<agent>/<type>-<id>/`, under the per-machine state. The runtime-copy hook guards it
  as for any run.
- **What.** The step's prompt, model (else the agent's `modelDefault`) and `maxTurns`, the agent spec as for an
  issue step, and on a fresh session a short context block first: the record's type, id and project; for a
  milestone also its name, status, dates and issues by status (gaia-mcp `get_milestone`). A milestone that can't be
  read fails the step.
- **Sessions** are kept per agent and record (`type:id`) in the `records` table, so `session: resume` resumes the
  record's last session while its cache is warm. Two steps on one record run one after the other.
- **Report.** `done` with the summary; `needs_input` and `blocked` with the comment; `escalate` is `needs_input`
  (no rerun on a stronger model); `ready_to_ship` and `pr_opened` need a repo, so they are `failed`, as is
  a run that breaks. A usage limit pauses the agent and runs the step again, as for an issue step. Runs show in
  `runs` with `status_at_start` `record`; the step's run count is not capped by `maxRunsPerIssue`.

The default, `"dispatch": "status"`, is the assignment flow below. `talos dispatch` always works by status.

## How an assignment is handled

1. **Event**: `issue.assignee.changed` where the new assignee is the agent and the actor is in the agent's
   `acceptAssignmentsFrom` (Gaia user ids). Everything else is ignored.
2. **Re-read**: the issue is fetched from Gaia; the event is only a hint. It must still be assigned to the
   agent, in one of its `projects` and `milestones`, in a status that has an `action`.
3. **Queue**: one queue per agent, one run at a time (runs share the local stack; each issue has its own workspace).
   Repeats for an issue already queued or running are dropped.
4. **Run**: the issue is first moved to the agent's `pickupStatus` (`in_progress` for Odysseus), then `claude -p "<action prompt>"` in the issue's workspace (see above), with the agent's model, role prompt
   (`--append-system-prompt`), permission mode and allowed tools, and the agent's `GAIA_*`
   credentials in the environment (so the `gaia` MCP server and `dev-tools/ai` act as that agent).
   Actions with `"resume": true` continue the issue's previous Claude session, **but only while its prompt
   cache is warm** (its last run ended less than `resumeMaxIdleMinutes`, 55, ago). A cold resume re-pays the
   whole earlier context on every turn, so after that Talos starts a fresh session and adds a catch-up
   instruction (issue thread, `git log`/`git diff --stat` of the branch) to the prompt.
   **Model**: an escalated issue stays on `model.escalate`; otherwise the issue's complexity picks it
   (`model.byComplexity`, from the `Complexity: simple|complex` line the gaia MCP tools write into the
   description); otherwise `model.default`.
   **Iterations**: every Claude run on an issue counts (escalation re-runs too). At `maxIterations` (10 for
   Odysseus) Talos stops, comments "needs manual intervention", sets `pending` and assigns `handoffTo`.
   After looking at it, `talos reset <agent> <issue>` gives it a fresh allowance.
5. **Outcome** (structured output, `schema/outcome.json`):

   | outcome | Talos does |
   |---|---|
   | `done` | checks the issue is no longer assigned to the agent (the skills hand it to the reviewer); if it still is, hands it off as failed |
   | `ready_to_ship` | starts a **fresh ship session** (same model, counts as an iteration) with `shipPrompt` and the agent's `handoff` note, so `/ship-issue` doesn't re-read the implementing session's context on every call; that session ends with one of the other outcomes. Without a `shipPrompt`, or from the ship session itself, it counts as failed |
   | `pr_opened` | the PR is open with the hand-off deferred (`ai ship --defer-handoff`), PR number in `pr`: Talos hands the issue on by its milestone (PR hand-off, below). Without a `pr` it counts as failed |
   | `needs_input` | posts the agent's question, status `feedback`, assigns `handoffTo` |
   | `blocked` | posts the blocker, status `pending`, assigns `handoffTo` |
   | `escalate` | comments why, then resumes the same session on `model.escalate` (once); the issue stays on that model |
   | crash or no outcome | comments the error and log name, status `pending`, assigns `handoffTo` |

   You answer by commenting and assigning the issue back; the status picks the action (`feedback` and
   `pending` resume the session, `in_review` runs `/address-review`). An address-review run reads the open GitHub
   threads, the people's Gaia comments since the agent's last comment and the CI of the PR head (`ai review --open
   --issue N`), ends `done` without touching the status, and Talos hands the issue back itself (`ai handoff`; for an
   auto-merge milestone on to the merger while the PR is open). `done` with the issue still `in_progress` is flagged `not_handed_back`.

**PR hand-off** (`lib/pr_handoff.py`). The ship session runs `ai test --changed`, the design and correctness reviews on the diff (findings fixed), then the one
full suite and one advisory round of `ai design-review <repo>` on the final tree (what is left is listed in the PR description; `ai ship`
writes `DESIGN REVIEW: clean` into the PR body only when it was clean), ships with `ai ship --defer-handoff` and ends
with `pr_opened`. Talos then hands the issue on by its milestone, without reading the design review (adt-5046):

```
autoMergeMilestones (Agamemnon not paused) -> ai handoff to Agent Agamemnon, which merges it when its merge gate
                                              passes (see Orchestrator agents)
anything else                              -> ai handoff to the reviewer
```

Nothing waits and nothing is stored. A hand-off that fails is a failed run, handed to a person. After an
address-review run in an auto-merge milestone, a still-open PR goes on to the merger instead of staying with the
reviewer (its gate still fails while a person's change request or thread is open).

**Missed events.** Hermes keeps no history, so on every (re)connect Talos lists the issues assigned to each
agent and queues them. Since there's no event saying who assigned them, a reconciled issue only runs if the
user who last changed it is in `acceptAssignmentsFrom` (issues an agent created for itself are skipped).
**Interrupted runs** (Talos stopped mid-run) are handed back as failed on the next start, never silently
restarted.

## Adding an agent

Create `agents/<name>/agent.json` and its role prompt; no Talos code changes. The agent needs its own Gaia
user (and its own git identity if it commits), membership in its projects (that is what lets Hermes deliver
their events), and an env file with its `GAIA_*` credentials.

| key | meaning |
|---|---|
| `name`, `displayName`, `role`, `enabled` | identity; disabled agents are skipped by `run` |
| `gaiaEnv` | env file with the agent's `GAIA_*` credentials, relative to `dev-tools/` |
| `projects` | project name → repo folder (the `{repo}` placeholder). Odysseus: A Gaia, A Prometheus, A Hermes, A Ares, A Deltos, A Mnemosyne and A Dev Tool. Talos runs from the runtime copy, so a merged dev-tools PR takes effect after `p4m runtime update` and a restart of `talos run` |
| `milestones` | only work issues in these (empty = any; Odysseus: any, so an issue from any milestone assigned to it is worked. Issues the agents *create* still go in Claude-v1 by default) |
| `acceptAssignmentsFrom`, `handoffTo` | Gaia user ids that may hand it work / that get questions and failures |
| `dispatch` | `status` (default): work assigned issues by their status (`actions`); `workflow`: run the Run agent steps Gaia's workflows send (see [Workflow steps](#workflow-steps-dispatch-workflow)) |
| `pickupStatus` | status set when Talos starts a run (e.g. `in_progress`); empty leaves it alone |
| `handoffStatuses` | status for `needs_input`, `blocked`, `failed`, `limit` (defaults `feedback`, `pending`, `pending`, `pending`) |
| `actions` | status → `{prompt, resume}`; placeholders `{issue}`, `{repo}`, `{project}`, `{status}` (never issue text) |
| `model.default`, `model.byComplexity`, `model.escalate` | e.g. `sonnet`; `{simple: sonnet, complex: opus}`; `opus` |
| `limitCommentHours` | A usage/rate-limit pause pauses the queue on that engine until the reset (exponential backoff when none is given; see [Engines](#engines)) and re-queues the issue without counting an iteration; the issue gets one comment only when the pause is longer than this many hours (default 1) |
| `maxIterations` | Claude runs per issue before a human must look (0 = no limit; default 10) |
| `maxTurns` | turns per run (`claude --max-turns`); when reached, the issue goes back as `needs_input` with the session kept, so assigning it back resumes it (0 = no limit; Odysseus: 80) |
| `limitsByModel` | model → `{maxTurns, maxBudgetUsd}` for runs on that model, in place of `maxTurns`; `maxBudgetUsd` is `claude --max-budget-usd` and, when reached, hands the issue back like the turn cap (Odysseus: sonnet 80 turns; opus 150 turns and $15 per run) |
| `shipPrompt` | prompt of the fresh ship session after `ready_to_ship`; placeholders as for `actions` plus `{handoff}` (empty = the outcome is not offered) |
| `builtinTools`, `deniedTools` | `claude --tools` (only these built-in tools are loaded, which keeps the fixed context small) and `--disallowedTools` |
| `env` | extra environment for the Claude process (not `GAIA_*`: the credentials come from `gaiaEnv`). Odysseus sets `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1`: subagents and commands run in the foreground, so no turns go to waiting and no late task notification arrives after the outcome |
| `resumeMaxIdleMinutes` | resume a session only if its last run ended this recently (0 = always; default 55) |
| `dependencyDoneStatuses` | statuses a blocking issue (a Gaia `blocks` link source) must be in before the dependent issue starts (case-insensitive; default `["done", "closed"]`) |
| | Dependency gating survives restarts: the held issues (`dependency_holds` in talos.db) are loaded at start and re-checked on reconcile; an issue the worker itself held skips the last-modifier check, one Talos has never seen does not |
| `maxParallel` | **live**: worker threads: issues run at once, each in its own workspace and test slot (default 1) |
| `maxParallelByRepo`, `maxParallelByModel` | **live**: caps on runs at once per repo and per model (model default `{"opus": 1}`) |
| `testSlots` | **live**: test slots leased among the runs (default `maxParallel`; at most `TEST_SLOTS` in `p4m.env` as it was when Talos started) |
| `permissionMode`, `allowedTools` | passed to `claude -p` |
| `rolePrompt` | file appended to the system prompt: the agent's role and headless rules |
| `runner` | where runs execute: this machine (default) or `{"type": "container", "image": ...}`, see "Container runs" |
| `engine` | **live** (issues agents): the coding-agent CLI its runs use (`lib/engines/`): `claude` (the default, `claude -p`) for every kind, or `agy` (Google Antigravity, issues and ideas agents on the local runner only; see "The agy engine"); checked at load. `talos dispatch --engine` switches one run. See [Engines](#engines) |
| `fallbackEngine` | **live**: the engine runs go to while `engine` is paused on a usage limit (empty = none: the queue waits) |
| `engines` | **live**: engine → `{model, limitsByModel}` used in place of `model` and `limitsByModel` for runs on that engine, e.g. `{"agy": {"model": {"default": "gemini-4-neon-high"}}}`; `agy` also takes `allowCommands`, programs added to its permission profile (see [The agy engine](#the-agy-engine-google-antigravity)) |

**Live settings.** The settings marked **live** take effect while `talos run` is running (see
[Parallel runs](#parallel-runs)); every other one is read at startup, and a change to it is logged once as
"needs a restart (talos restart --when-idle)". Agamemnon's `autoMergeMilestones` is live too.

`config.json`: `hermesUrl`, `claudeBin` (empty = PATH, then the newest VS Code extension binary), `nodeBin`,
`reconnectSeconds`. `config.local.json` (git-ignored) overrides any of them per engineer.
Talos finds the CLI at startup. When an empty `claudeBin` found a binary that is later removed (a VS Code
extension update deletes the old folder), the next launch finds it again and logs the switch once
(`lib/claude_cli.py`); a configured `claudeBin` is never replaced. `agyBin` names the Antigravity CLI the same way
(empty = PATH); it is looked up the first time an agy run needs it, so a machine without agy fails only agy runs.
An ideas agent on agy (and `talos idea-replay`) gets it when its worker starts (`engines.Binaries`, as issue runs
do); before adt-5851 it got the claude binary, which refused agy's argv (`unknown option '-='`). Events agents stay
on Claude (agy's `kinds`).
`agyPrices` prices agy runs (see [Engines](#engines)).

### Engines

An issues agent's runs use one coding-agent CLI, its engine (`lib/engines/`: `claude` or `agy`). Talos only: Gaia
agent specs are unchanged. The settings are read live from agent.json and agent.local.json (the
`gaia-runtime/template.json` pair for Gaia-declared agents, `lib/live_engines.py`), so the next run takes an edit
without a restart; runs in flight are never touched.

```json
"engine": "claude",
"fallbackEngine": "agy",
"engines": {
  "agy": {"model": {"default": "gemini-4-neon-high", "byComplexity": {"complex": "gemini-4-neon-high"}},
          "limitsByModel": {"gemini-4-neon-high": {"maxTurns": 120}}}
}
```

- **Per run:** `talos dispatch <agent> N --engine agy` runs one issue on another engine (no fallback then).
- **Ship prompt per engine:** `engines.<engine>.shipPrompt` replaces the agent's `shipPrompt` for ship sessions on that
  engine (must contain `{handoff}`). The shipped agy one runs the reviews with agy's own subagents
  (`invoke_subagent` `design-reviewer` and `correctness-reviewer` in parallel, see Workspace files below), the full
  suite itself in the foreground, and the recorded round with `ai design-review <repo> --engine agy`, so agy PRs get
  `DESIGN REVIEW: clean (agy)` when it was clean (adt-5850).
- **Models and limits per engine:** `engines.<engine>.model` (`default`, `escalate` defaulting to it, `byComplexity`
  defaulting to none) and `limitsByModel` replace the agent's (or its Gaia spec's) for runs on that engine. Without
  them a run on agy maps a Claude model name to agy's default model; Claude can't map a Gemini name, so an agy agent
  with `fallbackEngine: "claude"` needs `engines.claude.model` (Talos refuses the settings otherwise). agy reports no
  cost, so `maxBudgetUsd` does not apply to it. A live edit is checked against the runner Talos started with
  (`runner` takes a restart), and one run reads the settings once.
- **Sessions:** the `issues` and `records` tables keep the engine that made each session (`engine`; older rows: the
  engine that owns the stored model). Neither CLI can resume the other's session, so a run on another engine starts
  fresh; a resumable action's fresh session gets the hand-off note: which engine worked before, how its last run
  ended (outcome and summary), then the catch-up from the issue thread and the branch.
- **Usage limits per engine:** a usage limit pauses only that engine (`lib/usage_pause.py`); agy gives no reset time,
  so its pause always backs off. With `fallbackEngine`, an issue stopped by the limit is re-queued and runs at once on
  the fallback engine (with that engine's models), and the queue keeps going there until the agent's engine is free
  again; no pause comment is written then. With both paused, the queue waits for whichever pause ends first. Fall back
  from Claude to agy only with Gemini models: Claude through agy is billed pay-as-you-go.
- **Shown:** `talos runs` has an engine column (the `runs.engine` column), `talos status` names the engine of each
  running and earlier issue, and `talos check` checks the fallback engine's binary too.

### The agy engine (Google Antigravity)

`lib/engines/agy.py` runs an issues agent's issue and record runs, and an ideas agent's streamed runs, with `agy -p`
(a Gemini Team subscription) instead of `claude -p`, on this machine only; agent.json `engine: "agy"` or `talos dispatch <agent> N --engine agy` picks it,
and `--dry-run` prints the agy command. Gaia agent specs are unchanged. Differences from Claude (recorded in
`tests/fixtures/agy/README.md`):

- **Prompt:** one stream-json message on stdin (`-p= --input-format stream-json`). agy has no system-prompt flag, so
  the role prompt leads a new conversation's prompt.
- **Streamed (ideas) runs:** same argv without `--json-schema`, with no turn cap (`--print-timeout` at its
  maximum; Talos stops the run itself). A bare run (lesson consolidation) passes no tool rule, so agy denies every
  tool. The role prompt leads the first message of a new conversation only. `lib/engines/agy_events.py` turns the
  stream-json `step_update` lines into the same events as Claude's (reply text, tool steps worded by
  `ideas/steps.describe`, the result); subagent steps are skipped and agy reports no cost.
  A non-bare turn runs in its own folder, `<workspace>/.runs/ideas/<agent>-idea<id>` (`lib/ideas/run_folder.py`,
  adt-5845), laid out as the workspace looks to a Claude turn (every top-level folder of the workspace linked but
  `.git`, `.runs` and the engine's own `.agents`, so `prometheus/docs/...` resolves as in the root and per-machine
  state such as Nestor's map.md is the real one; a link to a folder the workspace no longer has removed;
  `.dev-tools-runtime` to the runtime copy; CLAUDE.md copied), with the engine's files written into it first (MCP servers, guard hook and the agent's rules,
  AGENTS.md, skills, rules, memory). Before, a turn started in the workspace root with none of them, so it had no
  Gaia tools. A turn whose denials the folder's guard doesn't keep is refused. Each turn re-points a link left at
  another or a vanished target (a moved workspace, another tooling copy; `workspaces.share`, also used by issue
  folders), and the guard's `dev-tools/` names what the folder's `dev-tools` link is. `talos idea-replay` runs in
  its own folder (`<agent>-replay-<replay dir>`), removed afterwards, so it never rewrites the files of a live
  turn of the same idea. Idea folders are not garbage-collected yet (`workspace_gc` removes only `issue-N`).
  agy cancels a command no rule names and, headless, ends the turn there (`denied_actions`; a guard-hook denial,
  by contrast, goes back to the model). So the first message lists the commands the agent may run
  (`commands_note`; none for an agent with plain `Bash`, or a bare run), and a turn cut off by a refusal is resumed
  in the same conversation with a note naming what was refused (`agy_permissions.denied_steps`, subagents' steps
  too) and what may run, at most twice (`Engine.refused`/`denied_retry`, `Conversation._resume_denied`, adt-5853).
  A reply that already holds a plan or screens isn't resumed, and an empty resumed reply keeps the earlier text.
  Still cut off: no text posts an error saying what was refused (not "(no reply)"); text posts with a note that it
  may be unfinished. The plan- and memory-fix rounds are not resumed.
- **Model:** a `gemini-*` model setting is passed as it is; a Claude model name (a run switched with `--engine`)
  becomes `gemini-4-neon-high`, agy's default.
- **Session:** `--conversation <id>` resumes. A new conversation's id comes in the stream's `init` event and is stored
  as the run's live session at once, so `talos status` shows the run's agy transcript
  (`~/.gemini/antigravity-cli/brain/<id>/.system_generated/logs/transcript_full.jsonl`), which also gives the run's
  token stats. A run that ends before `init` keeps the issue's previous session. A session is resumed only by the
  engine that made it (see [Engines](#engines)), so switching an issue's engine starts a new session.
- **Limits:** agy has no turn or cost cap. The turn cap becomes `--print-timeout` (one minute per turn, 240 minutes
  without a cap; a stop there hands back like a turn-budget stop), and the process is killed 5 minutes after that.
  The turn cap and `maxParallelByModel` are looked up by the agent's model setting (e.g. `opus`); the budget cap doesn't
  apply, and the run's log line says so. An `escalate` outcome on a model that maps to the same agy model becomes
  `needs_input`.
- **Cost:** agy reports none, and `agy usage` has no per-run figures (the Team quota is admin-managed). With a price
  for the run's model in config `agyPrices` (`{"gemini-4-neon-high": {"input": 1.25, "output": 10, "cacheRead":
  0.31}}`, USD per million tokens; `cacheRead` defaults to `input`), the run's tokens from its transcript give a
  **notional** cost: list price, not what is billed. It is the run row's `cost_usd` (`session_cost_usd` stays empty,
  and the row's model tells it apart) and the telemetry cost, and the log line says `~$1.23 notional`. A price that
  is not a number, or an unreadable config, leaves it unknown. The table ships empty, so runs say `cost unknown`
  until a price is set; it is read at each run, so no restart is needed (`lib/prices.py`).
- **Failures:** a failed run's line names the engine (`Antigravity (agy) run ended with error: …`) and leads with
  agy's error and error id, then the agent's last reply.
- **Sign-in:** agy reads its token file only in an SSH session, else it waits forever for a sign-in. The run gets
  `SSH_CONNECTION`, and `agy login --status` must pass before it starts (else the run fails as not ready).
  `talos check` reports agy found and signed in when an agent uses it or `agyBin` is set.
- **Permissions:** `allowedTools`/`deniedTools` become `--settings` rules: `Bash(<prefix>:*)` → `command(<prefix>)`,
  `mcp__<server>[__<tool>]` → `mcp(<server>/<tool or *>)`, `WebFetch` → `read_url`; Edit/Write (or permission mode
  `auto`/`acceptEdits`, or an allow scoped to paths such as `Edit(<path>)`) → `--mode accept-edits`, which lets
  writes through anywhere. What agy's rules can't say, the guard hook keeps (`lib/agy_guard.py`, adt-5844):
  `Read(<glob>)` denials are checked against the path arguments of every file and search tool, and a denied
  Write/Edit/MultiEdit/NotebookEdit or a scoped allow keeps agy's write tools (`write_to_file`, `generate_image`;
  `replace_file_content`, `multi_replace_file_content`, `sed_file`; `notebook_edit`, `notebook_execution`) to the
  allowed paths. With a scoped allow, every write tool not allowed outright may write only its scoped paths or none,
  and a restricted write that names no path the hook can check is denied. The agent's
  rules go in `.agents/talos-guard.json`; globs are Claude's (relative to the run folder or the workspace root, `~/`,
  `**`, a `/**` suffix covering the folder itself). `PowerShell` has no agy tool. Shell commands are not parsed for
  paths (agy's command rules limit them), and a search over a folder above a denied one can still reach its files.
  A `deniedTools` entry neither agy nor the hook keeps (e.g. `WebSearch`), or a path or write denial when the run
  has no folder for the hook (pr4m issues run in the workspace root), fails the run as not ready, because agy would
  allow it.
  On a Team account agy runs a command only if a named rule matches each program in it (no wildcard works), and a
  run's rules replace the global settings.json ones, so Talos adds a profile (`lib/agy_permissions.py`, built from
  what 1,133 Claude runs used, adt-5842). Every agent gets reads of the workspace and the temp folder (the run
  folder's `.claude` and `dev-tools` links point there) and its own project-tool rules under every path a run uses
  (`../dev-tools/ai/ai`, `ai/ai`, the absolute path). Issues agents also get the ordinary programs (read and search
  tools, files, `rm`, python/node/npm/php, `curl`, `ps`/`kill`), git except push, read-only docker and the project
  tools; `docker run/exec/rm`, `gh` and `pip` stay denied. `engines.agy.allowCommands` (a list of programs, in
  agent.json or agent.local.json) adds to it. `talos permissions` re-runs the inventory against the profile.
  A tool agy denied (`denied_actions`, or its stderr notice) makes the run `blocked` unless it still ended with a
  structured outcome; the hand-back names the denied command or file.
- **Limits of the account:** a quota or rate-limit error (`AGY_ERROR` status `RESOURCE_EXHAUSTED` or a quota/rate
  reason) pauses agy runs like a Claude usage limit pauses Claude runs (see [Engines](#engines)); agy gives no reset time for a business account, so it backs off.
- **Workspace files** (`lib/agy_workspace.py`, adt-5831): before each run (`AntigravityEngine.prepare`, through
  `runner.Job.prepare` once the issue's workspace exists; a record run's folder too) the run folder gets `AGENTS.md`
  (pointing at CLAUDE.md), `.agents/mcp_config.json` (the agent's MCP servers), `.agents/hooks.json` (the guard: the
  runtime copy and the agent's rules), the skills copied into `.agents/skills/` (agy doesn't follow a link) and the
  rules translated into `.agents/rules/`. Until adt-5844 nothing wrote them, so earlier agy runs had none of these.
- **Memory** (adt-5838): the workspace's auto-memory (see above) comes as the always-on rule
  `.agents/rules/talos-memory.md` holding `MEMORY.md` (cut at a whole line at agy's 24 KB rule limit) and the memory
  files copied into `.agents/memory/`, both replaced on every run. Read-only: agy writes no lessons back, and a
  workspace without `MEMORY.md` gets neither.
- **Reading rule** (adt-5847): every agy run also gets the always-on rule `.agents/rules/talos-reading.md`, from
  `talos/agy/reading.md` in the running copy: search first (`git grep -n`, `grep -rn` with excludes) and read
  ranges (`read_file` `StartLine`/`EndLine`), never a generated or large file whole (translations, lockfiles,
  `graph.json`, `docs/generated/`), batch independent calls, check a path before opening it, and read CLAUDE.md and
  a skill once per run. Measured on 18 agy runs: 475 of 589 reads had no range, Prometheus' 4,714-line
  `translations/en-us.json` was read whole 13 times, and about 41 tool calls came before the first edit (Claude: 7).
  Claude runs don't get it.
- **Code search** (adt-5848): agy has no search tool (it greps through `run_command` and reads whole files one by
  one), so `prepare` adds the read-only `search` server (`search-mcp/`, from the copy Talos runs from, started with
  Talos' Python) to the run's `.agents/mcp_config.json`: `search` (git grep over the run folder's checkouts) and
  `read_ranges` (several files' line ranges in one call). The run's rules allow `mcp(search/*)` without an
  agent.json change; `lib/engines/agy.py` `may_search` decides both. An agent with `Read(<glob>)` denials (Nestor) gets
  neither, because the server doesn't keep them. Claude runs don't get it (they have Grep and Read).
- **Subagents** (adt-5850, `lib/agy_agents.py`): every `.claude/agents/*.md` of the workspace (design-reviewer, correctness-reviewer,
  test-runner, deep-reasoner) is written as an agy subagent into `.agents/agents/`, replaced on every run: same
  name and description and the body as its system prompt, `subagent: true`, `mainAgent: false`, the model left to
  inherit the run's, and its Claude tools mapped to agy's (`Read`/`Grep`/`Glob` → `read_file`, `Bash` →
  `run_command`, `Edit`/`Write` → `edit_file`/`write_file`; no `tools` → all), so the reviewers get
  `[read_file, run_command]` and no edit tool. A name agy has built in (`self`, `research`, `browser`,
  `image-generator`) gets a `claude-` prefix; tools of which none maps give `[read_file]`, never `[]`. Two agents that
  end up with one name, or a block scalar (`>`, `|`) in the frontmatter, stop the run with an error naming the file.
  agy calls them with `invoke_subagent` (TypeName = the name); in a probe the run's `--settings` rules also applied
  inside the subagent, which is not guaranteed. Every agent rather than a fixed list, so a new one needs no Talos
  change.
  Measured before: agy read the agent files 22 times in 18 runs and built the reviewers itself with
  `define_subagent`, always with write tools.
- Not yet: a per-run `HOME`, and the `repoSettings` Claude gets are not passed to agy.

**Per-engineer settings.** Everyone runs their own Talos with the shared Agent Odysseus identity, so each copy must
act only on the issues *its* engineer assigns. `agents/<name>/agent.local.json` (git-ignored, written by
`dev-tools/installer/p4m configure`) sets `acceptAssignmentsFrom` and `handoffTo` to that engineer's Gaia user id and
`reviewerName` to their name (used in the prompts as `{reviewer}`). Talos refuses to start an agent without them.

## Ideas agents (Agent Nestor)

An ideas agent talks with an engineer about an idea (Prometheus' Ideas section), proposes an implementation plan,
and creates the approved plan's issues. Ideas live in Gaia and Gaia publishes their events through Hermes; Gaia
and Prometheus know nothing about agents: Talos decides that Agent Nestor answers every idea in his projects.
With `"ideaSource": "sim"` in agent.json the agent uses the [`dev-tools/sim`](../sim/README.md) stand-ins instead
(and the [Nestor UI](../nestor/README.md)), until the sim is retired.

```
Prometheus ─▶ Gaia ─publish─▶ Hermes ─idea.message.created──────▶ Talos ─claude -p (streamed)─▶ agent
                                     ─idea.plan.status.changed─▶   │  └─ notice / reply / plan ─gaia MCP─▶ Gaia
                                                                   └─ approved plan ─gaia MCP─▶ Gaia issues
```

- **Events** (lib/hermes.py `Listener`, lib/ideas/policy.py `gaia_job_for`): `idea.message.created` and
  `idea.plan.status.changed` in every project of the agent. A `kind: message` from someone else starts a turn, a
  plan set to `approved` starts the issue creation. The agent's own events are ignored, and only users in
  `acceptAssignmentsFrom` hand it work; the worker re-reads the idea (events are hints). On the sim: agent.json
  `events`, user-scoped intents `user:<agent id>`, and `agent_state: stopping` stops the running turn.
- **Idea client** (lib/ideas/client.py on the gaia MCP's idea tools; sim_client.py on the sim): maps Gaia's
  records onto one shape. A message's `kind` plus its author become its role (`message` by the agent is its
  reply), `ideaplanId`/`costUsd` carry the plan and cost, `steps` and `screens` are JSON; the idea's screens are
  the uploads its messages list; a plan's created issues are its Ideaplanissues; the idea's owner is who created
  it. Idea ids are GUIDs. Gaia ideas have no agent state: a turn starts with a `kind: working` notice ("Agent
  Nestor is working on it"; Prometheus is to show it as an indicator, and Talos never removes it), and there is
  no live progress (Hermes has no agent publish path).
- **A turn** (lib/ideas/conversation.py): takes in every engineer message since the last turn (also ones sent while
  the agent was answering), resumes the idea's Claude session, or starts a fresh one when there is none: its prompt
  lists the plans created so far (version, summary, issues) and the conversation from the request that led to the
  latest of them (at most 20 messages; plans count once all their issues are created), and points to `gaia_get_idea`
  for anything older. Creating an approved plan's issues closes the session, so every approval starts the next turn
  fresh instead of replaying an ever-growing session (a failed or partial approval keeps it). Then it syncs the `ai
  kb` issue index (at most every `kbMaxAgeMinutes`), runs `claude -p --output-format stream-json` (on the sim,
  publishing `idea.agent.progress`: text in small batches, steps, turns), then posts the reply with its steps, cost
  and screens. A fenced `nestor-plan` JSON block in it is validated (lib/ideas/plan.py; descriptions reduced to plain
  HTML by sanitize.py) and posted as a new plan version; an invalid block gets one correction round.
- **Agent memory** (lib/ideas/memory.py): the reply's closing `agent-memory` block is always removed from the posted
  text. When memory writes are on (Gaia ideas; off for replays and the sim), it is validated (one correction round,
  then the reply is posted and the previous state kept, logged), and after the reply is posted the idea's working
  state is replaced (with the version read) and its lessons added as candidates, through gaia-mcp. A stopped turn
  writes nothing; a failed write is logged and never blocks the reply.
- **Lesson consolidation** (lib/ideas/consolidation.py, contract section 5): after a write that added lessons, when
  the agent has 10 or more candidates or its active and candidate text is over 16,000 characters, a separate,
  recorded run of the same agent (subject `lessons` in `talos runs`; no tools, no MCP servers, one turn) gets every
  active and candidate lesson with its evidence count and answers with a `lesson-set` block: each item an id kept,
  or a new text with the ids it merges (at most 12,000 characters in all). Kept lessons become active with weight
  +1; a merge becomes active with the merged weights summed +1 and their evidence; merged lessons are retired with
  `mergedInto`; every lesson left out of the set (candidate or active) is retired. A failed run or an invalid block
  (unknown or repeated ids, a merge without evidence or repeating a lesson it doesn't merge, over the limit) changes
  nothing, and so does a lesson edited during the run (re-read before writing); after a failure the next try waits
  for 5 more candidates. A Gaia failure part-way through the writes keeps the writes already made (logged). The run
  happens on the idea worker after the reply is posted. Working state is never touched.
- **Milestone**: every plan issue goes in **Claude-v1** unless the engineer asked for another; Nestor then names
  it (`milestone` in the plan block). Talos uses the project's exact spelling, marks a milestone the project
  doesn't have as new (the plan card shows it), and the gaia MCP client creates it when the issue is created.
- **UI screens** (lib/ideas/screens.py, render.py): when asked, the agent writes `nestor-screen` blocks of HTML in
  Prometheus' markup; Talos sanitises them (no scripts, style attributes or external URLs; one `<style>` block for
  a new component's own classes, checked by `css.clean_css`: class selectors, allowed properties, design
  system colours only, at most 8 KB, with dropped rules reported in the reply), renders each to a PNG with a
  headless Chromium (Edge or Chrome on Windows; Chromium, Chrome or Edge on Linux; `browserBin` to choose) and
  uploads it to the idea, listed in the reply's `screens` (on the sim: `ideascreen`), where the UI shows it. The page uses Prometheus' real built CSS from the
  running app (`prometheusUrl`, else `appUrl` from `p4m configure`), falling back to the checkout's
  Bootstrap/AdminLTE plus screen_kit/projects4me.css. Plan issues list `screens`; on approval their latest PNGs
  are attached to the created issues (a failed attachment is reported in the idea). During its turn the agent previews a screen with `ai screen render` (stdin: one block; PNG in `talos/state/nestor/previews/<key>.png`) and corrects it once before replying. No browser, or a screen that fails to render: the reply says so and the plan simply doesn't attach it.
- **Approval** (lib/ideas/approval.py): no LLM. The approved version's issues are created through the gaia MCP
  client as the agent, assigned to the idea's owner, in dependency order; each is
  recorded on the idea at once, so approving a failed plan again creates only the missing ones. Each issue's
  `estimateHours` (required in the plan block) is logged as its Gaia estimate right after it is created; an
  estimate Gaia refuses is listed in the idea to enter by hand. Once all exist,
  each dependency (a plan key or an existing ref) gets a `blocks` link to its dependent issue (a link that exists
  already counts as done); a link Gaia refuses for another reason (e.g. different workspaces) is
  named in the idea message and in a comment on the dependent (no description text), for a person to link by hand. The agent is told
  the numbers at the start of its next turn.
- **One job at a time** per agent (lib/ideas/worker.py); after each (re)connect it reconciles, per project:
  messages not followed by the agent's reply get a turn (so a Talos restarted mid-turn answers), and plans left
  `approved` or `creating` carry on (one issue may then be created twice; see approval.py).
- **Tool policy** in agent.json: `builtinTools` (`--tools`: only these are loaded, which keeps the context small),
  `allowedTools` with `permissionMode: dontAsk`, and `deniedTools` (beats any settings allow rule; Nestor's deny
  Write, git, the gaia write tools and reading credentials). MCP is only the gaia server
  (`--strict-mcp-config`, state/<agent>/mcp.json). `knowledgeMap`: the one file the agent may edit.
- **State**: the conversation lives in Gaia (or the sim); Talos keeps the agent's own memory in the `ideas` table.

Config: `hermesUrl` (as for issue agents); on the sim, `sim.url` and `sim.secretFile` (or `sim.secret` in
config.local.json); `kbMaxAgeMinutes`; `repoSyncMinutes` (default 10: `talos run` runs `ai sync --all` that often, lib/repo_sync_timer.py, so each repo's local `dev` follows origin without switching branches; `talos status` warns when a repo has been behind for over an hour); `browserBin` and `prometheusUrl` for screens (empty: found automatically); `repoSettings` (repo name → extra Claude settings, merged into the `--settings` JSON of issue runs on that repo only; record runs, ideas and events get none; nested keys such as `env` merge, Talos's own memory and runtime-guard settings win on a clash, and a `repoSettings` in config.local.json replaces the whole map). The default gives `gaia` runs `env.BASH_MAX_TIMEOUT_MS=3600000` (60 min: on the Linux host a full `ai test gaia`, four api modes then phpunit, runs past the 600 s default, adt-5497), `mnemosyne` runs `env.BASH_MAX_TIMEOUT_MS=1000000`, so a full `ai test mnemosyne` (7½–11 min) isn't cut off at Claude Code's default 600 s Bash cap, and `prometheus` runs `3600000` (60 min, above p4m's 40-min `ember` backstop plus lint and the build): on the Linux host a full `ai test prometheus` takes 20–25 min (lint, then `ember exam` in 4 browsers, each test ~6x slower than on the old desktop; adt-5489). The prometheus value is `ai/lib/tests.py` `BASH_TIMEOUT_MS` (a test keeps them equal); a `repoSettings` in config.local.json must repeat every entry, or those runs fall back to the 600 s cap.

## Events agents (kind `events`)

An events agent runs Claude once when something happens in Gaia, e.g. a retrospective when a milestone is marked
completed. It claims no issue and hands nothing off: it has no `actions`, `acceptAssignmentsFrom` or `handoffTo`.

```json
{
  "name": "retro", "displayName": "Agent Mentor", "kind": "events",
  "gaiaEnv": "talos/agents/retro/agent.env",
  "projects": {"A Gaia": "gaia", "A Prometheus": "prometheus"},
  "triggers": {
    "milestone.completed": {"prompt": "Milestone {{name}} ({{resourceId}}) in {{projectName}} ({{projectShortcode}}) is completed. Write its retrospective."}
  },
  "model": {"default": "sonnet"}, "rolePrompt": "role.md",
  "limitsByModel": {"sonnet": {"maxTurns": 60}}
}
```

- **Events** (lib/hermes.py `Listener`, lib/events/policy.py `key_for`): every trigger's event name in every project
  of the agent, as the agent's own Gaia user. An event whose name has no trigger, from another project or without a
  resource id is ignored. Any actor counts (a milestone is completed by whoever completes it).
- **Prompt** (`variables`, `render`): the trigger's prompt with `{{eventName}}`, `{{resourceId}}`, `{{projectId}}`,
  `{{projectName}}`, `{{projectShortcode}}`, `{{actorId}}` and the event's changes (e.g. `{{name}}`, `{{status}}`)
  filled in; the event's own fields win over a change of the same name. An unknown `{{key}}` is left as written, so
  a misspelt placeholder shows in the run log.
- **Once per (agent, event, resource)** (lib/events/store.py, table `event_runs`): an event is claimed as it arrives;
  a re-sent one (reconnects, the same resource heard in several projects) is logged and dropped, whatever became of
  the first. Runs go one at a time, `claude -p` in the workspace root with the role prompt, the outcome schema,
  `limitsByModel`/`maxTurns`, the agent's MCP config and the runtime-copy hook, like issue runs; each is a row in
  `runs` (`status_at_start` `event`, `issue` = the resource id).
- **Endings**: outcome `done` is `done`; any other outcome (or a crash) is `failed`, with Claude's comment or the
  error kept in `detail`, and is not retried. `talos status` lists the latest event runs and why the failed ones
  failed. A Claude usage limit pauses the queue (the shared `UsagePause` backoff) and runs the event again after it.
- **Restarts**: events still queued run when Talos starts again; one that was running is marked `interrupted` and not
  re-run (it may have acted already). Hermes keeps no history, so an event sent while Talos was down is not seen.
- `talos run --dry-run` logs the prompt an event would run with and claims nothing.

## Orchestrator agents (Agent Agamemnon)

An orchestrator (`"kind": "orchestrator"`) feeds an issues agent instead of running Claude: Agent Agamemnon assigns
Agent Odysseus its next ready issues and restarts the ones Talos handed back for a purely mechanical reason, the two
jobs the reviewer otherwise does by hand. It is deterministic (lib/orchestrator/policy.py), uses its own Gaia user
(`agent.agamemnon@projects4.me`, credentials in `dev-tools/gaia-mcp/agamemnon.env`, no git or GitHub identity),
and is `enabled: false` until the engineer turns it on.

- **Scope**: only milestones whose name starts with `milestonePrefix` (`aga-`, any case, e.g. `aga-v1`) in the
  worker's projects. Odysseus must list Agamemnon's Gaia user id in `acceptAssignmentsFrom` (its
  agent.local.json); `talos run` warns when it doesn't.
- **Triggers**: Hermes `issue.status.changed` and `issue.assignee.changed` (debounced `debounceSeconds`, so a
  burst gives one sweep), every (re)connect, and every `sweepMinutes` (5).
- **Issue read**: once per sweep, one Gaia query per project over every matching milestone, leaving out the worker's
  done statuses and `wont_fix` (no step looks at them, and Gaia's time grows with the rows it returns). Merges and
  merges by a person use that list; an auto-merge milestone outside the prefix is read by the merge step itself.
  A paused sweep reads it too (merges run while paused), at about a second per project.
- **Sweep** (lib/orchestrator/worker.py): free slots = `maxInFlight` (0 = the worker's `maxParallel`) minus the
  issues assigned to the worker across its projects. Restarts first, then new issues, each ranked by priority,
  milestone name and issue number.
  - *Restart*: assigned to an owner (`owners`, empty = the worker's `handoffTo`), status feedback or pending, the
    worker was its last modifier (the reviewer hasn't touched it since the handback), its `handoff_reason` is in
    `autoRetryReasons` and `auto_retries` is below `maxAutoRetries` (2). For `branch_checked_out` it waits until
    `workspaces.branch_holder()` finds the branch checked out in no other folder; that checkout is never touched.
  - *Stranded*: assigned to the worker already, status new or pending, every blocking issue done (blocked by links), and the worker has shown no sign of it (no run in flight, nothing started, ended, handed back, assigned to it or changed in Gaia) for `strandedMinutes` (15). It is given back through the assignee (via the first owner, since Gaia reports no change for the same assignee), as the `aga retry` path assigns it, with the comment "picked up a stranded issue". Issues held by Agamemnon, in triage or in review are never stranded (they are not assigned to the worker). Stranded issues hold no slot until given back; at most the free slots are given back per sweep, after restarts and before new issues. The sweep note (shown by `talos status`) lists the ones that had to wait for a slot.
  - *New*: status new, unassigned or assigned to an owner, not an epic, every blocking issue done (blocked by links).
  - *Overlap hold* (`lib/orchestrator/overlap.py`, new issues only): an issue whose predicted files overlap an issue
    in flight in the same repo waits for it. In flight means assigned to the worker or to one of the `owners`, in the
    worker's milestones, started and not done, wont_fix or parked (status in `overlapParkedStatuses`, default
    `["deferred"]`), or assigned earlier in the sweep; other people's issues and parked ones never hold anything. A candidate's files are what `ai context N --json` resolves from its text; an issue in
    flight uses its branch's diff against `origin/<base>` once `claude-issue-N` (local, else `odysseus/claude-issue-N`)
    exists and has commits, else its prediction (no branch is the normal case and logs nothing). No
    prediction never holds. Paths matching `overlapIgnore` (globs, `*` crosses folders; default `["docs/*"]`, the
    generated API docs; add additive registries here if they prove noisy) don't count. A held issue gets one comment
    naming the issue and files it waits for; the hold (`overlap_holds` in talos.db) is released on the next sweep
    that finds no overlap, once the blocker is done, or when the issue was assigned or changed by hand.
    `talos status` lists the held issues and why.
  - *Assign*: re-read and re-check the issue, set only the assignee (the status stays, so the worker's own action
    for new, feedback or pending runs), comment why (a restart says which one, and that there is nothing new from
    the reviewer), and count the restart in `auto_retries` (`talos reset` clears it).
- **Safety**: after `failStreakLimit` (3) consecutive failed or blocked handbacks of issues it fed (questions and
  stops still restarted automatically don't count; a run that ships or opens the PR ends the streak) it pauses
  itself. `talos pause|resume agamemnon` (resume also clears the streak); `talos status` shows its state and last
  sweep; `talos run --dry-run` only logs what it would do.
- **Automatic merges** (an experiment, only for `autoMergeMilestones`, e.g. `["aga-v1"]`, exact names in any case;
  the one setting read live: Talos reads it again from `agent.json`/`agent.local.json` when either file changes, so
  adding or removing a milestone needs no restart. An invalid file keeps the last good list and says so in the log.
  `lib/orchestrator/milestones.py`):
  the worker's PR hand-off gives a shipped issue (in_review) to Agamemnon instead of the reviewer, unless
  Agamemnon is paused; the design review is advisory and doesn't decide this. Other milestones still go to the
  reviewer. On each sweep,
  before feeding new work, Agamemnon finds the issue's open PR (`claude-issue-N`) and runs `ai mergecheck`:
  - `ok`: `ai merge` approves and merges it as `agent-agamemnon`, pinned to the commit the gate read; the issue is
    set `done` (which frees the issues that depend on it) and a comment names the merge commit.
  - `pending` (CI still running): waits, up to `autoMergeWaitMinutes` (60).
  - `fail` on CI only: re-runs the failed jobs, up to `ciRerunAttempts` (3) times per PR head, waiting a couple of
    minutes after each; the comment says "attempt n of 3". A re-run command that errors (for example a token without
    the Actions permission) is counted with its error text; after `ciRerunErrors` (2) errors at the same head, or
    after the last re-run fails again, the worker fixes it (below). A new push starts over. That hand-off's comment
    and the triage packet's `ci.failures` name the failing tests, which `ai ci-failures` reads from the runs' whole
    logs (a Testem `not ok` is thousands of lines above the tail; adt-5692): the first 5 names and "+N more", the
    packet `ci.failuresTotal` counting all. A log it can't read (90 s per run) stops the reading and leaves the jobs alone.
  - *CI fix*: the issue is assigned to the worker with the one-off action `ci_fix` (`next_action` in talos.db; see
    Odysseus's `actions`): read the failing job, fix the cause on the branch, run the suite, push and end
    `pr_opened`, so the new head comes back to Agamemnon through the PR hand-off. Up to `maxCiFixAttempts` (3) per issue (`ci_fix_attempts`,
    cleared by `talos reset`); after that, and when the re-run command itself keeps failing, the issue goes to the
    owner (triage first).
  - `fail`, still pending after the wait, no open PR, or `maxAutoMergesPerDay` (5) already merged today: in_review,
    assigned to the reviewer, with a comment giving the reason.
  - a PR already merged (an earlier pass merged it but setting the issue done failed): the issue is set `done`.
  While Agamemnon is paused, issues already handed to it go to the reviewer instead of waiting. Merging lives in
  `lib/orchestrator/merging.py` (`MergeSweeper`), separate from feeding the worker. Each attempt is kept in
  talos.db (`auto_merges`); `talos status` lists today's automatic merges.
- **Owner-held PRs in auto-merge milestones** (`lib/orchestrator/adopt.py`, every sweep while not paused): an issue
  in an `autoMergeMilestones` milestone that is in_review with an owner, last changed by the worker's hand-off, with
  no run in flight and nothing it depends on unfinished, is taken to the merge sweep (in_review, assigned to
  Agamemnon, with a comment) when the merge gate on its PR head passes, is still pending, or fails only on CI.
  Anything else (people on the PR, a do-not-merge label, Agamemnon's own files, a conflict
  the keeper owns) stays with the owner; feedback and pending issues are never taken. Loop guards: only the worker's
  hand-off arms it (the merge sweep's hand-back is Agamemnon's own change, an owner's edit is theirs), each PR head
  is taken at most once (`adopted_head` in talos.db), and CI fixes are capped as above, so every path ends with the
  owner after a fixed number of runs.
- **Merges by a person** (`lib/orchestrator/human_merges.py`, every sweep while not paused): for each in_review issue held by an owner, find its `claude-issue-N` PR by the Agent Odysseus account. When that PR is merged and Agamemnon's own merge flow has no record of it (open or merged in `auto_merges`), the issue is set `done` with the comment "PR repo#N merged by <login>; set done", worded apart from the "merged automatically" comment. Issues with no agent PR, an open one (or several), or only a PR closed without merging are left to the owner. Each step is safe to repeat.
- **Keeping agent PRs mergeable** (`lib/orchestrator/keeper.py`, every sweep while not paused): for each open
  `claude-issue-N` PR in the worker's repos whose issue waits for a review or a merge (in_review, held by an owner
  or by Agamemnon; never one the worker is on, with a run in flight, or checked out by hand outside `.runs`):
  - *behind* its base: brought up to date on GitHub as Agamemnon (`update-branch`, a merge of the base, never a
    rebase); CI runs again on the new head.
  - *conflicting*: first, with triage on, a triage session (a `merge_conflict` incident) resolves it itself when
    every conflicting hunk is additive (`aga resolve-conflict`), or sends it to the worker with notes. Without
    triage, or when it declines (outside the premise, already triaged on this issue), it is handed to the worker
    with the one-off action `merge_conflict` (`next_action` in talos.db; see
    Odysseus's `actions`): merge the base, resolve so both changes survive, run the suite, push, and end
    `pr_opened` so Talos hands the issue on (PR hand-off). Up to `maxConflictAttempts` (1) per issue; then the
    owner is told once per PR head (an issue waiting to be merged automatically goes back to them). `talos reset`
    allows another attempt.
  An automatic merge whose gate fails only on mergeability waits for this instead of going to the reviewer.
- **Premise and incident packet** (`lib/agamemnon/`, groundwork for Agamemnon as an AI agent): `agents/agamemnon/premise.json`
  lists the incident types it may handle (`test_contention`, `ci_failed`, `merge_conflict`, `dirty_generated`,
  `docker_down`, `docker_pressure`, `handback_failed`, `base_test_failed`, `base_lint_failed`), each with its allowed tool tiers; anything not listed goes to the owner. Widening it
  is a config change. `classifier.classify(reason, summary, log_tail, detail)` maps a handback to an incident type or
  `other`; the merge sweep's CI handbacks ("CI failed again after N re-runs", "CI failed and has no job to re-run",
  "Re-running the failed CI failed N times") are `ci_failed` from their own text, whatever the worker's run log says.
  A structured handback reason wins over the free text: a worker's `blocked` outcome may carry `reason`
  `base_test_failed` and `failingTests` (`schema/outcome.json`, `policy.WORKER_REASONS`), kept as the handback's
  `handoff_reason` and its detail (`{"failingTests": [...]}`); without it, words like "a test outside its diff",
  "fails on dev", "on dev itself" or "dev is broken" classify it too. Such a handback whose failing suite is lint
  (`ai test`'s "lint: N errors", "N lint errors", `.lint-todo`, `invalid-todo-violation-rule`) is `base_lint_failed`
  instead: its own type rather than `base_test_failed` with lint support, because the base check runs lint and not
  named tests, a stale todo is always the branch's own doing, and the premise and the session's steps stay separate
  for each (aprom-4609: a lint failure blamed on "dev itself" was declined as `other`).
  `packet.build(...)` assembles the JSON packet the agent is given (issue, PR, handback, run summary and log tail,
  mergecheck, git and Docker state, the other in-flight issues' files, its earlier comments, and on a CI handback
  `ci`: the PR head, the failed jobs' names and URLs, the re-runs spent of the attempts and any re-run error).
  `ci_failed` reads `ci-log` and `base-ci` (with no base run it reads `pr-diff` and checks the base with `lint-base`/`test-base`), then re-runs a temporary failure, files (or links) a bug and holds the
  issue when the base branch fails too, or sends a failure the PR caused to the worker (role.md, CI failures).
  `base_test_failed` (the worker's full suite fails locally, before any PR, on tests its diff does not touch):
  `update-workspace` and `retry` once; still failing, `test-base` with the failing tests; failing on the base too,
  `file-bug` and `hold-until-done` on it; passing there, `send` to the worker with the test and a log excerpt
  (role.md, local test failures). `base_lint_failed`: `lint-base`; failing on the base too, `file-bug` with the
  error and `hold-until-done` on it; passing there, `send` to the worker with the failing lines and `lint-base`'s
  notes (role.md, local lint failures).
- **Triage sessions** (`lib/agamemnon/triage.py`, on with `agaTriage`, live from the start: no shadow mode). Where
  the orchestrator would leave an issue to the owner (a handback not restarted automatically, other than a question;
  an automatic merge it hands back, except while paused; a merge conflict, before the worker's attempt and once its
  automatic attempts are used up), it
  classifies the incident first. An incident type in the premise opens an incident (`aga_incidents`, with its source
  and model) and runs a headless Claude Code session the way Nestor runs: role prompt `agents/agamemnon/role.md`,
  the incident packet as input, only `Bash(dev-tools/agamemnon/aga:*)` allowed, no MCP servers, `AGA_INCIDENT` set,
  in the workspace root; model from `agaModel` (Sonnet; Opus for `merge_conflict`), at most `agaMaxTurns` (40) turns
  and `agaMaxCostUsd` ($2). Sessions run one at a time on their own thread, so sweeps go on; while the incident is
  open the sweeps leave the issue alone. The session answers `resolved` or `owner` (`schema/agamemnon-outcome.json`);
  `owner`, an error or a limit hands the issue to the owner as before (an issue Agamemnon holds is assigned to them,
  in_review for merges and conflicts) with its comment. Not triaged, with a comment saying why: a type outside the
  premise, the same type on the same issue after `agaSessionsPerIncidentType` (1) session(s), or today's sessions
  at `agaDailyCostUsd` ($10). A handback is decided once (a declined incident is recorded too). Incidents a restart
  cut off are closed and go to the owner when `talos run` starts. `talos status` shows the open incidents and
  today's triage cost; `talos agamemnon log` the actions.
- **The `aga` tool** (`dev-tools/agamemnon/aga <verb>`, `talos/aga.py`, `lib/agamemnon/`): the only way an Agamemnon
  session acts (it is the only tool a triage session is allowed). The session gets the id of an
  open incident in `AGA_INCIDENT` (`journal.open_incident`); the issue and the incident type are read from talos.db,
  never from the command line. Every verb checks, and refuses (exit 3, `{"refused": …}`, nothing done) otherwise:
  the premise grants its tier for the incident type, the issue is in an `aga-` milestone, an acting verb has a
  `--why` and the incident has taken fewer than `agaMaxActionsPerIncident` (5) actions; then its own preconditions.
  - Level 0, read (tier `read`, not journaled): `status`, `logs`, `diff`, `pr-diff [file[:line]]` (the PR's committed diff against its base, bounded; says whether the PR added that line), `mergecheck`, `ci-log` (the failed jobs on the PR head: name, URL, last 150 log
    lines each, and the failing tests `ai ci-failures` found in the whole log, with their step and message), `base-ci` (the same workflow's latest completed run on the base branch: whether it passed and
    which of the PR's failed jobs also fail there), `workspace`, `overlap`.
  - Level 1, reversible and private: `backup` (tier `restore`: commits the workspace's tracked and untracked files
    through a scratch index to `refs/agamemnon/backup/<issue>/<time>` and pushes it as Odysseus; never `git
    stash`), `restore <files>` (tier `restore`: only the incident's `generatedFiles` in the premise, only after a
    backup in the same incident), `retry` and `rerun-ci` (tier `retry`; the re-runs at a PR head share the merge sweep's `ciRerunAttempts` and
    are counted on its record), `wait-for <issue>|slot` (tier `wait`, at
    most `agaWaitMaxMinutes`, polling every `agaPollSeconds`), `hold-until-tomorrow` (tier `wait`: assigned to
    Agamemnon until `agaHoldUntilHour` (6:00) the next day, when the orchestrator's sweep gives it to the worker;
    not for in_review issues), `send --notes` (tier `handoff`: a comment, then assigned to the worker; for a
    `merge_conflict` incident it also sets the worker's `merge_conflict` action and counts its one attempt).
    `update-workspace` (tier `refresh`: an issue with no open PR, no run in flight; merges `origin/<base>` into its
    branch in its own workspace as Odysseus, never a rebase, keeping the uncommitted work; nothing pushed. Refused
    when the branch already has the base, or when the base does not merge cleanly, which changes nothing; undo by
    hand, `git reset --keep <head before>`). `test-base --tests "<name>, <name>"` (tier `basetest`): the tests on a
    clean throwaway checkout of `origin/<base>` (`.runs/base-issue-N`, detached, with the tooling linked as in a run
    workspace), never the issue's workspace, through `ai test <repo> --filter` (one name as is, several as a
    `/regex/`), which takes its own test slot; it waits like `resolve-conflict` until the worker has room under
    `maxParallel`, and the checkout is removed after the run, passed or not. Journaled with the result (base, commit,
    tests, passed), which `file-bug` reads. A run where `ai test` did not get to the tests (exit 2, or no failing
    test named: Docker down, no slot, a setup error) is refused and not recorded, so it is never taken for a failure.
    `lint-base` (tier `basetest`, prometheus only): lint the same way, through `ai test prometheus --suite lint`,
    journaled with the base, commit, passed and the error lines (`file-bug` reads them). Its `notes` say what comes
    next: lint fails on the base too (file the bug), or it passes there and the errors are the branch's own; when the
    worker's handback or latest run log names `invalid-todo-violation-rule`, the notes say its diff made a recorded
    `.lint-todo` entry stale (fix the violation, then `p4m test lint --clean-todo <file>`), ready for `send`.
  - Docker: `docker` (tier `read`: Docker's state and verdict, `ok`, `pressured` or `down`), `start-docker` and
    `restart-docker` (tier `engine`, through `docker_engine`, wait until the daemon answers and report the stack
    containers not running; `start-docker` is refused when the daemon is up, `restart-docker` while another issue has
    a run in flight unless Docker is `down`), `stop-stale-containers` (tier `free`: `docker_free`'s rule, no run in
    flight and deferred, won't fix or unchanged for `docker.staleHours`; cannot be undone, the next `ai test` starts
    the containers again) and `hold-until-done <issue>` (tier `wait`: the in_review issue stays with Agamemnon, with its open PR, and the merge
    sweep skips it; when `<issue>` is done (the worker's `dependencyDoneStatuses`) the base is merged into the PR on
    GitHub (a conflict goes to the conflict flow), its CI re-run count starts over and a comment says so, and the merge
    sweep takes it again. Deferred or won't fix, or not done after `holdMaxHours` (agent.json, default 72): the owner
    gets it with a comment. Undo releases the hold. For `base_test_failed` and `base_lint_failed`, an issue with no
    PR yet is assigned to
    Agamemnon for the hold; when `<issue>` is done the base is merged into its workspace (`update-workspace`'s merge;
    on a conflict it is left as it was, with a note) and it goes back to the worker) and `hold-until-docker` (tier `wait`: as `hold-until-tomorrow`, but the issue is given to
    the worker when Docker is `ok`, one Docker-held issue per sweep, oldest first. A hold ends without giving the
    issue back when it was moved to deferred or won't fix, and the owner gets it with a comment after
    `docker.holdMaxHours` (default 72). Undo releases it). The premise grants these tiers to no incident type yet.
  - Level 2, reversible and visible: `update-branch` and `push-merge` (tier `update`: a merge of the base on GitHub,
    never a rebase; a committed merge pushed only as a fast-forward), `merge` (tier `merge`: through `ai merge` and
    its gate, only for `autoMergeMilestones`, within `maxAutoMergesPerDay` together with the automatic merges).
    The premise grants `update` and `merge` to no incident type yet.
    `file-bug --title --signature '<job>: <test>' --body` (tier `file`, granted to `ci_failed`,
    `base_test_failed` and `base_lint_failed`): for a CI failure that is already on the base branch, a Bug in the blocked issue's project and milestone, priority high,
    complexity complex (the root cause is unknown), assigned to the worker; its description opens with "Filed by Agent Agamemnon: blocks #N", then the signature,
    the body (what fails, the log excerpt, the blocked issue), the base commit, and ends with the acceptance
    criterion (the job passes on the base branch). The action's comment on the blocked issue links it. `base-ci` is
    read again first, and the verb is refused unless the signature's job (`<job>` as `base-ci` names it, the part
    before the `:`) fails on the base branch too; only the job is checked, not the `<test>` part. An open bug the
    journal shows Agamemnon filed for the same signature in the same project is linked instead of filing another (journaled). In both cases the bug is also linked as blocking the blocked issue (a `blocks` link, shown in its
    Linked issues box): an existing link is fine, any other refusal is journaled as `link: refused: ...` and does not
    fail the verb. `hold-until-done` creates the same link from the issue it waits for, if none exists.
    For `base_test_failed` the evidence is the incident's latest `test-base` instead of `base-ci`: it must have failed
    and run the test the signature names (`--signature '<test>'`); for `base_lint_failed` the latest `lint-base`
    must have failed with an error line that contains the signature. Refused when `agaFileBugsPerDay`
    (agent.json, default 3) bugs were filed today (links don't count). Undo sets the bug to won't fix with a
    comment and removes the link the verb created (refused once it is done or won't fix; for a linked bug it removes
    only the link); nothing on GitHub changes. Links of done bugs stay as history. Holding the blocked issue until the
    bug is done is `hold-until-done`.
    `resolve-conflict` (tier `resolve`, granted to `merge_conflict`): in the issue's own workspace (on its branch,
    clean, at the PR's head, no run in flight, after a `backup` in the same incident) it merges `origin/<base>`
    (never a rebase) as Odysseus. Code, not the model, decides (`lib/agamemnon/conflicts.py`): every conflicting
    hunk must be additive on both sides (in diff3 form the base part is empty; files added, deleted or renamed on
    one side, or not UTF-8, don't qualify), and the resolution keeps every line both sides added, ours first, and
    nothing else. Then `ai test <repo> --changed` must pass. That test counts as one of the worker's runs: before
    merging, the verb waits (polling every `agaPollSeconds`, at most `agaWaitMaxMinutes`) until the worker has fewer
    than `maxParallel` runs in flight, and is refused, with nothing changed, when it still has not (chosen over
    taking a slot in the dispatcher's gate, which lives in the `talos run` process: a dispatcher run that starts
    during the test can briefly make it `maxParallel` + 1). While it runs, the worker's talos.db row is marked
    (`conflict_test_running`, `conflict_test_at`) so the idle rule leaves the container alone; its end restarts the
    idle window; the merge commit (signed as Odysseus, its message
    naming Agamemnon and the incident) is pushed to the odysseus remote as a fast-forward, and the issue is handed on
    as after a deferred ship (to Agamemnon to merge in an auto-merge milestone). Otherwise the
    merge is aborted, the workspace is put back at the PR's head, and the verb is refused with the reason, so the
    session sends the issue to Odysseus with notes for its one attempt; after that the owner gets it.
  - Level 3 has no verb: force push, deleting branches or workspaces with unpushed work, closing PRs, writing
    main/dev, changing config or limits.
- **Action journal and undo**: each acting verb is a row in `aga_actions` (incident, issue, verb, arguments, the state
  before and after: SHAs, statuses, assignees, the reasoning, and how to undo it). `talos agamemnon log [--since
  <time>] [--issue N] [--json]` lists them; `talos agamemnon undo <id>` or `undo --since <time>` (newest first,
  stopping at the first refusal) undoes them, refusing where the state has moved since the action. Pushes, branch
  updates and merges cannot be undone there (that needs a force push or a revert, level 3).
- **GitHub identity**: Agamemnon approves and merges as `agent-agamemnon`, through `dev-tools/agamemnon/agamemnon gh …`
  with the token in `agamemnon/agamemnon.env` (see `agamemnon/README.md`). `talos check --agent agamemnon` shows the
  login and fails when the token can't write to one of the worker's repos.

## Health report (`lib/health_report.py`)

`talos run` posts the machine's health to Gaia's `runtimehealth` resource every minute (AR-004), so Gaia retries contention and service-down blocks only when the machine is calm: `dockerHealthy` (from `docker info`), `load1` (null on Windows), `cpuCount`, `memAvailablePercent`, `runningSuites` (repos whose runs hold a test slot; only gaia leases slots today) and `gaiaReachable` (always true: a report that reached Gaia proves it). A failed post is logged and tried again the next minute. Not started on `--dry-run` or without a service identity.

## Docker state

`lib/docker_state.py` reads Docker for Talos: `read()` returns the CLI (found or not), the daemon (reachable, with the
error text), `serverVersion`, `memTotal` (from `docker info`), `memUsed` and per-container memory and CPU
(`docker stats --no-stream`), and `p4mTestContainers` (containers labelled `p4m.test` by `p4m test`). It never raises.
`verdict(state, high, low, was)` is `down` (no CLI or the daemon is unreachable), `pressured` (used/total at or above
`high`, or still above `low` when the previous verdict was `pressured`, so it doesn't flap) or `ok`.

Thresholds are set in the agent's `agent.json`; these are the defaults:

```json
"docker": {"memoryHighPercent": 85, "memoryOkPercent": 60, "maxTestContainers": 0}
```

`memoryOkPercent` 60 means dispatching resumes once 40% of Docker's memory is free. `maxTestContainers` (default 0 =
off) holds dispatching while that many p4m test containers run: the tally of containers, not just of issues.

`docker.staleHours` (default 72) and `docker.idleTestContainerMinutes` (default 15, 0 = off) are used by the memory
freeing below; `docker.holdMaxHours` (default 72) by `aga hold-until-docker`.

`talos status` prints one line: `DOCKER  ok  memory 2.0GiB / 8.0GiB (25%)  test containers 3` (or `down (…)`).

### Freeing memory

`lib/docker_free.py`: when a hold starts because Docker is `pressured` (not `down`), the dispatcher calls it once, stops
the p4m test containers (`docker stop`, not removed: the workspace and the next `ai test` still work) of the issues
nobody is using, then reads Docker again. An issue qualifies when it has no run in flight and its status is deferred or
won't fix, or its Gaia modified time is more than `docker.staleHours` (default 72) old. An issue Gaia can't be asked
about is never chosen; with Docker unreachable nothing is stopped and the hold carries on. Each stopped container is
logged with its issue and reason; the issue gets no comment. `talos gc --dry-run` lists the containers that would be
stopped. The warm ember build inside a container that is otherwise in use is not touched.

**Idle rule** (no memory pressure needed): at most every 5 minutes, on a wake-up of its release worker (an event or
its 5-minute timeout, so in practice every 5-10 minutes), each dispatcher stops the running p4m test
container of an issue whose last use ended more than `docker.idleTestContainerMinutes` (default 15) ago. The last use is
the latest `last_ended_at` of its Talos runs (any agent, from talos.db, not Gaia's modified time), the end of an
Agamemnon `resolve-conflict` test, or the end of a `p4m test` run in the container. It is skipped while any agent has a
run in flight on the issue, a `resolve-conflict` test is using the workspace (`conflict_test_running`; a mark older than
2 h, or with no time, is one a stopped process left behind) or a `p4m test` run from any session is using the container
(a ship run by hand in the issue's workspace, say), and for an issue with no recorded Talos end. `p4m test` marks its use
in `dev-tools/.p4m/test/in-use/` (a lock held for the run, `<container>.last` touched at its end). A container stopped
mid-run is reported by `p4m test ember` as stopped, not as out of memory. Every dispatcher sweeps all Talos workspaces,
so with agents set differently the shortest `idleTestContainerMinutes` wins (as with `staleHours` above). Only containers labelled under `<workspace>/.runs` are touched:
never a checkout used interactively, never a gaia slot container. Like `ensure()` after any stop, the next `ai test`
starts cold (about 40-60 s): the price of not holding a container through `in_review`, conflict
waits and review rounds. Docker unreachable: the sweep logs it and tries again next time.

### Starting and restarting the engine

`lib/docker_engine.py` `start()` and `restart()` start or restart the Docker engine, then `wait_ready(timeout)` polls
`docker_state.read()` until the daemon answers. `start()` does nothing when it already answers. Both return
`{action, ok, seconds, method, error, stackMissing}` and never raise. `stackMissing` lists the p4m stack containers
(`gaia-dev`, `postgres-dev`, `p4m-proxy`) that aren't running once the engine is up; Talos doesn't start them.
When to start or restart is the caller's decision. `for_agent(agent, action)` applies the agent's settings.

The method, in this order:

| Where | Method (`method`) |
|---|---|
| a command set in agent.json | `command`: `docker.startCommand` / `docker.restartCommand` |
| Docker Desktop 4.37+ (any OS) | `docker-desktop-cli`: `docker desktop start` / `docker desktop restart` |
| Windows, older Docker Desktop | `desktop-exe`: launches `Docker Desktop.exe`, found next to the docker CLI or under Program Files; a restart first stops the `Docker Desktop.exe` and `com.docker.backend.exe` process trees (`taskkill /F /T`) |
| Linux, Docker Desktop | `systemd-user`: `systemctl --user start\|restart docker-desktop` |
| Linux, system `docker.service` | refused: set the command (below) |

The commands are argument lists, run without a shell, with no stdin and no controlling terminal, so a password prompt
fails instead of waiting. The wait is `startTimeoutSeconds` (default 180):

```json
"docker": {"startCommand": ["sudo", "-n", "systemctl", "start", "docker"],
           "restartCommand": ["sudo", "-n", "systemctl", "restart", "docker"],
           "startTimeoutSeconds": 180}
```

On a server where Docker is the system `docker.service`, let the Talos user run just these two commands without a
password (`sudo visudo -f /etc/sudoers.d/talos`, with your user and `systemctl` path):

```
talos ALL=(root) NOPASSWD: /usr/bin/systemctl start docker, /usr/bin/systemctl restart docker
```

### Holding dispatch while Docker is down or full

`lib/docker_pause.py` `DockerPause` (modelled on `UsagePause`) keeps the last Docker verdict, re-read at most every
`docker.checkSeconds` (default 30). Before a worker takes a job it waits while the verdict is `down` or `pressured`
(85% high, 60% ok, hysteresis as above); a hold is logged once when it starts and once when it ends, with no issue
comments. When Docker is `down` and `docker.autoStart` is true (default), the engine is started once per hold, after
a 60 second grace period so a Docker that is still booting isn't started twice; a failed start is logged and the hold
goes on. While Docker stays pressured after the idle containers were stopped, the running test container using the most
memory is paused (`docker pause`, once per hold, only when two or more run) so the others can finish; it is unpaused
when the hold ends or Talos stops. Talos never restarts the engine from here. A run already in flight is not touched. `talos status` shows
`DOCKER HOLD <agent>: dispatch held, docker <verdict>, since <time>`.

```json
"docker": {"autoStart": true, "checkSeconds": 30}
```

## Run telemetry (`lib/run_telemetry.py`, `lib/otlp.py`)

Every run (issue, record, idea, event) writes a JSON line to `state/talos.log` when it starts
(`"event": "agent_run_started"`) and when it finishes (`agent_run_finished`, with outcome, duration, cost and input
and output tokens): `ts`, `level`, `service` first, as Ares logs. A workflow step whose run request carries a W3C
`traceparent` (Hermes `meta.traceparent`) logs its trace id as `correlation_id`.

A finished run is also counted in OTLP/HTTP JSON metrics (standard library only, no OTel SDK), sent from a
background thread so a run never waits; a failed send is dropped with one warning until one works again:
`p4m_agent_runs_total`, `p4m_agent_run_duration_seconds` (histogram), `p4m_agent_run_tokens_total` (per
`gen_ai.token.type`) and `p4m_agent_run_cost_usd_total`, with `gen_ai.agent.name`, `gen_ai.request.model`,
`gen_ai.provider.name` and `outcome` (the GenAI keys Ares pins, conventions 1.37.0). Resource: `service.name=talos`,
`deployment.environment` from `DEPLOYMENT_ENVIRONMENT` (default `development`). Where they go, read once at start:

- `OTEL_EXPORTER_OTLP_ENDPOINT` when it is set (set but empty: off);
- else the local stack's host endpoint `http://127.0.0.1:4318` while `p4m obs up` is in effect, so a finished run
  shows in local Grafana (restart `talos run` after `p4m obs up`);
- else nothing: Talos runs as before.

The endpoint is the base URL (`/v1/metrics` is added); a loopback collector is reached without `HTTP_PROXY`. A run
is reported once, even when it is finished again. Not reported: runs a restart closes as `interrupted` (their
`agent_run_started` line has no `agent_run_finished`), and the last body still queued when Talos exits (the
exporter thread is a daemon; the next start's totals begin again from zero).

## State: `state/talos.db` (SQLite)

Readable by other tools while Talos runs (WAL mode), e.g. a future Projects4Me UI panel.

- `issues`: one row per agent and issue: session to resume, its cumulative cost, run count (toward
  `maxIterations`), escalation, `running`, the live session id, `started_at`, `last_ended_at`; why it was last
  handed back; automatic restarts; an orchestrator's `next_action` for the next run; merge-conflict attempts.
- `runs`: one row per Claude run, inserted when it starts (`ended_at` NULL while running): iteration, model,
  session (the one the engine reported when the run ended: agy names its own, so the id Talos makes up at the start
  is replaced), resumed or not, status at start, duration, outcome, summary, **`cost_usd` (this run alone)** and
  `session_cost_usd` (Claude reports a resumed session's cumulative cost; Talos subtracts what the session had
  already cost), plus turns, input/cache-read/cache-write/output tokens and peak context from the session
  transcript (main session; subagents are in the cost but not the token counts).
- `ideas`: one row per ideas agent and idea: session to resume and its cumulative cost, the note for the next turn,
  the last engineer message a turn has taken in, `last_ended_at`.
- `records`: one row per agent and record a workflow step ran on (`record` is `type:id`): session to resume, its
  cumulative cost, `last_ended_at` (see [Record runs](#record-runs)).
- `orchestrators` / `orchestrated`: per orchestrator, paused or not (and why), its failure streak and last sweep;
  the issues it assigned, to whom and when.
- `aga_incidents` / `aga_actions` / `aga_holds`: Agamemnon's incidents (source, triage model, outcome and cost), its
  action journal (state before and after,
  reasoning, undo) and the issues `aga hold-until-tomorrow` holds.
- `auto_merges`: one row per automatic merge attempt: issue, repo, PR, when it was first seen, and how it ended
  (merged with its merge commit, or handed back with the reason).
- `event_runs`: one row per events agent, event name and resource id (its dedupe key): project, the envelope as
  received, status (`queued`, `running`, `done`, `failed`, `interrupted`), when it was received, started and ended,
  outcome, summary, `detail` (Claude's comment or the error) and the latest `runs` row.

The pre-SQLite `state/sessions.json` is imported when `talos run`/`dispatch` starts, then renamed
`sessions.json.imported`. `state/talos.log` and the raw JSON per run in `state/logs/` stay as they were.

## Layout

| file | responsibility |
|---|---|
| `talos.py` | CLI: wires the pieces per agent |
| `lib/registry.py` | loads and validates `agents/*/agent.json` |
| `lib/hermes.py` + `listener/listen.js` | Hermes connection: Node Socket.IO client, supervised and restarted with a fresh token |
| `lib/policy.py` | pure decisions: which events count, whether to run, prompt filling, outcome parsing |
| `lib/dispatcher.py` | per-agent queue; runs a job and applies the outcome to the tracker |
| `lib/workflow_steps.py` | workflow Run agent steps: the user-scoped event, claim, the agent spec applied, run through the dispatcher, report |
| `lib/record_runs.py` | Run agent steps on a record that isn't an issue: the record and its context block, the scratch folder, the per-record session, the outcome reported |
| `lib/pr_handoff.py` | hands on a shipped PR by its milestone: `ai handoff` to the merger (auto-merge milestones) or the reviewer |
| `lib/engines/` | the `Engine` interface the launch sites (dispatcher issue and record runs, events worker, ideas stream) use for the coding-agent CLI: argv, result, usage, limits, binary; `ClaudeEngine` wraps the `claude -p` code below |
| `lib/runner.py` | builds and runs the `claude -p` command, keeps its output; the `Runner` interface and `LocalRunner` |
| `lib/container.py` + `container/` | `ContainerRunner`: the run in a container (`docker run` with the credentials by name); the image and its entrypoint |
| `lib/workspaces.py` | per-issue workspaces: `.runs/issue-N` with the repo's worktree and the tooling linked in |
| `lib/agy_permissions.py` | agy's permission profile (programs, git, docker, project-tool path forms, reads) and the denied command or file of a blocked run; `lib/permission_inventory.py` reads the Claude transcripts behind it (`talos permissions`) |
| `lib/agy_workspace.py` | the files an agy run finds in its workspace (AGENTS.md, `.agents/` MCP config, guard hook, skills, rules, memory, subagents from `lib/agy_agents.py`; `lib/frontmatter.py` reads the Markdown frontmatter); `lib/agy_hook.py` is the guard as an agy hook, `lib/agy_guard.py` the agent's path and write rules it keeps |
| `lib/memory.py` | the workspace's Claude auto-memory folder, which every run is pointed at |
| `lib/mcp.py` | the agent's MCP config: only the gaia server from the copy Talos runs from |
| `lib/tracker.py` | Gaia as one agent, through the `gaia-mcp` client |
| `lib/service_identity.py` | Talos as a runtime service client: enrollment (one process at a time), sign-in, weekly secret rotation, the `talos run` keeper |
| `lib/service_credential.py` | the service credential file: atomic write, owner-only permissions (chmod / icacls) |
| `lib/gaia_agents.py` | Gaia-declared agents: discovery (start, update, stop to match Gaia's list), the spec on the template, the renewal loop |
| `lib/delegated_tokens.py` | delegated tokens per Gaia agent: cache and renewal, refusals, the owner-only token file for child processes |
| `lib/db.py` | SQLite connection, schema, one-time import of `sessions.json` |
| `lib/sessions.py` | issue state (`issues` table): session, run count, escalation, in-flight flag |
| `lib/runs.py` | run records (`runs` table) and the per-run cost calculation |
| `lib/run_telemetry.py` + `lib/otlp.py` | what a run reports beyond talos.db (JSON log lines, run metrics, the endpoint); a stdlib OTLP/HTTP JSON meter and background exporter |
| `lib/simbus.py` | sim Hermes connection (SSE): the event source for ideas agents until Hermes carries idea events |
| `lib/orchestrator/` | orchestrator agents: `policy` (pure: candidates, ranking, slots, the breaker), `worker` (the `Orchestrator`: triggers, sweep, assigning), `state` (its rows in talos.db), `setup` (wires one orchestrator: worker, Gaia user, Hermes listener) |
| `lib/events/` | events agents: `policy` (pure: trigger match, dedupe key, prompt variables and rendering), `store` (`event_runs`: claim, update, recover), `worker` (queue, one run per event, usage-limit pause), `setup` (wires one agent: Gaia user, worker, Hermes listener) |
| `lib/ideas/` | ideas agents: `setup` (wiring), `policy` (events, what waits), `worker` (queue, stop, reconcile), `conversation` (a turn), `approval` (plan → issues), `stream` (streamed run, command), `client` (Gaia idea resources) and `sim_client` (the sim's), `progress` (live progress on the sim), `plan`, `screens` (blocks) + `render` (= `styles` + `page` + `browser`) + `screen_kit/` (UI screens → PNG), `sanitize` (+ `css`: a screen's style block), `steps`, `kb`, `state` |

## Parallel runs

With `maxParallel` above 1 an agent has that many worker threads. The queue hands out resumptions (feedback,
pending, in_progress, in_review: any status whose action resumes a session) first, then by issue priority, then first
in, first out; an issue already queued or running is never queued twice. Before Claude starts, a run waits for a free
slot under the repo and model caps, then leases a test slot: `P4M_TEST_SLOT` is set in its environment and
`ai test gaia` runs in that slot (`--slot` overrides). The lease is released when the run ends. A ship session or an
escalation re-run leases again. `talos status` lists every run in flight with its repo and slot.

The limits are live (`lib/live_limits.py`): every 15 s the dispatcher checks whether `agent.json` or
`agent.local.json` changed (for a Gaia-declared agent, the template's files) and applies `maxParallel`,
`maxParallelByRepo`, `maxParallelByModel` and `testSlots` at its next decision, logging each change
(`maxParallelByRepo.prometheus 1 -> 2`). A raised cap admits the runs waiting for it at once, and a higher
`maxParallel` starts the extra worker threads (and step threads, for `dispatch: workflow`). A lowered one never stops
or interrupts a run in flight: new runs wait until the agent is under it, and the surplus threads exit once idle.
`maxParallel` also caps the runs at once across the issue and step threads. A file that can't be read, is half-saved
or holds an invalid value (including `testSlots` above `TEST_SLOTS` in `p4m.env` as it was at start) keeps the limits
in force and says why, once.

Shared files: `ai/state/timers.json` is changed under a lock (`state/timers.lock`). Browser checks against the shared
dev stack (gaia-dev, Prometheus on :4200) take turns with `dev-tools/ai/ai devstack -- <command>`.
