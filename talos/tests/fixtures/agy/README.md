# agy headless fixtures (adt-5828)

Real output of the Google Antigravity CLI (`agy` 1.5.32, Linux, a Gemini Team account), recorded on 2026-12-16 for
the agy engine (adt-5830), its workspace preparation (adt-5831) and the Nestor stream parser (adt-5834). Paths are
rewritten to `/work/...` and `/home/user`, and the account email to `user@example.com`; nothing else is changed.
`test_agy_fixtures.py` checks each finding below that names a file here against that file, so a re-recording that
changes one fails there; the others (sign-in, models, `accept-edits`, rules and skills loading) were observed by
hand and are not in a file.

`workspace/` holds the test workspace's agy files: `AGENTS.md`, two rules, `.agents/mcp_config.json`,
`.agents/hooks.json` and the hook script `guard.py`.

## Findings

### Sign-in (the reason the first run of this issue was blocked)

- `agy login` keeps the token in a file, `~/.gemini/antigravity-cli/antigravity-oauth-token-unified`, **but only uses
  it when it sees an SSH session**. Outside one (Talos, systemd, a plain non-interactive shell) it looks in the
  Secret Service keyring; this host has none, its fallback file is a different one with no sign-in, and agy says
  "not signed in". Then `agy -p` **hangs** waiting for a sign-in instead of failing.
- Setting `SSH_CONNECTION` (any value, e.g. `127.0.0.1 1 127.0.0.1 22`) makes it use the token file: `agy login
  --status` exits 0 and runs work. This is undocumented behaviour; the engine must set it, check `agy login --status`
  before a run, and always run agy under a timeout.
- `HOME=<dir>` isolates a run: an empty `HOME` is not signed in (exit 1), and copying the two token files into
  `<dir>/.gemini/antigravity-cli/` signs it in and runs work. So parallel runs can each have their own state.
- Not tested: a systemd user unit (no user bus from the recording shell); the same `SSH_CONNECTION` rule should apply.

### Models and quota

- `agy models` on the Team account: `gemini-4-{neon,hydrogen}-{low,medium,high,xhigh}`,
  `gemini-4-carbon-{low,medium,high}`, `gemini-pro-orchestrator` (Carbon) and `gemini-pro-orchestrator-neon`. No
  Claude models: `usage.json` says third-party models are outside the base quota and billed pay-as-you-go.
- The default model is `gemini-4-neon-high` (hook payloads, transcript).
- `usage.json`: a business account's quota buckets are empty, so agy gives **no remaining quota or reset time**; a
  limit stop has to back off without one.
- The quota-exhausted error itself could not be reached. Errors carry a machine-readable stderr line,
  `AGY_ERROR: {"short_error", "status", "retryable", "reason"}` (see `json-print-timeout.stderr.txt`), and the JSON
  result a `finished_reason`; the limit check should read those rather than match text.

### Result (`--output-format json`)

- `json-success-schema.json`: `conversation_id`, `status` (`SUCCESS`), `response`, `duration_seconds`, `num_turns`,
  `usage` (`input_tokens`, `output_tokens`, `thinking_tokens`, `cache_read_tokens`, `total_tokens`), and with
  `--json-schema schema/outcome.json` the parsed `structured_output` (plus the schema echoed in `json_schema`). No
  cost field. agy implements the schema as a `finish` tool call, which PreToolUse hooks see (so a guard must allow
  `finish`).
- `json-error-unknown-model.json`: `status: ERROR`, `error` text listing the models, `finished_reason: error`, exit
  code 1.
- `json-print-timeout.json`: `--print-timeout 5s` ends with `status: ERROR`, `finished_reason: print_timeout`, exit
  code 3, `AGY_ERROR` reason `print_timeout`.
- `json-resume.json`: `--conversation <id>` resumes; the id stays the same and `num_turns` counts both turns.
- `stream-error-after-progress.jsonl` (+ `.stderr.txt`; the `result` event of #5735's ship run on 2026-12-17, its
  echoed `json_schema` left out): a run that fails after the agent has replied keeps that reply in `response`, with
  the error in `error` and in `AGY_ERROR` (`NOT_FOUND`, `error_code` 404, `retryable: false`, `error_id`).

