"""The agent's tool rules that agy's --settings can't express, kept by the guard hook (agy_hook.py) instead.

agy's permission rules allow or deny programs and MCP tools, but not reading a path or editing only some files. So
Claude's `Read(<glob>)` denials and the write rules (a denied Write, Edit, MultiEdit or NotebookEdit, or an allow
scoped to paths such as `Edit(dev-tools/talos/state/nestor/map.md)`) become a rules file the hook checks on every
tool call. `PowerShell` has no agy tool, so a denial of it holds without a rule.

Globs follow Claude's: relative to the run folder (also matched against the workspace root, which the run folder's
links point into), `~/` for the home folder, `**` across folders, and a `/**` suffix also covering the folder itself.
Shell commands are not parsed for paths: agy's command allow-list limits what they can run. Paths are compared
case-sensitively, as on Linux (a case-insensitive file system could open a denied file under another case).
Standard library only: the hook imports this as a script.
"""

import json
import os
import re
from pathlib import Path

RULES_FILE = "talos-guard.json"     # in the run folder's .agents/
WRITES = {      # Claude write tool -> the agy tools that do it (agy's tool list: tests/fixtures/agy, init event)
    "Write": ("write_file", "write_to_file", "generate_image"),
    "Edit": ("replace_file_content", "multi_replace_file_content", "sed_file"),
    "NotebookEdit": ("notebook_edit", "notebook_execution"),
}
SAME_AS = {"MultiEdit": "Edit"}
NO_AGY_TOOL = {"PowerShell"}
READ = re.compile(r"Read\((.+)\)")
SCOPED = re.compile(r"(Write|Edit|MultiEdit|NotebookEdit)\((.+)\)")
PATH_KEYS = ("path", "file", "dir")             # an argument whose name has one of these holds a path
TEXT_KEYS = ("content", "replacement", "instruction", "description", "query", "pattern")


def covered(denied):
    """The denied tools the guard keeps (so agy runs without a rule for them)."""
    return [t for t in (str(t).strip() for t in denied or [])
            if READ.fullmatch(t) or t in NO_AGY_TOOL or SAME_AS.get(t, t) in WRITES]


def rules(allowed, denied):
    """The rules file's content for the agent's allowedTools and deniedTools: `readDeny` (globs) and `writeAllow`
    (Claude write tool -> the globs it may write; an empty list = none). A denied write tool may write nothing. An
    agent with a scoped allow (Edit(<path>)) may write only what it was allowed: every write tool it wasn't allowed
    outright is listed, with its scoped paths or none, since agy's accept-edits mode would let it through anywhere.
    Otherwise a write tool is not listed, so it is unrestricted (its permission comes from agy's --mode)."""
    allowed = [str(t).strip() for t in allowed or []]
    denied = [str(t).strip() for t in denied or []]
    read_deny = [m.group(1).strip() for m in (READ.fullmatch(t) for t in denied) if m]
    scoped_any = scoped_writes(allowed)
    write_allow = {}
    for tool in WRITES:
        names = {tool} | {k for k, v in SAME_AS.items() if v == tool}
        if names & set(denied):
            write_allow[tool] = []
        elif scoped_any and not names & set(allowed):
            write_allow[tool] = [m.group(2).strip() for m in (SCOPED.fullmatch(t) for t in allowed)
                                 if m and SAME_AS.get(m.group(1), m.group(1)) == tool]
    return {"readDeny": read_deny, "writeAllow": write_allow}


def scoped_writes(allowed):
    """True when the agent may write some paths only (an allow such as Edit(<path>)): agy then needs accept-edits
    mode, with the guard keeping the writes to those paths."""
    return any(SCOPED.fullmatch(str(t).strip()) for t in allowed or [])


def rules_path(folder):
    """Where a run folder's rules file is (the hook reads it, the engine's launch check looks for it)."""
    return Path(folder) / ".agents" / RULES_FILE


def write_rules(path, content, bases, aliases=None):
    """Write the rules file with the folders its relative globs are matched against (`bases`) and the folders a
    relative glob's first part also names (`aliases`: name -> folder, e.g. dev-tools -> the runtime copy the run
    folder's dev-tools link points at)."""
    Path(path).write_text(json.dumps({**content, "bases": [str(b) for b in bases],
                                      "aliases": {k: str(v) for k, v in (aliases or {}).items()}}, indent=2),
                          encoding="utf-8")


