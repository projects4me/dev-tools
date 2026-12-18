"""The runtime-copy guard (runtime_hook.py) as an agy PreToolUse hook.

agy's hooks fail open: only `{"decision":"deny","reason":...}` on stdout blocks a call, an exit code does not. The
hook input is camelCase (`toolCall.name`, `toolCall.args`, `cwd`), so this maps agy's tools onto the Claude tool
names runtime_hook.verdict knows: the file tools check every string argument but the text ones as a path, `run_command` is a Bash
command. With a rules file (agy_guard.py) it also keeps the agent's denied paths and scoped writes. Every other call,
`finish` included, is allowed.
Run as a script by agy (`python agy_hook.py <runtime copy> [<rules file>]`, the hook input on stdin). Standard library
only.
"""

import json
import os
import shlex
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agy_guard  # noqa: E402
import runtime_hook  # noqa: E402

FILE_TOOLS = ("write_file", "write_to_file", "replace_file_content", "multi_replace_file_content", "sed_file",
              "notebook_edit")
CONTENT_KEYS = ("content", "replacement", "instruction", "description")   # arguments that hold text, not a path
COMMAND_TOOLS = {"run_command": "CommandLine"}


def verdict(call, cwd, runtime, rules=None):
    """The reason to deny an agy tool call (`toolCall` of the hook input), or None to let it through: the runtime
    copy's guard first, then the agent's `rules` (agy_guard.read_rules), when there are any."""
    reason = _runtime_verdict(call, cwd, runtime)
    if reason or rules is None:
        return reason
    return agy_guard.verdict(call, cwd, rules)


def _runtime_verdict(call, cwd, runtime):
    if not isinstance(call, dict) or not isinstance(call.get("args") or {}, dict):
        return "malformed tool call"
    name, args = call.get("name"), call.get("args") or {}
    if name in COMMAND_TOOLS:
        where = args.get("Cwd") if isinstance(args.get("Cwd"), str) and args.get("Cwd") else cwd
        return runtime_hook.verdict("Bash", {"command": args.get(COMMAND_TOOLS[name])}, where, runtime)
    if name in FILE_TOOLS:
        for key, value in args.items():
            if isinstance(value, str) and value and not any(k in key.lower() for k in CONTENT_KEYS):
                reason = runtime_hook.verdict("Edit", {"file_path": value}, cwd, runtime)
                if reason:
                    return reason
    return None


def command(runtime, python=None, rules=None):
    """The shell command that runs this hook for the runtime copy at `runtime`, with the agent's rules file."""
    script = Path(__file__).resolve()
    parts = (python or sys.executable, script, runtime) + ((rules,) if rules else ())
    return " ".join(shlex.quote(Path(p).as_posix()) for p in parts)


def main(argv):
    if len(argv) not in (2, 3):
        print("usage: agy_hook.py <runtime copy> [<rules file>]", file=sys.stderr)
        return 1
    try:
        data = json.load(sys.stdin)
        rules = agy_guard.read_rules(argv[2]) if len(argv) == 3 else None
        reason = verdict(data.get("toolCall") or {}, data.get("cwd") or os.getcwd(), argv[1], rules)
    except (OSError, ValueError, AttributeError) as error:  # fail closed: an unreadable call or rules file
        reason = f"agy hook could not read the tool call or its rules: {error}"
    print(json.dumps({"decision": "deny", "reason": reason} if reason else {}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
