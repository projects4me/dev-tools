"""Claude Code (`claude -p`) as an Engine. It wraps the code where it already lives: runner.py (argv, transcript,
usage), ideas/stream.py (streamed argv and events), policy.py (usage limits) and claude_cli.py (the binary).
The modules are looked up at call time, so a test that patches e.g. runner.build_command still takes effect."""

import json

from .. import policy, runner
from ..claude_cli import ClaudeCli
from ..ideas import stream
from .base import Engine


class ClaudeEngine(Engine):
    name = "claude"
    kinds = ("issues", "ideas", "events", "orchestrator")
    label = "Claude"
    config_key = "claudeBin"

    def locate(self, configured=None):
        return ClaudeCli(configured)

    def command(self, binary, agent, model, session_id=None, **options):
        return runner.build_command(binary, agent, model, session_id, **options)

    def single_command(self, binary, model, limits, role_prompt, schema_file, program):
        with open(schema_file, encoding="utf-8") as f:
            schema = json.dumps(json.load(f), separators=(",", ":"))
        cmd = [binary, "-p", "--model", model, "--output-format", "json", "--json-schema", schema,
               "--append-system-prompt", role_prompt, "--permission-mode", "dontAsk"]
        if limits.max_turns:
            cmd += ["--max-turns", str(limits.max_turns)]
        if limits.max_budget_usd:
            cmd += ["--max-budget-usd", str(limits.max_budget_usd)]
        return cmd + ["--tools", "Bash", "--allowedTools", f"Bash({program}:*)", "--strict-mcp-config"]

    def stream_command(self, binary, agent, model, system_prompt, workspace=None, **options):
        return stream.build_command(binary, agent, model, system_prompt, **options)

    def stream_events(self, raw):
        return stream.events(raw)

    def result(self, raw):
        return raw         # `claude -p --output-format json` is already the shape policy.read_outcome reads

    def usage(self, session_id, since):
        return runner.usage_since(runner.transcript(session_id), since)

    def transcript(self, session_id):
        return runner.transcript(session_id)

    def recent_steps(self, path, count=10):
        return runner.recent_steps(path, count)

    def read_limit(self, result, now):
        return policy.read_limit(result, now)
