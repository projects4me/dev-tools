"""The Engine interface: what a launch site needs from the coding-agent CLI it runs."""


class Engine:
    """One coding-agent CLI. A launch site builds the argv with `command` (or `stream_command`), runs it through its
    Runner, then reads the run back through `result`, `usage` and `read_limit`; Talos finds the binary at start with
    `locate`. The result dict is the one policy.read_outcome reads (the `claude -p --output-format json` shape)."""
    name = ""

    def locate(self, configured=None):
        """The binary to launch, as an object `os.fspath()` turns into its path now (configured = the config's
        path for it, or None to find it)."""
        raise NotImplementedError

    def command(self, binary, agent, model, session_id=None, **options):
        """The argv of a run to a structured outcome, resuming `session_id` (None = a new session); the prompt goes on
        stdin. `options` are runner.build_command's."""
        raise NotImplementedError

    def stream_command(self, binary, agent, model, system_prompt, **options):
        """The argv of a streamed (ideas agent) run; `options` are ideas.stream.build_command's."""
        raise NotImplementedError

    def stream_events(self, raw):
        """The progress events (ideas/stream.py) for one line of a streamed run's output, parsed as JSON."""
        raise NotImplementedError

    def result(self, raw):
        """The run's result as the dict policy.read_outcome reads, from what the runner returned (None stays None)."""
        raise NotImplementedError

    def usage(self, session_id, since):
        """Token stats (runner.usage_since's keys) of what the session added at or after `since`."""
        raise NotImplementedError

    def read_limit(self, result, now):
        """(True, reset_at) when the result is a usage or rate-limit stop, else (False, None)."""
        raise NotImplementedError
