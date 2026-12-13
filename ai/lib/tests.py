"""Run a repo's test suites against the workspace checkout and print only summaries and new failures.

- Suites run through `p4m test`, which uses a container serving this checkout (never another folder's).
- A failure is "known" if it is in config.json knownFailures or failed on the base commit too (the
  name-based baseline, see baseline.py); anything else is unexpected.
- A suite passes only if every failure is known AND its exit code is explained by them: a crash, a parse
  miss or a targeted run that executed no test is a failure.
- `--changed` runs only the tests mapped from the branch's changed files (testmap.py); `ai ship` still
  needs a full run on the final tree (results.py).
- Raw output goes to dev-tools/ai/state/test-<repo>-<suite>.log (-issue-N in a Talos run's own checkout).
"""

import json
import re
import os
import shlex
import signal
import subprocess
import sys
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import basebugs, baseline, branchflaky, flaky, results, testmap
from .common import (STATE_DIR, WORKSPACE, AiError, announce_checkout, base_branch, checkout_state_file, config,
                     git, kill_tree, p4m, repo_dir, require_matching_workspace, say)

PHPUNIT_EXCLUDED_GROUPS = ("quarantine",)       # as Gaia CI: tests that have their own bug issue


@dataclass
class SuiteResult:
    suite: str
    summary: str
    failures: list = field(default_factory=list)
    log: Path = None
    rc: int = 0
    failed_count: int = None     # failures the runner itself reported, when it reports a count
    ran: int = None              # tests executed, when known
    skipped: bool = False        # not run on purpose (e.g. a folder this checkout doesn't have): neither pass nor fail
    interrupted: bool = False    # killed mid-run (out of memory, container stopped): no verdict, run it again


def _run_logged(name, cmd, cwd=WORKSPACE, stdin=None):
    """Run cmd, writing its output to the log as it arrives (a hung run still leaves a readable log)."""
    STATE_DIR.mkdir(exist_ok=True)
    log = checkout_state_file(f"test-{name}", ".log")
    chunks = []
    with open(log, "w", encoding="utf-8") as f, subprocess.Popen(
            cmd, cwd=cwd, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            encoding="utf-8", errors="replace", bufsize=1,
            start_new_session=(os.name != "nt")) as proc:   # own group, so kill_tree can killpg it
        try:
            for line in proc.stdout:
                chunks.append(line)
                f.write(line)
                f.flush()
        except BaseException:        # interrupted or terminated: don't leave an orphan holding the test lock
            kill_tree(proc.pid)
            raise
    return proc.returncode, "".join(chunks), log


@contextmanager
def terminate_as_interrupt():
    """Within the block, SIGTERM / SIGBREAK raise KeyboardInterrupt, so the run's `finally` cleanup and
    kill_tree happen. The previous handlers are restored after it (a caller such as `ai ship` keeps its own)."""
    def handler(signum, frame):
        raise KeyboardInterrupt
    previous = {}
    for name in ("SIGTERM", "SIGBREAK"):
        if hasattr(signal, name):
            sig = getattr(signal, name)
            try:
                previous[sig] = signal.signal(sig, handler)
            except ValueError:       # not the main thread
                pass
    try:
        yield
    finally:
        for sig, old_handler in previous.items():
            signal.signal(sig, old_handler)


def bad_filter(value):
    """Why a filter looks like a Git Bash-converted Windows path (so it would match nothing), or None."""
    if re.match(r"^[A-Za-z]:[/\\]", value) or "Program Files" in value:
        return (f"--filter {value!r} looks like a Windows path: Git Bash rewrote the leading / of a /regex/ "
                "filter. Run it through dev-tools/ai/ai (which turns that off) or use a plain-text filter.")
    return None


def _p4m(*args):
    return p4m(*args)


def _tag(src, slot=None):
    """Log-name suffix, so a baseline run, or a run in another test slot, doesn't overwrite this run's log."""
    return ("-baseline" if baseline.BASELINE_DIR in Path(src).resolve().parents else "") \
        + (f"-slot{slot}" if slot else "")


def slot_of(args):
    """The test slot to run in: --slot, else the one Talos leased for this run (P4M_TEST_SLOT), else none."""
    slot = getattr(args, "slot", None)
    if slot is None and os.environ.get("P4M_TEST_SLOT", "").isdigit():
        slot = int(os.environ["P4M_TEST_SLOT"])
    return slot


def _slot_args(slot):
    return ["--slot", str(slot)] if slot else []


def _int(m):
    return int(m.group(1)) if m else None


# --- suites --------------------------------------------------------------------------------------

def phpunit_args(src, slot=None):
    """`p4m test phpunit` arguments: the whole tests/phpunit.xml suite minus the groups CI excludes."""
    return ["--src", str(src), *_slot_args(slot),
            *(a for g in PHPUNIT_EXCLUDED_GROUPS for a in ("--exclude-group", g))]


# p4m's error when the checkout couldn't be copied into the test container (installer/p4m.py _recopy_gaia)
SETUP_FAILED = re.compile(r"setup failed: (.+)")


def no_summary(out):
    """What a suite that printed no summary reports: `setup failed: <why>` when p4m couldn't prepare the container
    (not a test result), else `no summary`."""
    m = SETUP_FAILED.search(out)
    return f"setup failed: {m.group(1).strip()} (see log)" if m else "no summary (see log)"


def setup_failed(summary):
    """Whether a suite's summary says its container couldn't be prepared (no tests ran)."""
    return "setup failed: " in summary


def phpunit(src, slot=None):
    code, out, log = _run_logged(f"gaia-phpunit{_tag(src, slot)}", _p4m("test", "phpunit", *phpunit_args(src, slot)))
    summary = next((l.strip() for l in reversed(out.splitlines())
                    if l.startswith(("OK (", "Tests:", "FAILURES!", "ERRORS!"))), None) or no_summary(out)
    failures = re.findall(r"^\d+\) (\S+)", out, flags=re.M)
    ran, failed = parse_phpunit_counts(summary)
    php = re.search(r"runs PHP (\d[\d.]*)", out)
    return SuiteResult("phpunit", f"phpunit: {summary}" + (f" (PHP {php.group(1)})" if php else ""), failures, log, code, failed, ran)