### Permissions

- With no `--mode`, a tool needing permission is **denied without failing the run**: `status: SUCCESS`, exit code 0,
  an empty `response`, and a `denied_actions` list (`json-denied-action.json`, e.g. `{"action": "command",
  "display_name": "Bash"}`), with a hint on stderr. The engine must treat `denied_actions` as blocked.
- `--settings '{"permissions":{"allow":["command(curl)"]}}'` allows it (`json-allowed-command.json`);
  `mcp(gaia/*)` allows the gaia MCP tools (`json-mcp-allowed.json`).
- `--mode auto` was refused here not for the account but because AppArmor restricts unprivileged user namespaces
  (`kernel.apparmor_restrict_unprivileged_userns = 1`); agy warns and continues in the default mode
  (`json-mode-auto-unavailable.stderr.txt`). `--mode accept-edits` works: file writes run without allow rules.
- From Talos runs (adt-5842; paths changed to `/work/issue-1`): a denied command's step ends `ERROR` with
  "permission check failed for unsandboxed ..." (`stream-command-denied.jsonl`); a denied read ends `DONE` with no
  output, and only the result's `denied_actions` says a read was refused (`stream-read-denied.jsonl`). Only a named
  rule per program works on a Team account (`command(*)`, `*`, `regex:` and `--dangerously-skip-permissions` don't),
  and a run's `--settings` permissions replace those in the global settings.json instead of adding to them.

### Workspace files

- `AGENTS.md` in the working folder is read, and so is an `always_on` rule in `.agents/rules/`.
- `.agents/mcp_config.json` brings up the gaia MCP server (`mcp(gaia/*)` needed to call it).
- `.agents/skills` **as a symlink to `.claude/skills` is not followed**: only agy's built-in skills were listed. A
  copied skill folder (`.agents/skills/run-tests/`) is loaded. Workspace preparation must copy the skill folders (or
  test per-skill links).
- `.agents/hooks.json` (a named hook with a `PreToolUse` group, `matcher: "*"`) runs for every tool; printing
  `{"decision": "deny", "reason": ...}` blocks it. The step ends `state: ERROR` with `tool_info.error` `{"type":
  "TOOL_ERROR", "message": "tool call denied by pre-tool hook: <reason>"}` and the run goes on
  (`stream-hook-deny.jsonl`). `hook-pretooluse-payload.json` shows the hook input (`toolCall.name`, `toolCall.args`,
  `transcriptPath`, `modelName`, camelCase keys).

### Streaming (`--output-format stream-json`)

- Events: `init` (with `conversation_id`, `cwd`, `tools`), then `step_update` with `step_index`, `state`
  (`ACTIVE`, `DONE`, `ERROR`), `step_type` (`user_input`, `agent_response`, `tool`), then one `result` event shaped
  like the JSON result.
- Text streams: an `agent_response` step sends many `ACTIVE` events with `text_delta` pieces, then `DONE` with the
  last piece (`stream-text-chunks.jsonl`). Thinking text is not streamed.
- **Tool steps are announced before they run**: in `stream-tool-allowed.jsonl` the `run_command` step's `ACTIVE`
  event (with `tool_info.parameters.CommandLine`) arrived 8 s before its `DONE` (`sleep 8`). So Nestor can show a
  tool call as it starts; ACP is not needed for that.
- Prompt on stdin: `agy -p= --input-format stream-json` with one `{"event":"user","message":{"content":...}}` line
  works and exits after the turn when stdin closes (`stream-stdin-input.jsonl`). A bare `-p` followed by another
  flag takes that flag as the prompt and fails with exit code 2 (`stdin-no-prompt-flag.stderr.txt`).

### Transcript

- `~/.gemini/antigravity-cli/brain/<conversation_id>/.system_generated/logs/transcript_full.jsonl` (also
  `transcript.jsonl`); the hook payload's `transcriptPath` names it. Each `PLANNER_RESPONSE` row has `model`,
  `input_tokens`, `cache_read_tokens` and `output_tokens` (`transcript-full.jsonl`), enough for the run's token
  stats.
