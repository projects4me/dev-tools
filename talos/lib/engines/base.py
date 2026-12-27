"""The Engine interface: what a launch site needs from the coding-agent CLI it runs."""


class Engine:
    """One coding-agent CLI. A launch site builds the argv with `command` (or `stream_command`), runs it through its
    Runner, then reads the run back through `result`, `usage` and `read_limit`; Talos finds the binary at start with
    `locate`. The result dict is the one policy.read_outcome reads (the `claude -p --output-format json` shape)."""
    name = ""
    label = ""                  # its name in log lines and comments (e.g. "Claude")
    needs_run_folder = False    # reads its setup (MCP servers, hooks) from the folder it runs in, not from flags
    folder_entries = ()         # the names prepare() writes into that folder, never links to the workspace's
    config_key = ""             # config.json key naming its binary (e.g. claudeBin)
    kinds = ("issues", "ideas", "events")   # the agent kinds (registry.py) it can run; an engine adds "orchestrator" with single_command
    local_only = False          # True = runs on this machine only (no container runner)
    names_sessions = False      # True = the CLI names a new session itself (Talos can't give it new_session_id)

    def locate(self, configured=None):
        """The binary to launch, as an object `os.fspath()` turns into its path now (configured = the config's
        path for it, or None to find it)."""
        raise NotImplementedError

    def command(self, binary, agent, model, session_id=None, **options):
        """The argv of a run to a structured outcome, resuming `session_id` (None = a new session); the prompt goes on
        stdin. `options` are runner.build_command's."""
        raise NotImplementedError

    def model(self, name):
        """The model the run uses for the agent's `name` (one of its model settings)."""
        return name

    def owns_model(self, name):
        """True when `name` (a run's model, as stored) is one only this engine runs (engines.owner)."""
        return False

    def describe_limits(self, limits):
        """The run's limits as the dispatcher's log line says them."""
        return limits.describe()

    def prepare(self, folder, agent, mcp=None, runtime=None):
        """Write what this CLI reads from the run `folder` before a run (`mcp`: the agent's MCP config file,
        `runtime`: the runtime copy the guard protects); Claude Code needs nothing there."""
        return None

    def launch(self, binary, agent, limits, session_id=None, on_session=None, workspace=None):
        """How runner.run starts and reads this CLI (a runner.Launch), or None for claude -p's way. `on_session(id)`
        is called once the run's session id is known, for a CLI that can't be given one up front; `workspace` is the
        run folder (prepare), None when the run has none."""
        return None

    def single_command(self, binary, model, limits, role_prompt, schema_file, program):
        """The argv of a run to a structured outcome that may start one program only (`program`, e.g. Agamemnon's
        `aga`) and has no MCP servers: a triage session. `schema_file` is the outcome schema's path; the prompt
        goes on stdin."""
        raise NotImplementedError

    def single_launch(self, binary, role_prompt, limits):
        """How runner.run starts and reads a single_command run (a runner.Launch), or None for claude -p's way."""
        return None

    def check(self, binary):
        """What `talos check` reports for the binary (e.g. its sign-in); raises when it can't run."""
        return str(binary)

    def stream_command(self, binary, agent, model, system_prompt, **options):
        """The argv of a streamed (ideas agent) run; `options` are ideas.stream.build_command's."""
        raise NotImplementedError

    def stream_events(self, raw):
        """The progress events (ideas/stream.py) for one line of a streamed run's output, parsed as JSON."""
        raise NotImplementedError

    def stream_parser(self):
        """A fresh line parser for one streamed run (a CLI whose events need state across lines keeps it in one)."""
        return self.stream_events

    def stream_stdin(self, prompt, system_prompt, resuming, agent=None):
        """What goes on stdin of a streamed run (`resuming` = it continues a session)."""
        return prompt

    def refused(self, result):
        """What a streamed run's result says the CLI refused, cutting the turn off, worded for the engineer and the
        agent; None when it didn't (Claude hands a refusal back to the model, which carries on)."""
        return None

    def denied_retry(self, agent, result):
        """The message that resumes a turn refused() cut off, or None."""
        return None

    def result(self, raw):
        """The run's result as the dict policy.read_outcome reads, from what the runner returned (None stays None)."""
        raise NotImplementedError

    def usage(self, session_id, since):
        """Token stats (runner.usage_since's keys) of what the session added at or after `since`."""
        raise NotImplementedError

    def transcript(self, session_id):
        """The session's live transcript file, or None."""
        raise NotImplementedError

    def recent_steps(self, path, count=10):
        """The transcript's last tool calls and messages, one short line each."""
        raise NotImplementedError

    def notional_cost(self, model, stats):
        """What a run's token `stats` would cost on `model`, for a CLI that reports no cost; None = unknown (a CLI
        that reports its cost needs none)."""
        return None

    def read_limit(self, result, now):
        """(True, reset_at) when the result is a usage or rate-limit stop, else (False, None)."""
        raise NotImplementedError