def parse_phpunit_counts(summary):
    """(tests run, errors + failures) from PHPUnit's last line, or (None, None)."""
    ok = re.match(r"OK \((\d+) tests?", summary)
    if ok:
        return int(ok.group(1)), 0
    tests = re.search(r"Tests: (\d+)", summary)
    if not tests:
        return None, None
    bad = sum(int(m.group(1)) for k in ("Errors", "Failures") for m in [re.search(rf"{k}: (\d+)", summary)] if m)
    return int(tests.group(1)), bad


# Gaia CI's PHP diagnostics gate (`p4m test diagnostics`): deprecations-report.php's markdown
DIAGNOSTICS_TOTALS = re.compile(r"^(\d+) entries: (\d+) in Gaia code, (\d+) in vendor\.$", re.M)
DIAGNOSTICS_GROUP = re.compile(r"^### (.+?) x\d+: (.*)$")
DIAGNOSTICS_MISSING = re.compile(r"^Cannot read (\S+)", re.M)
DIAGNOSTICS_ROW = re.compile(r"^\| (.+?) \| \d+ \|$")
GAIA_ROOT = "/var/www/html/"
DIAGNOSTICS_SHOWN = 5
DIAGNOSTICS_DOC = "gaia/docs/dev/php-diagnostics-gate.md"


def parse_diagnostics(out):
    """(entries in Gaia code, in vendor, ['file:line Level: pattern' per Gaia location]) from the report, or None
    when it printed no totals."""
    totals = DIAGNOSTICS_TOTALS.search(out)
    if not totals:
        return None
    failures, in_gaia, group = [], False, None
    for line in out.splitlines():
        if line.startswith("## "):
            in_gaia = line == "## Gaia code"
            continue
        if not in_gaia:
            continue
        g = DIAGNOSTICS_GROUP.match(line)
        if g:
            group = f"{g.group(1)}: {g.group(2)}"
            continue
        row = DIAGNOSTICS_ROW.match(line)
        if row and group and row.group(1) != "Location":
            name = f"{row.group(1).removeprefix(GAIA_ROOT).removeprefix('./')} {group}"
            if name not in failures:        # php -l's CLI logs a file twice: as ./path and as /var/www/html/path
                failures.append(name)
    return int(totals.group(2)), int(totals.group(3)), failures


def diagnostics(src, slot=None):
    """CI's PHP diagnostics gate on the logs this run's api and phpunit wrote in the container (the prepared api run
    empties them first), plus php -l: any deprecation or warning in Gaia code fails, vendor's don't; nothing is
    baselined (dev has none)."""
    code, out, log = _run_logged(f"gaia-diagnostics{_tag(src, slot)}",
                                 _p4m("test", "diagnostics", "--src", str(src), *_slot_args(slot)))
    parsed = parse_diagnostics(out)
    missing = DIAGNOSTICS_MISSING.search(out)
    if parsed is None and missing:
        return SuiteResult("diagnostics", f"diagnostics: {missing.group(1)} is missing: the api and phpunit runs write "
                                          "it; run the whole `ai test gaia`", [], log, code or 1)
    if parsed is None:
        return SuiteResult("diagnostics", no_summary(out), [], log, code)
    gaia, vendor, failures = parsed
    if not gaia:
        return SuiteResult("diagnostics", f"diagnostics: OK, no PHP deprecation or warning in Gaia code "
                                          f"({vendor} in vendor, not gated)", [], log, code, 0)
    lines = [f"diagnostics: {gaia} PHP deprecation(s) or warning(s) in Gaia code: CI's gate fails"]
    lines += [f"  {f}" for f in failures[:DIAGNOSTICS_SHOWN]]
    if len(failures) > DIAGNOSTICS_SHOWN:
        lines.append(f"  … {len(failures) - DIAGNOSTICS_SHOWN} more (see log)")
    lines.append(f"from PHPUnit, the api run and php -l; how to reproduce: {DIAGNOSTICS_DOC}")
    return SuiteResult("diagnostics", "\n".join(lines), failures, log, code or 1, len(failures))


API_MODES = ["backend", "acl", "client"]
SEARCH_CATALOG = "tools/api-tester/apis/search.json"


def api_modes(src, api_filter=None):
    """(the api-tester modes to run on checkout `src`, a note when one is skipped): search only where the
    checkout has its catalog (older branches don't), and with a filter only when the filter names search."""
    if api_filter and "search" not in api_filter:
        return list(API_MODES), None
    if (Path(src) / SEARCH_CATALOG).exists():
        return [*API_MODES, "search"], None
    return list(API_MODES), "api search: skipped (this checkout has no search mode)"


def api_summary_lines(modes, summaries):
    """One `api <mode>: …` line per Summary the run printed (named by mode when there is one per mode)."""
    names = modes if len(summaries) == len(modes) else [f"run {i + 1}" for i in range(len(summaries))]
    return [f"api {m}: {p} passed, {f} failed, {s} skipped" for m, (p, f, s) in zip(names, summaries)]


def api(src, api_filter=None, prepare=True, slot=None):
    modes, note = api_modes(src, api_filter)
    cmd = _p4m("test", "api", *(["--prepare"] if prepare else []), "--mode", ",".join(modes), "--src", str(src),
               *_slot_args(slot))
    if not _tag(src) and testmap.backend_catalog_stale(
            testmap.changed_files(src, f"origin/{base_branch('gaia')}")):
        cmd += ["--regenerate-backend"]
    if api_filter:
        cmd += ["--filter", api_filter]
    code, out, log = _run_logged(f"gaia-api{_tag(src, slot)}", cmd)
    summaries = re.findall(r"^Summary: (\d+) passed, (\d+) failed, (\d+) skipped", out, flags=re.M)
    lines = api_summary_lines(modes, summaries) + ([note] if note else [])
    failed = sum(int(f) for _, f, _ in summaries) if summaries else None
    ran = sum(int(p) + int(f) for p, f, _ in summaries) if summaries else None
    return SuiteResult("api", "\n".join(lines) or f"api: {no_summary(out)}",
                       re.findall(r"^FAIL (\S+)", out, flags=re.M), log, code, failed, ran)


