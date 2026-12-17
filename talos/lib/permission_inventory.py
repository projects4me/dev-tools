"""What Talos' Claude runs actually used, from their transcripts: the programs in their shell commands and the files
they reached outside the run folder. `talos permissions` prints it against the agy profile (agy_permissions.py),
so a program agents started using shows up before an agy run is blocked on it."""

import collections
import json
import re
import shlex
import shutil
from dataclasses import dataclass, field
from pathlib import Path

SEPARATORS = re.compile(r"\|\||&&|;|\||\n|\$\(|`")
HEREDOC = re.compile(r"<<-?\s*['\"]?(\w+)['\"]?.*?\n\1\b", re.S)
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
PROGRAM = re.compile(r"[A-Za-z0-9_./\[-]+")
WRAPPERS = {"sudo", "time", "nohup", "exec", "env", "then", "do", "else", "!", "{", "}", "("}
KEYWORDS = {"if", "fi", "for", "while", "until", "done", "case", "esac", "in", "elif", "function"}
BUILTINS = {"cd", "echo", "printf", "test", "[", "true", "false", "pwd", "export", "source", ".", "read", "set",
            "unset", "shift", "return", "exit", "eval", "type", "command", "wait", "trap", "local", "declare", "let"}
SUBCOMMANDS = {"git", "docker"}        # counted by subcommand, as the agy rules allow them
FILE_TOOLS = {"Read", "Edit", "Write", "MultiEdit", "NotebookEdit", "Grep", "Glob"}
RUN_FOLDER = re.compile(r"runs-issue-(\d+)")


@dataclass
class Inventory:
    transcripts: int = 0
    programs: collections.Counter = field(default_factory=collections.Counter)    # program -> uses
    issues: dict = field(default_factory=lambda: collections.defaultdict(set))    # program -> issue numbers
    examples: dict = field(default_factory=dict)                                   # program -> one command line
    outside: collections.Counter = field(default_factory=collections.Counter)      # (tool, top folder) -> uses
    mcp: collections.Counter = field(default_factory=collections.Counter)


def simple_commands(line):
    """The word lists of the simple commands in a shell line: split at pipes, &&, ||, ;, & and $( (not inside
    quotes), heredoc bodies dropped, leading assignments and wrappers (sudo, env, nohup, timeout N) skipped."""
    for words in split_line(HEREDOC.sub(" ", line or "")):
        while words and (ASSIGNMENT.match(words[0]) or words[0] in WRAPPERS or words[0] == "timeout"):
            words = words[2:] if words[0] == "timeout" else words[1:]
        if words and words[0] not in KEYWORDS:
            yield words


def split_line(text):
    """The line's simple commands as word lists; a line shlex can't read (an open quote) is split roughly."""
    text = text.replace("$(", " ( ").replace("`", " ( ").replace("\n", " ; ")
    lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = "#"
    try:
        tokens = list(lexer)
    except ValueError:
        return [part.split() for part in SEPARATORS.split(text)]
    commands, words, target = [], [], False
    for token in tokens:
        if token and set(token) & set("<>") and set(token) <= set("<>&|"):      # a redirection: skip its target
            target = True
        elif token and set(token) <= set("|&;()"):
            commands.append(words)
            words, target = [], False
        elif target:
            target = False
        else:
            words.append(token)
    return commands + [words]


def is_program(name, which=shutil.which):
    """A real program: a shell builtin, a path to a project tool, or a name found on PATH."""
    if not PROGRAM.fullmatch(name):
        return False
    return name in BUILTINS or ("/" in name and not name.endswith("/")) or bool(which(name))


def place(path, run, links):
    """('link', name) for a path through one of the run folder's links, ('outside', top folders) for a path out of
    the run folder, else None."""
    if not isinstance(path, str) or not path.startswith("/"):
        return None
    if path.startswith(f"{run}/"):
        top = path[len(run) + 1:].split("/", 1)[0]
        return ("link", top) if top in links else None
    return ("outside", "/" + "/".join(path.strip("/").split("/")[:3]))


def scan(projects, workspace, links=(".claude", ".dev-tools-runtime", "dev-tools"), which=shutil.which):
    """The inventory of every Talos run transcript under `projects` (Claude's ~/.claude/projects)."""
    inv = Inventory()
    for transcript in sorted(Path(projects).glob("*runs-issue-*/*.jsonl")):
        match = RUN_FOLDER.search(transcript.parent.name)
        issue = match.group(1) if match else "?"
        run = f"{Path(workspace).as_posix()}/.runs/issue-{issue}"
        inv.transcripts += 1
        with open(transcript, encoding="utf-8", errors="replace") as f:
            for line in f:
                for name, args in tool_calls(line):
                    record(inv, name, args, issue, run, links, which)
    return inv


def tool_calls(line):
    """(name, input) of each tool call in one transcript line."""
    try:
        row = json.loads(line)
    except ValueError:
        return []
    if not isinstance(row, dict) or row.get("type") != "assistant":
        return []
    content = (row.get("message") or {}).get("content") or []
    return [(b.get("name", ""), b.get("input") or {}) for b in content
            if isinstance(b, dict) and b.get("type") == "tool_use"]


def record(inv, name, args, issue, run, links, which):
    if name == "Bash":
        for words in simple_commands(args.get("command", "")):
            if not is_program(words[0], which):
                continue
            key = " ".join(words[:2]) if words[0] in SUBCOMMANDS and len(words) > 1 else words[0]
            inv.programs[key] += 1
            inv.issues[key].add(issue)
            inv.examples.setdefault(key, " ".join(words)[:100])
    elif name in FILE_TOOLS:
        where = place(args.get("file_path") or args.get("path") or args.get("notebook_path"), run, links)
        if where:
            inv.outside[(name, *where)] += 1
    elif name.startswith("mcp__"):
        inv.mcp[name] += 1


def report(inv, allowed, min_issues=2):
    """Text lines: each program used in at least `min_issues` issues, marked by whether `allowed(program)` lets
    agy run it, then the file tools' places outside the run folder and the MCP tools."""
    lines = [f"{inv.transcripts} transcripts; programs used in {min_issues}+ issues ('-' = no agy rule):"]
    for program, uses in inv.programs.most_common():
        count = len(inv.issues[program])
        if count >= min_issues:
            mark = "+" if allowed(program) else "-"
            lines.append(f"  {mark} {program:32} {uses:6} uses  {count:4} issues  e.g. {inv.examples[program]}")
    lines.append("file tools outside the run folder (tool, kind, place, uses):")
    lines += [f"  {tool:6} {kind:7} {where:40} {uses}" for (tool, kind, where), uses in inv.outside.most_common(30)]
    lines.append("MCP tools: " + (", ".join(f"{n} {c}" for n, c in inv.mcp.most_common()) or "none"))
    return lines
