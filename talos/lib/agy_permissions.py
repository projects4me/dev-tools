"""The agy permission profile: the allow rules an agy run gets on top of those translated from allowedTools.

On a Gemini Team account agy runs a shell command only when a named rule matches each program in it (`command(ls)`;
pipes and `&&` chains work when every part matches). No wildcard works (`command(*)`, `*`, `command(regex:.*)`,
`unsandboxed(*)`), nor `--dangerously-skip-permissions`. A read outside the run folder, which includes the folder's
links to the workspace's .claude and the runtime copy, needs a `read_file(<path>)` rule. Claude's `auto` mode let
the same runs use ordinary commands without rules, so Claude's allowedTools say little about what an agy run needs.

The lists come from an inventory of Talos' Claude runs (adt-5842: 1,133 transcripts, 361 issues; `talos
permissions` re-runs it, lib/permission_inventory.py). Every agy run may read the workspace and the temp folder
and name its own project-tool rules by any path (`../dev-tools/ai/ai kb`); only issues agents, which build and
ship code, get the programs, git, docker and the project tools; an ideas agent keeps its narrow allowedTools.
`engines.agy.allowCommands` in agent.json or agent.local.json adds programs. Writes need no rule in accept-edits
mode, outside the run folder too; the guard hook still keeps runs off the runtime copy.
"""

import json
from pathlib import PurePosixPath

COMMANDS = (
    # reading and searching
    "cat", "head", "tail", "grep", "egrep", "rg", "sed", "awk", "cut", "tr", "sort", "uniq", "wc", "find", "ls",
    "diff", "cmp", "paste", "od", "xxd", "base64", "file", "stat", "du", "df", "realpath", "dirname", "basename",
    "seq", "date", "jq", "tee", "xargs",
    # the shell's own
    "cd", "pwd", "echo", "printf", "test", "[", "true", "false", "export", "set", "env", "which", "type", "command",
    "sleep", "wait", "timeout", "nohup", "setsid", "mktemp",
    # files
    "mkdir", "cp", "mv", "rm", "rmdir", "touch", "ln", "chmod", "tar", "gzip",
    # languages and package tools
    "python3", "python", "node", "npx", "npm", "php", "composer", "perl", "bash", "sh", "helm",
    # network, processes, the machine (allowed on purpose, adt-5842)
    "curl", "ps", "pgrep", "pkill", "kill", "id", "uptime", "free", "nproc", "getent", "ss", "pstree", "logger",
)
# git's own subcommands; `git -C <repo> ...` is how runs reach the issue's repo from the run folder. Pushing goes
# through the odysseus wrapper (run folders have no GitHub token of their own).
GIT = ("git -C", "git -c", "git status", "git diff", "git log", "git show", "git branch", "git fetch", "git stash",
       "git checkout", "git switch", "git restore", "git merge", "git merge-base", "git merge-file", "git rebase",
       "git add", "git rm", "git mv", "git reset", "git apply", "git grep", "git blame", "git ls-files", "git ls-tree",
       "git ls-remote", "git rev-parse", "git rev-list", "git for-each-ref", "git check-ignore", "git remote",
       "git worktree", "git tag", "git archive", "git config", "git reflog", "git commit")
DOCKER = ("docker ps", "docker logs", "docker inspect", "docker images")        # read-only
PROJECT_TOOLS = ("dev-tools/ai/ai", "dev-tools/installer/p4m", "dev-tools/odysseus/odysseus", "dev-tools/talos/talos")
DENIAL_WORDS = ("denied", "permission")


def tool_forms(tool, workspace):
    """The ways runs name a project tool: from the run folder, from a repo or deeper (../), from dev-tools/
    (ai/ai, ./ai) and by absolute path. agy matches rules word by word, so each form is its own rule."""
    rel = PurePosixPath(tool)
    inner = PurePosixPath(*rel.parts[1:])
    forms = [str(rel), f"./{rel}"] + [f"{'../' * up}{rel}" for up in (1, 2, 3)]
    forms += [str(inner), f"../{inner}", f"./{rel.name}", f"{PurePosixPath(workspace).as_posix()}/{rel}"]
    return forms


def rules(workspace, temp, own=(), coding=False, extra=()):
    """The profile's allow rules. Always: reads anywhere in the workspace and the temp folder, the other path forms
    of the agent's own project-tool command prefixes (`own`, e.g. "dev-tools/ai/ai kb") and the `extra` programs.
    With `coding` (issues agents): the programs, git, read-only docker and every form of the project tools."""
    workspace = PurePosixPath(str(workspace).replace("\\", "/"))
    commands = list(COMMANDS) + list(GIT) + list(DOCKER) if coding else []
    commands += list(extra)
    tools = PROJECT_TOOLS if coding else ()
    commands += [form for tool in tools for form in tool_forms(tool, workspace)]
    for prefix in own:
        tool = next((t for t in PROJECT_TOOLS if prefix == t or prefix.startswith(f"{t} ")), None)
        if tool and tool not in tools:
            commands += [form + prefix[len(tool):] for form in tool_forms(tool, workspace)]
    out = [f"command({c})" for c in commands]
    out += [f"read_file({workspace})", f"read_file({str(temp).replace(chr(92), '/')})"]
    return list(dict.fromkeys(out))


def allows(rule_list, command_line):
    """Whether agy's word-by-word prefix match lets `command_line` (one simple command) run under `rule_list`."""
    words = command_line.split()
    for rule in rule_list:
        if rule.startswith("command(") and rule.endswith(")"):
            prefix = rule[len("command("):-1].split()
            if prefix and words[:len(prefix)] == prefix:
                return True
    return False


def denied_steps(stdout):
    """What agy refused, from the stream: e.g. ['run_command: docker run x', 'read_file: /home/u/x'], in order,
    without repeats. A denied command ends its step ERROR with a permission message; a denied read ends DONE with
    no output, so for a denied action (the result's `denied_actions`) with no ERROR step the last step of that tool
    that gave no output is named."""
    events = []
    for line in (stdout or "").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    steps = [e["step_update"] for e in events if isinstance(e.get("step_update"), dict)
             and e["step_update"].get("step_type") == "tool" and e["step_update"].get("state") in ("DONE", "ERROR")]
    found = [step for step in steps if step.get("state") == "ERROR" and any(
        word in str(((step.get("tool_info") or {}).get("error") or {}).get("message") or "").lower()
        for word in DENIAL_WORDS)]
    actions = [str(d.get("action") or "") for e in events if isinstance(e.get("result"), dict)
               for d in e["result"].get("denied_actions") or [] if isinstance(d, dict)]
    for action in filter(None, actions):
        if any(action in tool_name(step) for step in found):
            continue
        silent = [s for s in steps if action in tool_name(s) and s.get("state") == "DONE"
                  and (s.get("tool_info") or {}).get("output") is None]
        if silent:
            found.append(silent[-1])
    out = []
    for step in sorted(found, key=lambda s: steps.index(s)):
        params = (step.get("tool_info") or {}).get("parameters") or {}
        target = params.get("CommandLine") or params.get("Path") or params.get("AbsolutePath") or ""
        text = f"{tool_name(step)}: {str(target)[:200]}".rstrip(": ")
        if text not in out:
            out.append(text)
    return out


def tool_name(step):
    return str(step.get("tool_name") or (step.get("tool_info") or {}).get("name") or "tool")