# "p4m: killed [oom|stopped|killed]: ...": printed by p4m test ember (installer/testenv.py KILLED_LINE)
KILLED_MARKER = re.compile(r"^p4m: killed \[(\w+)\]:", re.M)
# ember exam prefixes failure names with partition / browser; strip it so names match a plain run
EXAM_PREFIX = re.compile(r"^(?:Exam Partition \d+ - )?(?:Browser Id \d+ - )?")
KILLED_CAUSES = {"oom": "out of memory (limit: PROMETHEUS_TEST_MEMORY in p4m.env)",
                 "stopped": "the test container was stopped during the run",
                 "killed": "SIGKILL, not from the out-of-memory killer"}


# printed by p4m test lint|ember before the run (installer/devmerge.py): the dev commit the source was merged with
MERGE_LINE = re.compile(r"^p4m: (merged with \S+ \S+(?: \[stale: fetch failed\])?|not merged with dev: .*)", re.M)
CONFLICT_LINE = re.compile(r"^p4m: (conflicts with dev: .*)$", re.M)


def _dev_merge(out):
    """(' (merged with origin/dev <sha>)' to add to a summary, or '', the conflict message or None)."""
    conflict = CONFLICT_LINE.search(out)
    merged = MERGE_LINE.search(out)
    return (f" ({merged.group(1)})" if merged else ""), (conflict.group(1) if conflict else None)


def ember(src, qunit_filter=None):
    cmd = _p4m("test", "ember", "--src", str(src))
    if qunit_filter:
        cmd += ["--filter", qunit_filter]
    code, out, log = _run_logged(f"prometheus-ember{_tag(src)}", cmd)
    merged, conflict = _dev_merge(out)
    if conflict:
        return SuiteResult("ember", f"ember: {conflict}; not a test result", [], log, code or 1)
    passed = _int(re.search(r"^# pass\s+(\d+)", out, flags=re.M))
    failed = _int(re.search(r"^# fail\s+(\d+)", out, flags=re.M))
    # "not ok 340 Chrome 97.0 - [41 ms] - Integration | Component | role/card: it renders"
    failures = [EXAM_PREFIX.sub("", m.strip())
                for m in re.findall(r"^not ok \d+ .*? - (?:\[[^\]]*\] - )?(.*)$", out, flags=re.M)]
    killed = KILLED_MARKER.search(out)
    if killed:
        # the partial results say nothing: never a pass, never matched against known failures
        cause = KILLED_CAUSES.get(killed.group(1), killed.group(1))
        return SuiteResult("ember", f"ember: killed: {cause}; not a test result: run it again",
                           [], log, code or 137, interrupted=True)
    if "No tests matched the filter" in out:
        return SuiteResult("ember", "ember: the filter matched no test (see log)", [], log, code or 1, None, 0)
    if passed is None and failed is None:
        tail = "\n".join(out.strip().splitlines()[-6:])
        return SuiteResult("ember", f"no summary (see log)\n{tail}", failures, log, code)
    return SuiteResult("ember", f"ember: pass {passed}, fail {failed}{merged}", failures, log, code, failed,
                       (passed or 0) + (failed or 0))


# "== lint:js (exit 1)": header printed by p4m test lint before each script's output
LINT_HEADER = re.compile(r"^== ([\w:-]+) \(exit (\d+)\)$")
# "  12:3  error  message  rule" (ESLint stylish and ember-template-lint's default formatter)
LINT_ERROR = re.compile(r"^\s+(\d+|-):(\d+|-)\s+error\s+(.*?)(?:\s{2,}(\S+))?\s*$")
LINT_ROOT = "/prometheus/"
LINT_PRUNE = "p4m test lint --prune"
LINT_STYLES_FIX = "p4m test lint --styles"
# node:test (test:lint-rules, test:lint-styles): "not ok 3 - name"; lint:styles: "  file: problem" lines
NODE_NOT_OK = re.compile(r"^\s*not ok \d+ - (.*?)\s*$")
STYLE_SCRIPT = "lint:styles"
STYLE_NOISE = ("npm", ">", "lint:styles:")     # not problem lines: npm banners and the summary
LINT_SHOWN = 5
LINT_TODO_RULE = re.compile(r"passes `([^`]+)` rule")


def _lint_failures(out):
    """([file:line:col message (rule)], {file: rules} of stale template todos, stale js suppressions?, stale style records?)."""
    failures, stale_todos, stale_js, stale_styles = [], {}, False, False
    script, path, failed = None, None, False
    for raw in out.splitlines():
        header = LINT_HEADER.match(raw)
        if header:
            script, path, failed = header.group(1), None, header.group(2) != "0"
            continue
        if script == STYLE_SCRIPT and failed and raw.strip() and not raw.startswith(STYLE_NOISE):
            failures.append(f"{STYLE_SCRIPT}: {raw.strip()}")
            if "--update" in raw:
                stale_styles = True
            continue
        node = NODE_NOT_OK.match(raw) if script and script.startswith("test:") else None
        if node:
            failures.append(f"{script}: {node.group(1)}")
            continue
        err = LINT_ERROR.match(raw)
        if err and path:
            line, col, message, rule = err.groups()
            failures.append(f"{path}:{line}:{col} {message}" + (f" ({rule})" if rule else ""))
            if rule == "invalid-todo-violation-rule" or "--clean-todo" in message:
                m = LINT_TODO_RULE.search(message)
                stale_todos.setdefault(path, set()).add(m.group(1) if m else "a rule")
        elif "suppressions left that do not occur anymore" in raw:
            stale_js = True
            failures.append("eslint-suppressions.json has suppressions that no longer occur")
        elif script and raw and not raw.startswith((" ", "✖", "npm", ">")) and ("." in raw or "/" in raw):
            path = raw.strip().removeprefix(LINT_ROOT)       # a file heading
    return failures, stale_todos, stale_js, stale_styles


