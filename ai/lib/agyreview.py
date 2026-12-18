"""Run a one-shot read-only review on Google Antigravity and return its text answer: headless.py's counterpart for
`ai design-review --engine agy` (the agy process itself is agycli.py's).

agy has no --append-system-prompt or --tools, so the instructions go into a main agent written for the call
(`.agents/agents/<AGENT>.md` in a scratch folder agy runs in, found from its cwd) whose explicit `tools` list leaves
out the edit tools; its shell runs only the reading commands the --settings rules allow (agy denies any other, which
ends its turn). The workspace is added with --add-dir and read by absolute path.
"""

import json
import tempfile
from pathlib import Path, PurePosixPath

from . import agycli
from .common import AiError, say

AGENT = "ai-review"
READ_COMMANDS = ("cd", "pwd", "ls", "cat", "head", "tail", "wc", "grep")


def agent_text(instructions):
    """The one-shot reviewer: a main agent with read_file and a shell limited to READ_COMMANDS."""
    commands = ", ".join(f"`{c}`" for c in READ_COMMANDS)
    return (f"---\nname: {AGENT}\ndescription: \"One-shot read-only review for ai design-review\"\n"
            "mainAgent: true\nsubagent: false\ntools: [read_file, run_command]\n---\n\n"
            f"{instructions}\n\n## Your tools here\n\nYou run in a scratch folder: name every file by the absolute "
            f"path the prompt gives. Read files with read_file (ranges for large ones). Your shell runs only "
            f"{commands}; any other command is denied and ends the review without a report.\n")


def settings(workspace):
    """--settings: the reading commands and reads in the workspace, nothing else."""
    allow = [f"command({c})" for c in READ_COMMANDS]
    allow.append(f"read_file({PurePosixPath(str(workspace).replace(chr(92), '/'))})")
    return json.dumps({"permissions": {"allow": allow}}, separators=(",", ":"))


def arguments(workspace, minutes):
    """agy's arguments after the binary."""
    return ["-p=", "--input-format", "stream-json", "--output-format", "stream-json", "--agent", AGENT,
            "--add-dir", str(workspace), "--print-timeout", f"{minutes}m", "--settings", settings(workspace)]


def answer(stdout, stderr, returncode):
    """The review text of the run; AiError when it failed, gave no result, or a denied command left no report. A
    report with a denial is kept, the denial noted."""
    found = agycli.result(stdout, stderr, returncode)
    report = (found.get("response") or "").strip()
    denied = ", ".join(str(d.get("display_name") or d.get("action") or "?") if isinstance(d, dict) else str(d)
                       for d in found.get("denied_actions") or [])
    if denied and not report:
        raise AiError(f"agy denied {denied} (only reading commands are allowed) and gave no report; nothing recorded")
    if denied:
        say(f"note: agy denied {denied} during the review (only reading commands are allowed)")
    return report


def ask(prompt, instructions, workspace, timeout):
    """The answer to `prompt` from a read-only agy agent following `instructions`, with `workspace` readable.
    Raises subprocess.TimeoutExpired after `timeout` seconds (plus the grace), having stopped the whole tree."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        agents = Path(folder) / ".agents" / "agents"
        agents.mkdir(parents=True)
        (agents / f"{AGENT}.md").write_text(agent_text(instructions), encoding="utf-8")
        out, err, code = agycli.run(arguments(workspace, max(1, timeout // 60)), folder, prompt, timeout)
    return answer(out, err, code)