def read_rules(path):
    """The rules file's content; raises ValueError for one that isn't a whole rules file (the hook then denies)."""
    with open(path, encoding="utf-8") as f:
        content = json.load(f)
    if not isinstance(content, dict) or not all(isinstance(content.get(k), t) for k, t in
                                                (("readDeny", list), ("writeAllow", dict), ("bases", list))):
        raise ValueError(f"{path} is not a rules file (readDeny, writeAllow and bases)")
    return content


def _regex(glob):
    """A Claude path glob as a regex over '/'-separated paths."""
    out, i = "", 0
    if glob.endswith("/**"):
        return _regex(glob[:-3]) + "(?:/.*)?"
    while i < len(glob):
        if glob.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif glob.startswith("**", i):
            out, i = out + ".*", i + 2
        elif glob[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif glob[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(glob[i]), i + 1
    return out


def _relative(form, root):
    try:
        return form.relative_to(root).as_posix()
    except ValueError:
        return None


def _candidates(path, cwd, bases, aliases, real_only=False):
    """The forms of `path` a glob may name: relative to each base and alias and to home, and the whole path (for
    globs that start with ** or /). Read checks use the path as named and with links resolved; write checks
    (`real_only`) only the file the OS will open, so a lexical `..` past a link can't pass for an allowed path."""
    raw = Path(os.path.expanduser(path))
    absolute = raw if raw.is_absolute() else Path(cwd) / raw
    forms = {Path(os.path.realpath(absolute))} | (set() if real_only else {Path(os.path.normpath(absolute))})
    roots = [(None, Path(os.path.realpath(b))) for b in bases] + [(n, Path(os.path.realpath(t)))
                                                                  for n, t in (aliases or {}).items()]
    if not real_only:
        roots += [(None, Path(os.path.normpath(b))) for b in bases]
    found = set()
    for form in forms:
        found.add(("abs", form.as_posix().lstrip("/")))
        for name, root in roots:
            rel = _relative(form, root)
            if rel is not None:
                found.add(("rel", f"{name}/{rel}" if name else rel))
        home = _relative(form, Path(os.path.realpath(Path.home())))
        if home is not None:
            found.add(("home", home))
    return found


def matches(glob, path, cwd, bases, aliases=None, real_only=False):
    """True when `path` (as an agy tool names it, from `cwd`) is one the glob covers."""
    if glob.startswith("~/"):
        kinds, glob = {"home"}, glob[2:]
    elif glob.startswith("**"):
        kinds = {"abs", "rel"}
    elif glob.startswith("/"):
        kinds, glob = {"abs"}, glob.lstrip("/")
    else:
        kinds = {"rel"}
    pattern = re.compile(_regex(glob))
    return any(kind in kinds and pattern.fullmatch(form)
               for kind, form in _candidates(path, cwd, bases, aliases, real_only))


def _strings(value):
    """Every string in an argument value (lists and objects included)."""
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, (list, tuple)):
        return [s for v in value for s in _strings(v)]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v)]
    return []


def _paths(args):
    """The paths a tool call names: the strings in arguments whose name says path, file or dir (lists included),
    and any file:// URL in any argument (read_url_content, read_resource, the browser tools)."""
    found = []
    for key, value in args.items():
        k = key.lower()
        if any(p in k for p in PATH_KEYS) and not any(t in k for t in TEXT_KEYS):
            found += _strings(value)
    found += [v[len("file://"):] for v in _strings(args) if v.lower().startswith("file://")]
    return found


def verdict(call, cwd, content):
    """The reason to deny an agy tool call under the rules file's `content`, or None. A write tool is checked
    against writeAllow, every tool's paths against readDeny; run_command is left to agy's command rules."""
    name, args = call.get("name"), call.get("args") or {}
    if name == "run_command":
        return None
    if not isinstance(args, dict):
        return "malformed tool call"
    bases, aliases = content.get("bases") or [cwd], content.get("aliases") or {}
    paths = _paths(args)
    tool = next((t for t, agy in WRITES.items() if name in agy), None)
    if tool and tool in (content.get("writeAllow") or {}):
        allowed = content["writeAllow"][tool]
        if not paths:                   # nothing to check it against: a restricted write is not let through blind
            return f"{tool} ({name}) names no path the guard can check, and this agent may write " + (
                f"only {', '.join(allowed)}" if allowed else "nothing with it")
        for path in paths:
            if not any(matches(glob, path, cwd, bases, aliases, real_only=True) for glob in allowed):
                return f"{tool} of {path} is not allowed for this agent" + (
                    f" (only {', '.join(allowed)})" if allowed else "")
    for path in paths:
        for glob in content.get("readDeny") or []:
            if matches(glob, path, cwd, bases, aliases):
                return f"{path} is denied to this agent (Read({glob}))"
    return None