def lint(src):
    """the lint steps of Prometheus CI (read from its ci.yml) on the synced source (`p4m test lint`): any error fails, nothing is baselined."""
    code, out, log = _run_logged(f"prometheus-lint{_tag(src)}", _p4m("test", "lint", "--src", str(src)))
    merged, conflict = _dev_merge(out)
    if conflict:
        return SuiteResult("lint", f"lint: {conflict}; not a lint result", [], log, code or 1)
    failures, todos, stale_js, stale_styles = _lint_failures(out)
    if not failures:
        if code:
            return SuiteResult("lint", f"no summary (see log)\n" + "\n".join(out.strip().splitlines()[-6:]), [], log,
                               code)
        return SuiteResult("lint", f"lint: OK{merged}", [], log, 0, 0)
    lines = [f"lint: {len(failures)} error{'s' if len(failures) != 1 else ''}{merged}"]
    lines += [f"  {f}" for f in failures[:LINT_SHOWN]]
    if len(failures) > LINT_SHOWN:
        lines.append(f"  … {len(failures) - LINT_SHOWN} more (see log)")
    if stale_js:
        lines.append(f"fix stale suppressions: {LINT_PRUNE}")
    if stale_styles:
        lines.append(f"fix stale style records: {LINT_STYLES_FIX}")
    for f, found in sorted(todos.items()):
        rules = sorted(found)
        lines.append(f"your edit made the recorded todo for {', '.join(rules)} stale: fix the violation (preferred), "
                     f"then clean the todo in the test container: p4m test lint --clean-todo {f}")
    lines.append("lint fixes run in the test container, never a host npx (the host has no node_modules)")
    return SuiteResult("lint", "\n".join(lines), failures, log, code or 1, len(failures))


def _node_test_result(name, out, log, code):
    """SuiteResult from `node --test` TAP output (the `# tests/pass/fail` summary and `not ok` lines)."""
    tail = [l.strip() for l in out.splitlines() if re.search(r"^# (tests|pass|fail)\b", l.strip())]
    failures = re.findall(r"^not ok \d+ - (.*)$", out, flags=re.M)
    failed = _int(re.search(r"^# fail (\d+)", out, flags=re.M))
    return SuiteResult(name, f"{name}: " + (", ".join(tail) or "no summary (see log)"), failures, log, code,
                       failed, _int(re.search(r"^# tests (\d+)", out, flags=re.M)))


def hermes(src):
    code, out, log = _run_logged(f"hermes{_tag(src)}", _p4m("test", "hermes", "--src", str(src)))
    return _node_test_result("hermes", out, log, code)


def deltos(src):
    """deltos: `npm test` (node --test) on the checkout itself, no container."""
    npm = "npm.cmd" if os.name == "nt" else "npm"
    code, out, log = _run_logged(f"deltos{_tag(src)}", [npm, "test"], cwd=src)
    return _node_test_result("deltos", out, log, code)


PYTEST_COUNT = re.compile(r"(\d+) (passed|failed|errors?|skipped|xfailed|xpassed|deselected|warnings?)\b")
COMPOSE_PREFIX = re.compile(r"^[\w.-]+-\d+ +\| ?", re.M)   # `tests-1  | ` that docker compose up puts before each line
PYTEST_FINAL = re.compile(r"^=*\s*((?:\d+ \w+,? ?)+|no tests ran) in [\d.]+s")


def _pytest_result(out, log, code, name="pytest"):
    """SuiteResult from `pytest -q -rfE` output: the counts of its final line and the FAILED/ERROR lines of its short
    test summary (one per failure or error, so a test failing and then erroring in teardown is named twice, as it is
    counted). Skipped tests are neither run nor failed (the Clio collab simulation skips without COLLAB_SIM_DIR)."""
    out = COMPOSE_PREFIX.sub("", out)
    final = next((l.strip().strip("= ") for l in reversed(out.splitlines()) if PYTEST_FINAL.match(l.strip())), None)
    if final is None:
        return SuiteResult(name, f"{name}: no summary (see log)" if name != "pytest" else "no summary (see log)", [], log,
                           code)
    counts = {k.rstrip("s") if k.startswith(("error", "warning")) else k: int(n)
              for n, k in PYTEST_COUNT.findall(final)}
    failed = counts.get("failed", 0) + counts.get("error", 0)
    ran = failed + sum(counts.get(k, 0) for k in ("passed", "xfailed", "xpassed"))
    _, marker, short = out.rpartition("short test summary info")
    failures = re.findall(r"^(?:FAILED|ERROR) (.+?)(?: - .*)?$", short, flags=re.M) if marker else []
    return SuiteResult(name, f"{name}: {final}" if name != "pytest" else f"pytest: {final}", failures, log, code,
                       failed, ran)


def ares(src):
    """ares: the pytest suite in its own container (`p4m test pytest`)."""
    code, out, log = _run_logged(f"ares-pytest{_tag(src)}", _p4m("test", "pytest", "--src", str(src)))
    return _pytest_result(out, log, code)


def _compose_down(base, src):
    """Tear a compose project down with its volumes; never reads stdin and never hangs the run."""
    try:
        subprocess.run(base + ["down", "-v", "--rmi", "local"], cwd=src, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=120)
    except subprocess.TimeoutExpired:
        pass


MNEMOSYNE_PROJECT = re.compile(r"mnemosyne-test-[0-9a-f]{10}")
MNEMOSYNE_STALE_AFTER = timedelta(hours=3)      # well past the longest run, so a parallel run is never touched


def stale_projects(items, now, max_age=MNEMOSYNE_STALE_AFTER):
    """The mnemosyne-test projects whose newest container or image is older than `max_age`.
    `items` are (name, created) pairs, `created` a timezone-aware datetime; names that aren't a project's are ignored."""
    newest = {}
    for name, created in items:
        m = MNEMOSYNE_PROJECT.search(name)
        if m and (m.group(0) not in newest or created > newest[m.group(0)]):
            newest[m.group(0)] = created
    return sorted(p for p, created in newest.items() if now - created > max_age)


