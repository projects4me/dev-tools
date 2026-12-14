"""`ai ci-failures`: the failing tests of a failed GitHub Actions run, read from the whole `gh run view --log-failed`
output, not its tail. Testem prints each `not ok` where it happens and its summary doesn't repeat it, so a failure is
usually thousands of lines above the end; PHPUnit and api-tester failures scroll out too.

Found, each with its job and step: Testem and node:test `not ok` lines (with the message/actual/expected of their
YAML block), PHPUnit's numbered failures and errors (with their message), api-tester `FAIL` lines (with their
assertions), PHP fatal errors, the PHP diagnostics gate's verdict and ESLint / ember-template-lint errors. The line
patterns are `ai test`'s (logpatterns.py), so a failure is named as `ai test` names it.
"""

import json
import re

from .common import REPOS, ody, say
from .logpatterns import API_FAIL, EMBER_NOT_OK, EXAM_PREFIX, LINT_ERROR, NODE_NOT_OK, PHPUNIT_FAILURE

TIMESTAMP = re.compile(r"^﻿?\d{4}-\d\d-\d\dT[\d:.]+Z ?")      # GitHub's prefix on every log line
ANSI = re.compile(r"\x1b\[[0-9;]*m")
BLOCK_HEADER = re.compile(r"[>|][+-]?\d*")
TAP_KEYS = ("message", "actual", "expected", "error")
PHPUNIT_LIST = re.compile(r"^There (?:was|were) \d+ (?:failures?|errors?):$")
PHPUNIT_END = ("FAILURES!", "ERRORS!", "OK (", "Tests:")
PHP_FATAL = re.compile(r"^(?:PHP )?Fatal error: +(.+)$")
# deprecations-report.php --fail-on-gaia's verdict (the report itself goes to the step summary, not the log)
DIAGNOSTICS_GATE = re.compile(r"^(\d+ PHP deprecations? or warnings? in Gaia code: .*|Cannot read \S+)$")
LINT_FILE = re.compile(r"^(?:/|[\w.-]+/)\S*\.\w+$")              # ESLint / template-lint's file heading
CHECKOUT = re.compile(r"^/home/runner/work/[^/]+/[^/]+/")          # actions/checkout's path on the runner
SHOWN = 20              # failures returned; "total" counts all
DETAIL_LINES = 6
NAME_CHARS = 300
VALUE_CHARS = 300


def steps(log):
    """[(job, step, [lines])] of `gh run view --log-failed` output ("<job>\\t<step>\\t<timestamp> <text>" per
    line), in the order the steps first appear; timestamps and colour codes dropped."""
    found, index = [], {}
    for raw in (log or "").splitlines():
        parts = raw.split("\t", 2)
        if len(parts) < 3:
            continue
        job, step, text = parts
        if (job, step) not in index:
            index[(job, step)] = len(found)
            found.append((job, step, []))
        found[index[(job, step)]][2].append(ANSI.sub("", TIMESTAMP.sub("", text)))
    return found


def _indent(line):
    return len(line) - len(line.lstrip())


def _scalar(value):
    """A YAML value as written, minus a lone block-scalar header ("|", ">-", "|2"): "-1" stays "-1"."""
    value = value.strip()
    return "" if BLOCK_HEADER.fullmatch(value) else value


def tap_detail(lines, start):
    """The message, actual, expected and error of the TAP YAML block ("---" … "...") at lines[start], one
    'key: value' line each (a multi-line value joined with " / "), or "" when there is no block."""
    if start >= len(lines) or lines[start].strip() != "---":
        return ""
    body = []
    for line in lines[start + 1:]:
        if line.strip() == "...":
            break
        body.append(line)
    if not body:
        return ""
    keys, values, key = _indent(body[0]), {}, None
    for line in body:
        if _indent(line) <= keys and ":" in line:
            name, _, value = line.strip().partition(":")
            key = name if name in TAP_KEYS else None
            if key:
                values[key] = [_scalar(value)]
        elif key and line.strip():
            values[key].append(line.strip())
    return "\n".join(f"{k}: " + " / ".join(v for v in values[k] if v)[:VALUE_CHARS]
                     for k in TAP_KEYS if k in values)


def _following(lines, start, keep):
    """Up to DETAIL_LINES lines from lines[start] while keep(line) holds, stripped, joined with newlines."""
    picked = []
    for line in lines[start:]:
        if not keep(line) or len(picked) == DETAIL_LINES:
            break
        picked.append(line.strip())
    return "\n".join(picked)


def step_failures(lines):
    """[{"kind", "name", "detail"}] in one step's lines, in log order."""
    found, in_phpunit, path = [], False, None

    def add(kind, name, detail=""):
        found.append({"kind": kind, "name": name.strip()[:NAME_CHARS], "detail": detail})

    for i, line in enumerate(lines):
        ember = EMBER_NOT_OK.match(line)
        node = NODE_NOT_OK.match(line)
        if ember:
            add("ember", EXAM_PREFIX.sub("", ember.group(1).strip()), tap_detail(lines, i + 1))
        elif node:
            add("node-test", node.group(1), tap_detail(lines, i + 1))
        elif PHPUNIT_LIST.match(line):
            in_phpunit = True
        elif line.startswith(PHPUNIT_END):
            in_phpunit = False
        elif in_phpunit and PHPUNIT_FAILURE.match(line):
            add("phpunit", PHPUNIT_FAILURE.match(line).group(1), _following(lines, i + 1, lambda l: l.strip()))
        elif API_FAIL.match(line):
            add("api", API_FAIL.match(line).group(1), _following(lines, i + 1, lambda l: l.startswith("  - ")))
        elif PHP_FATAL.match(line):
            add("php-fatal", PHP_FATAL.match(line).group(1))
        elif DIAGNOSTICS_GATE.match(line):
            add("diagnostics", line)
        elif not line.strip():
            path = None             # a lint error row belongs to the file heading right above its block
        elif LINT_FILE.match(line):
            path = CHECKOUT.sub("", line)
        elif LINT_ERROR.match(line) and path:
            row, col, message, rule = LINT_ERROR.match(line).groups()
            add("lint", f"{path}:{row}:{col} {message}" + (f" ({rule})" if rule else ""))
    return found


def parse(log):
    """{"failures": [{"job", "step", "kind", "name", "detail"}] (the first SHOWN), "total": all found}."""
    found = [{"job": job, "step": step, **f} for job, step, lines in steps(log) for f in step_failures(lines)]
    return {"failures": found[:SHOWN], "total": len(found)}


def read_log(repo, run):
    """The failed steps' log of a workflow run, read with gh (as Agent Odysseus); gh masks secrets in it."""
    return ody(repo, "gh", "run", "view", str(run), "--repo", REPOS[repo], "--log-failed")


def cmd_ci_failures(args):
    result = {"repo": args.repo, "run": str(args.run), **parse(read_log(args.repo, args.run))}
    if args.json:
        say(json.dumps(result))
        return 0
    if not result["total"]:
        say("no failing test found in the log (a crash or a setup step: read the log's tail)")
        return 0
    for f in result["failures"]:
        say(f"{f['job']} / {f['step']}: {f['kind']} {f['name']}")
        for line in f["detail"].splitlines():
            say(f"    {line}")
    if result["total"] > len(result["failures"]):
        say(f"… {result['total'] - len(result['failures'])} more")
    return 0