def _docker_lines(*args):
    try:
        r = subprocess.run(["docker", *args], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return []
    return r.stdout.split("\n") if r.returncode == 0 else []


def _docker_created(kind, ids):
    """(name, created) for containers or images: docker inspect's `.Created` is RFC 3339 with nanoseconds and the daemon's UTC offset."""
    ids = [i for i in ids if i]
    items = []
    name = "{{.Name}}" if kind == "container" else "{{.RepoTags}}"
    for line in _docker_lines(kind, "inspect", "--format", "{{.Created}} " + name, *ids) if ids else []:
        stamp, _, name = line.partition(" ")
        try:
            items.append((name, datetime.fromisoformat(re.sub(r"\.\d+", "", stamp).replace("Z", "+00:00"))))
        except ValueError:
            continue
    return items


def remove_stale_mnemosyne_projects(now=None):
    """Remove what killed `ai test mnemosyne` runs left behind: the containers, networks, volumes and images of
    projects older than MNEMOSYNE_STALE_AFTER. Best effort; never raises."""
    items = (_docker_created("container", _docker_lines("ps", "-aq", "--filter", "name=mnemosyne-test-"))
             + _docker_created("image", _docker_lines("images", "-q", "--filter", "reference=mnemosyne-test-*")))
    for project in stale_projects(items, now or datetime.now(timezone.utc)):
        for kind, listing in (("container", ["ps", "-aq"]), ("network", ["network", "ls", "-q"]),
                              ("volume", ["volume", "ls", "-q"]), ("image", ["images", "-q"])):
            flt = ["--filter", f"reference={project}-*"] if kind == "image" else ["--filter", f"name={project}"]
            ids = [i for i in _docker_lines(*listing, *flt) if i]
            if ids:
                rm = {"container": ["rm", "-f", "-v"], "network": ["network", "rm"],
                      "volume": ["volume", "rm", "-f"], "image": ["image", "rm", "-f"]}[kind]
                _docker_lines(*rm, *ids)


def pytest_args(pytest_filter):
    """pytest's arguments for a mnemosyne --filter, passed to pytest as they are (ValueError when it can't be parsed).
    `/a|b/` is always the form talos/lib/agamemnon/tool.py `_filter` builds from failing test names (each re.escape'd):
    those names, as node ids; so a path is written without a leading `/` (/code/tests/ is the name `code/tests`).
    Anything else is shell words: paths relative to the repo, node ids, `-k expr`."""
    if len(pytest_filter) > 2 and pytest_filter[0] == pytest_filter[-1] == "/":
        names = re.findall(r"(?:\\.|[^\\|])+", pytest_filter[1:-1])     # \x pairs kept whole, so \| isn't a split
        return [re.sub(r"\\(.)", r"\1", name) for name in names]
    return shlex.split(pytest_filter)


def mnemosyne(src, pytest_filter=None):
    """mnemosyne: the repo's docker-compose.test.yml under a project name unique to this run (parallel Talos
    workspaces never share containers); the tests service's exit code is the result; always torn down with -v.
    `pytest_filter` (shell-style words: paths, node ids, -k expr) runs only `pytest` with them in the tests service,
    instead of the image's whole check script; its depends_on still starts the db."""
    compose = Path(src) / "docker-compose.test.yml"
    if not compose.is_file():
        return SuiteResult("mnemosyne", f"mnemosyne: no docker-compose.test.yml in {src}: nothing to run", [],
                           STATE_DIR, 1)
    remove_stale_mnemosyne_projects()
    base = ["docker", "compose", "-p", f"mnemosyne-test-{uuid.uuid4().hex[:10]}", "-f", str(compose)]
    if pytest_filter:
        try:
            words = pytest_args(pytest_filter)
        except ValueError as e:
            return SuiteResult("mnemosyne", f"mnemosyne: --filter {pytest_filter!r}: {e}", [], STATE_DIR, 2)
        # -T: no pty, so no \r in the parsed names; --no-cov last, so the filter can't turn the coverage gate back on
        cmd = base + ["run", "--rm", "--build", "-T", "tests", "pytest", "-rfE", *words, "--no-cov"]
    else:
        cmd = base + ["up", "--build", "--abort-on-container-exit", "--exit-code-from", "tests"]
    try:
        code, out, log = _run_logged(f"mnemosyne{_tag(src)}", cmd, cwd=src, stdin=subprocess.DEVNULL)
    finally:
        _compose_down(base, src)
    return _pytest_result(out, log, code, "mnemosyne")


def devtools(src):
    lines, failures, code, ran_total = [], [], 0, 0
    for name, folder in (("talos", "talos/tests"), ("ai", "ai/tests"), ("installer", "installer/tests"),
                         ("nestor", "nestor/tests"), ("sim", "sim/tests"),
                         ("gaia-mcp", "gaia-mcp/tests"), ("mnemosyne-mcp", "mnemosyne-mcp/tests")):
        if not (Path(src) / folder).exists():
            continue
        c, out, log = _run_logged(f"dev-tools-{name}", [sys.executable, "-m", "unittest", "discover", "-s", folder,
                                                        "-t", folder], cwd=src)
        ran = _int(re.search(r"^Ran (\d+) tests?", out, flags=re.M))
        ran_total += ran or 0
        lines.append(f"{name}: ran {ran if ran is not None else '?'}, {'OK' if c == 0 else 'FAILED'}")
        failures += [f"{name}:{m}" for m in re.findall(r"^(?:FAIL|ERROR): (\S+ \(\S+\))", out, flags=re.M)]
        code = code or c
    return SuiteResult("unittest", "unittest " + "; ".join(lines), failures, STATE_DIR, code, len(failures),
                       ran_total)


FIXTURE = "tools/api-tester/fixtures/default.json"
FIXTURE_DRIFT = ("fixtures/default.json differs from what prepare-test-db.sh writes: "
                 "add the value to the harness")

SUITES = {
    # api first: it prepares the test DB, and the harness rewrites the fixture that tests/tools read (as CI does)
    "gaia": ["api", "phpunit", "diagnostics"],     # diagnostics last: it reads the logs the other two wrote
    "prometheus": ["lint", "ember"],
    "hermes": ["hermes"],
    "ares": ["pytest"],
    "deltos": ["deltos"],
    "mnemosyne": ["mnemosyne"],
    "dev-tools": ["unittest"],
}

# Gates rather than tests: their errors don't flake and the base has none, so they are never baselined or re-run.
GATE_SUITES = ("lint", "diagnostics")

# The suite an explicit --filter narrows, per repo; the other repos' suites always run whole, so --filter is refused.
FILTER_SUITE = {"prometheus": "ember", "gaia": "api", "mnemosyne": "mnemosyne"}


# Suites that start a Prometheus test container on the checkout's test image and node_modules (installer/testenv).
PROMETHEUS_SUITES = ("lint", "ember")
PREPARE_NOT_READY = 3       # `p4m test prepare prometheus --check`: a cold build or install is due (p4m.py)
COLD_CHECK_TIMEOUT = 60     # seconds for that check: a few docker calls
# The Bash timeout a full or cold `ai test prometheus` needs: lint and the build (a cold one installs first) plus
# testenv.TEST_TIMEOUT. talos/config.json repoSettings gives Prometheus runs the same cap: change both together.
BASH_TIMEOUT_MS = 3600000
LINT_AND_BUILD_MS = 900000  # headroom above the ember backstop (measured on the Linux host: ~12 min, cold container)
COLD_NOTICE = ("the Prometheus test image or node_modules of this checkout is not ready: the cold install first takes "
               f"several minutes, so run this command with a Bash timeout of at least {BASH_TIMEOUT_MS // 60000} "
               f"minutes ({BASH_TIMEOUT_MS} ms)")


def _exit_code(cmd, timeout):
    """cmd's exit code, its output discarded; None when it could not run or outlived `timeout` (then killed, with
    its children)."""
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=(os.name != "nt"))
    except OSError:
        return None
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_tree(proc.pid)
        proc.wait()
        return None


def prometheus_cold(src):
    """Whether testing `src` must first build its test image or install its node_modules: only p4m's not-ready exit
    says so; an error, a timeout or a p4m without `--check` say nothing (the suite reports any problem)."""
    cmd = _p4m("test", "prepare", "prometheus", "--check", "--checkout", str(src))
    return _exit_code(cmd, timeout=COLD_CHECK_TIMEOUT) == PREPARE_NOT_READY


def run_suite(repo, suite, src, targets=None, slot=None):
    """One suite; `slot` (gaia only) runs it in that test slot instead of on the shared pr4m_test."""
    targets = targets or {}
    if repo == "prometheus" and suite in PROMETHEUS_SUITES and prometheus_cold(src):
        say(COLD_NOTICE)        # before the run: an agent's 2-minute Bash default would kill it mid-install
    return {"api": lambda: api(src, targets.get("api"), slot=slot),
            "phpunit": lambda: phpunit(src, slot),
            "diagnostics": lambda: diagnostics(src, slot),
            "lint": lambda: lint(src),
            "ember": lambda: ember(src, targets.get("ember")),
            "hermes": lambda: hermes(src),
            "deltos": lambda: deltos(src),
            "mnemosyne": lambda: mnemosyne(src, targets.get("mnemosyne")),
            "pytest": lambda: ares(src),
            "unittest": lambda: devtools(src)}[suite]()


def recheck_filter(repo, suite, names):
    """The run_suite targets that re-run only `names` of `suite` on the base; {} for a suite that runs whole (phpunit);
    None for a suite whose names can't be filtered back reliably (ember, lint), which is not re-run. The api filter is
    plain text with `|` for OR, not a regex: case ids are slugs, and a case it matches beyond the names is ignored."""
    if repo == "gaia" and suite == "api":
        return {"api": "|".join(names)}
    if repo == "gaia" and suite == "phpunit":
        return {}
    if repo == "mnemosyne" and suite == "mnemosyne":
        return {"mnemosyne": "/" + "|".join(re.escape(n) for n in names) + "/"}
    return None


def flaky_failures(repo, sha, runs, base, slot=None):
    """The failures in `runs` that fail again on a re-run of base commit `sha` (flaky.confirm records them there)."""
    def rerun(suite, src, names):
        targets = recheck_filter(repo, suite, names)
        return None if targets is None else run_suite(repo, suite, src, targets, slot=slot)
    return flaky.confirm(repo, sha, runs, lambda suite: known_failures(repo, suite) | set(base.get(suite, [])), rerun)


WHOLE_RERUN_REPOS = {"hermes", "ares", "deltos", "dev-tools"}   # quick suites the runner can't filter by name


def branch_rerun_targets(repo, suite, names):
    """The run_suite targets that re-run `names` of `suite` on the branch: by name where the runner filters (gaia api,
    mnemosyne, ember: QUnit matches its filter against `module: test`), the whole suite where it can't but is quick
    (phpunit, hermes, ares, deltos, dev-tools); None for the rest (GATE_SUITES, whose errors don't flake; gaia acl,
    client and search), which is not re-run."""
    if suite in GATE_SUITES:
        return None
    if repo == "prometheus" and suite == "ember":
        return {"ember": testmap.qunit_regex(names)}
    if repo in WHOLE_RERUN_REPOS:
        return {}
    return recheck_filter(repo, suite, names)


def branch_flaky_failures(repo, sha, src, runs, base, slot=None):
    """{suite: names} of the unexpected failures outside the diff that pass a re-run on the branch, recorded per repo
    (branchflaky.record)."""
    diff = branchflaky.diff_of(repo, sha)
    if diff is None:
        return {}
    added, changed = diff

    def rerun(suite, names):
        targets = branch_rerun_targets(repo, suite, names)
        return None if targets is None else run_suite(repo, suite, src, targets, slot=slot)
    found = branchflaky.confirm(runs, lambda suite: known_failures(repo, suite) | set(base.get(suite, [])),
                                lambda name: not branchflaky.in_diff(name, added, changed), rerun,
                                branchflaky.reruns())
    if found:
        branch = current_branch(repo)
        try:
            branchflaky.record(repo, found, branch, sha)
        except Exception as e:                   # bookkeeping only: the re-runs' verdict stands
            say(f"couldn't record the flaky tests in state/flaky-{repo}.json ({e})")
        report_repeat_flakes(repo, sha, runs, found, branch)
    return found


def current_branch(repo):
    return git(repo, "rev-parse", "--abbrev-ref", "HEAD", check=False) or ""


def log_excerpt(log, name):
    """The lines of run log `log` from the first one naming the test (basebugs.excerpt); empty when unreadable."""
    try:
        return basebugs.excerpt(Path(log).read_text(encoding="utf-8", errors="replace"), name)
    except (OSError, TypeError):
        return ""


def is_ancestor(repo, older, newer):
    try:
        git(repo, "merge-base", "--is-ancestor", older, newer)
        return True
    except AiError:
        return False


def report_base_failures(repo, sha, runs, base, excused):
    """Report (basebugs) each failure of this run that fails on base commit `sha` and passed on the newest earlier
    recorded ancestor; `excused` ({suite: names}) are not new: config.json's and those flaky on the base."""
    branch, left = None, basebugs.MAX_PER_RUN
    for r in runs:
        on_base = set(base.get(r.suite) or []) - excused.get(r.suite, set())
        if r.suite in GATE_SUITES or not set(r.failures) & on_base:
            continue
        previous, passed = baseline.previous(repo, sha, r.suite, lambda a, b: is_ancestor(repo, a, b))
        names = basebugs.new_on_base(r.failures, on_base, passed, ())
        if len(names) > left:
            say(f"{r.suite}: {len(names)} tests new on {sha[:8]}; reporting {left} per run ({', '.join(names[left:])} "
                f"not reported)")
        for name in names[:left]:
            branch = branch if branch is not None else current_branch(repo)
            basebugs.report_base_failure(repo, r.suite, name, base_branch(repo), previous, sha, branch,
                                         log_excerpt(r.log, name))
        left -= min(left, len(names))


def report_repeat_flakes(repo, sha, runs, found, branch):
    """Report (basebugs) each test in `found` ({suite: names}, just recorded flaky) that is flaky on
    `flakyReportAfter` branches."""
    logs = {r.suite: r.log for r in runs}
    offenders = basebugs.repeat_offenders(branchflaky.load(repo), found, basebugs.flaky_after())
    for (suite, name), branches in sorted(offenders.items()):
        basebugs.report_flaky(repo, suite, name, branches, branch, sha, log_excerpt(logs.get(suite), name))


def failure_label(name, known, flaky_names, sha, branch_flaky=frozenset(), bug=None):
    """What a FAIL line says after the name: known, flaky on the base (re-run there), flaky on the branch (passed a
    re-run here), or unexpected; then the bug reported for the test (a basebugs record), if any."""
    label = _failure_kind(name, known, flaky_names, sha, branch_flaky)
    if bug and bug.get("ref"):
        label += f"  [bug {bug['ref']}" + (f" {bug['url']}" if bug.get("url") else "") + "]"
    return label


def _failure_kind(name, known, flaky_names, sha, branch_flaky):
    if name in flaky_names:
        return f"(known: flaky on base, failed again on a re-run of {sha[:8]})"
    if name in branch_flaky:
        return "(flaky: passed on a re-run on the branch; not caused by the diff)"
    return "(known)" if name in known else "<-- unexpected"


# --- targeting -----------------------------------------------------------------------------------

def targets_for(repo, src):
    """({suite: filter}, notes) for --changed. A suite without a filter runs in full."""
    base_ref = f"origin/{base_branch(repo)}"
    changed = testmap.changed_files(src, base_ref)
    if not changed:
        return {}, ["no changed files: running everything"]
    if repo == "prometheus":
        modules = testmap.test_modules(src)
        tests, unmapped = testmap.prometheus_tests(changed, modules)
        flt = testmap.qunit_filter(tests, modules)
        notes = [f"ember: {len(tests)} test module(s) from {len(changed)} changed file(s)" if flt
                 else "ember: no test mapped from the changed files: running everything"]
    elif repo == "gaia":
        flt, terms, unmapped = testmap.gaia_api_filter(src, base_ref, changed)
        notes = [f"api filter: {flt}" if flt else "api: nothing mapped: running everything",
                 "phpunit: always the whole suite, as CI"]
    else:
        return {}, [f"{repo}: no targeting rules, running everything"]
    if unmapped:
        notes.append("unmapped (covered only by the full run): " + ", ".join(unmapped[:12])
                     + (" …" if len(unmapped) > 12 else ""))
    return ({"ember" if repo == "prometheus" else "api": flt} if flt else {}), notes


# --- classification ------------------------------------------------------------------------------

def known_failures(repo, suite):
    known = config().get("knownFailures", {}).get(repo, {})
    return set(known.get(suite, []) or known.get(suite.split("-")[0], []) or [])


def judge(r, known):
    """(ok, unexpected failures). Known-by-name is necessary but not sufficient: the exit code must be
    explained by the failures the runner reported, and a run must have executed something."""
    if r.skipped:
        return True, []
    if r.interrupted:
        return False, []
    unexpected = [f for f in r.failures if f not in known]
    if r.summary.startswith("no summary") or unexpected:
        return False, unexpected
    if r.ran == 0:
        return False, unexpected
    if r.rc and not r.failures:
        return False, unexpected                      # non-zero exit with no failure to explain it
    if r.rc and r.failed_count is not None and r.failed_count != len(r.failures):
        return False, unexpected                      # the runner counted failures we couldn't name
    if r.rc and r.failed_count is None:
        return False, unexpected
    return True, unexpected


# --- commands ------------------------------------------------------------------------------------

def explain_case(log_text, case_id):
    """Compact expected-vs-actual lines for one failed api-tester case from a run log, or None if it did
    not fail there. The runner prints `FAIL <id>` followed by `  - <assertion>` lines."""
    lines, found = [], False
    for line in log_text.splitlines():
        if line.startswith(("FAIL ", "PASS ", "SKIP ")):
            if found:
                break
            found = line == f"FAIL {case_id}"
        elif found and line.startswith("  - "):
            lines.append(line[4:].strip())
    return lines if found else None


def report_context(case_id, src):
    """(request, response status) for a case from the api-tester JSON reports in <src>/output, if present."""
    for path in sorted(Path(src, "output").glob("api-tester-*-report.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for r in data.get("results", []):
            if r.get("id") == case_id and r.get("status") == "failed":
                req = r.get("request") or {}
                return f"{req.get('method', '?')} {req.get('url', '?')}", (r.get("response") or {}).get("status")
    return None, None


def cmd_explain(args):
    if args.repo != "gaia":
        say("--explain reads api-tester logs: gaia only")
        return 2
    log = checkout_state_file(f"test-gaia-api{_tag(repo_dir('gaia'), slot_of(args))}", ".log")
    if not log.exists():
        say(f"no api log at {log}: run `ai test gaia` first")
        return 2
    failures = explain_case(log.read_text(encoding="utf-8", errors="replace"), args.explain)
    if failures is None:
        say(f"{args.explain}: did not fail in the last api run ({log.name})")
        return 1
    request, status = report_context(args.explain, repo_dir("gaia"))
    say(f"FAIL {args.explain}" + (f"  [{request} -> {status}]" if request else ""))
    for f in failures:
        say(f"  {f}")
    say(f"re-run just this case: dev-tools/ai/ai test gaia --case {args.explain}")
    return 0


def cmd_case(args):
    """One api-tester case against the already-seeded pr4m_test (no re-seed). The harness filter is a
    substring match on id/path/resource, so a short id may run neighbours too; the DB keeps what earlier
    runs wrote, so a case that depends on a previous case's data needs the full run (which re-seeds)."""
    if args.repo != "gaia":
        say("--case runs api-tester cases: gaia only")
        return 2
    bad = bad_filter(args.case)
    if bad:
        say(bad)
        return 2
    r = api(repo_dir("gaia"), args.case, prepare=False, slot=slot_of(args))
    for line in r.summary.splitlines():
        say(line)
    for f in r.failures:
        say(f"  FAIL {f}")
    if r.failures:
        say(f"details: dev-tools/ai/ai test gaia --explain {r.failures[0]}")
    say("(targeted run on the existing DB; ai ship needs a full run)")
    return 0 if r.rc == 0 else 1


def cmd_test(args):
    repo = args.repo
    require_matching_workspace()
    if args.explain:
        return cmd_explain(args)
    if args.case:
        return cmd_case(args)
    if repo not in SUITES:
        say(f"no test recipe for {repo}")
        return 2
    suites = SUITES[repo]
    if args.suite:
        if args.suite not in suites:
            say(f"{repo} has no suite '{args.suite}' (its suites: {', '.join(suites)})")
            return 2
        if args.changed or args.filter:
            say("--suite runs one whole suite: it does not combine with --changed or --filter")
            return 2
        suites = [args.suite]
    announce_checkout(repo)
    src = repo_dir(repo)
    targets, notes = (targets_for(repo, src) if args.changed else ({}, []))
    if args.filter:
        if repo not in FILTER_SUITE:
            say(f"--filter: {repo}'s suites can't run a subset; run `ai test {repo}` without it")
            return 2
        bad = bad_filter(args.filter)
        if bad:
            say(bad)
            return 2
        targets = {FILTER_SUITE[repo]: args.filter}
        notes = [f"filter: {args.filter}"]
    for n in notes:
        say(n)
    full = not targets and not args.suite     # --suite never counts as a full run, even for a one-suite repo
    with terminate_as_interrupt():
        return _run_and_record(args, repo, src, targets, full, suites)


def restore_fixture(fixture, committed):
    """Puts the gaia fixture back as committed (None: not gaia) when a run rewrote it; whether it had to."""
    if committed is None or fixture.read_bytes() == committed:
        return False
    fixture.write_bytes(committed)
    return True


def _run_and_record(args, repo, src, targets, full, suites):
    """Run the suites, classify failures against the baseline, print and record the verdict."""
    started = results.tree_fingerprint(repo)     # the tree the run tests: see results.changed_since
    fixture = Path(src) / FIXTURE
    committed = fixture.read_bytes() if repo == "gaia" and fixture.exists() else None
    slot = slot_of(args) if repo == "gaia" else None
    runs = [run_suite(repo, s, src, targets, slot=slot) for s in suites]
    drifted = restore_fixture(fixture, committed)       # the harness output is the bug

    sha = git(repo, "merge-base", "HEAD", f"origin/{base_branch(repo)}", check=False) or ""
    # A --filter run on a clean checkout of the base commit (Agamemnon's test-base) is not excused by any baseline: it
    # asks whether the tests fail there (adt-5492; mnemosyne only before, so a Gaia test-base passed what dev fails).
    on_base = bool(args.filter) and baseline.is_clean_base(repo, sha)
    if on_base:
        say("clean checkout of the base commit: its baseline is not applied (only config.json knownFailures)")
    base = baseline.load(repo, sha) if sha and not on_base else {}
    suspects = [r.suite for r in runs
                if r.suite not in GATE_SUITES
                and set(r.failures) - known_failures(repo, r.suite) - set(base.get(r.suite, []))]
    if suspects and sha and not on_base and not args.no_baseline and repo != "dev-tools":
        base = baseline.require(repo, sha, suspects, lambda suite, wt: run_suite(repo, suite, wt, slot=slot))

    flaky_names = set()
    if sha and not on_base and not args.no_baseline and repo != "dev-tools":
        flaky_names = flaky_failures(repo, sha, runs, base, slot)
        base = baseline.load(repo, sha) if flaky_names else base      # recorded in sha's baseline
        report_base_failures(repo, sha, runs, base,
                             {r.suite: known_failures(repo, r.suite) | flaky_names for r in runs})

    branch_flaky = {}
    if full and sha and not on_base and not baseline.is_clean_base(repo, sha):     # the base's failures are its own
        branch_flaky = branch_flaky_failures(repo, sha, src, runs, base, slot)
        restore_fixture(fixture, committed)      # the re-runs' harness rewrites it too: already reported above

    bugs = basebugs.load(repo)
    ok, lines = True, []
    for r in runs:
        flaky_here = branch_flaky.get(r.suite, set())
        known = known_failures(repo, r.suite) | set(base.get(r.suite, [])) | flaky_here
        suite_ok, _ = judge(r, known)
        lines.append(r.summary + ("" if suite_ok or r.summary.startswith("no summary") or setup_failed(r.summary) else
                                  f"  (exit {r.rc}; see {r.log})"))
        for f in r.failures:
            lines.append(f"  FAIL {f}  " + failure_label(f, known, flaky_names, sha, flaky_here,
                                                         bugs.get(basebugs.key_of(r.suite, f))))
        ok &= suite_ok
    if drifted:
        lines.append(f"FAIL {FIXTURE_DRIFT}")
        ok = False
    for l in lines:
        say(l)
    verdict = "PASS" if ok else "FAIL"
    say(f"\nRESULT: {verdict}{'' if full else ' (targeted run; ai ship needs a full run)'} "
        f"(full logs in {STATE_DIR})")
    stale = results.changed_since(repo, started)
    results.record(repo, ok, full, lines + [f"RESULT: {verdict}"], started, stale)
    if stale:
        say("tree changed during the run; re-run (the result is not shippable)")
        return 1
    return 0 if ok else 1


def cmd_baseline(args):
    """Record the failing tests on the base commit now (normally done on demand by `ai test`)."""
    repo = args.repo
    git(repo, "fetch", "-q", "origin")
    sha = git(repo, "rev-parse", f"origin/{base_branch(repo)}")
    if args.force:
        baseline.forget(repo, sha)
    base = baseline.require(repo, sha, SUITES[repo], lambda suite, wt: run_suite(repo, suite, wt))
    for suite, names in base.items():
        say(f"{suite}: {len(names)} failing on {sha[:8]}")
        for n in names:
            say(f"  {n}")
