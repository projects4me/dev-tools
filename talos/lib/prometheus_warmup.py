"""Warm a Prometheus run checkout's test dependencies before an agent's run (adt-5488).

A cold test image build plus node_modules install takes minutes. Inside an agent's first `ai test prometheus` it runs
under Claude's 2-minute Bash default and wastes turns or blocks the issue, so Talos asks
`p4m test prepare prometheus --check` for the run checkout first and, unless it is ready, runs
`p4m test prepare prometheus`. Both are child processes of the running copy's p4m. A failed prepare is logged and the
run starts anyway: `ai test` reports the problem as it would have.
"""

import os
import subprocess
import sys
import time

from .config import DEV_TOOLS
from .ideas.browser import kill_tree

REPO = "prometheus"
P4M = DEV_TOOLS / "installer" / "p4m.py"
READY, NOT_READY = 0, 3     # `p4m test prepare --check` exits (p4m.PREPARE_NOT_READY)
USAGE_ERROR = 2             # argparse's exit: the running copy's p4m predates `test prepare`
CHECK_TIMEOUT = 60          # seconds for the check: a few docker calls
# A wait for another run's lock, the build, then a wait for the install: twice installer/testenv.py's LOCK_WAIT
# (1800 s; a test keeps them in step) plus 900 s for the build.
PREPARE_TIMEOUT = 2 * 1800 + 900
OUTPUT_TAIL = 800           # characters of p4m's output kept for the log when the prepare fails
STALE_RUNTIME_HINT = " (the running copy's p4m has no `test prepare`: run `p4m runtime update`)"


def _run(cmd, timeout):
    """Run cmd to its end (the whole process tree killed on timeout); its output, stdout and stderr together."""
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace", start_new_session=(os.name != "nt"))
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_tree(proc)
        proc.stdout.close()
        raise
    return subprocess.CompletedProcess(cmd, proc.returncode, out, "")


def _p4m(checkout, *flags, timeout):
    """`p4m test prepare prometheus [flags] --checkout <checkout>`. Returns (exit code, output); code None when it
    could not run or timed out (its process tree then killed)."""
    cmd = [sys.executable, str(P4M), "test", "prepare", REPO, *flags, "--checkout", str(checkout)]
    try:
        r = _run(cmd, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, f"timed out after {timeout}s; the child (p4m and what it started) was killed"
    except OSError as e:
        return None, str(e)
    return r.returncode, (r.stdout or "").strip()


def _failure(code, out):
    """A failed p4m call, for the log."""
    if code is None:
        return out
    return f"exit {code}: {out[-OUTPUT_TAIL:]}" + (STALE_RUNTIME_HINT if code == USAGE_ERROR else "")


def check(checkout):
    """(exit code, output) of `p4m test prepare prometheus --check`: READY, NOT_READY, or anything else when it
    couldn't tell (None: timed out or didn't start)."""
    return _p4m(checkout, "--check", timeout=CHECK_TIMEOUT)


def prepare(checkout):
    """`p4m test prepare prometheus` for the checkout. Returns (ok, detail of a failure)."""
    code, out = _p4m(checkout, timeout=PREPARE_TIMEOUT)
    return (True, "") if code == 0 else (False, _failure(code, out))


def warm(number, checkout, say):
    """Prepare the checkout's Prometheus test deps unless the check says they are ready (a check that can't tell
    is logged and the prepare tried anyway); `say` logs a line. Never raises."""
    started = time.monotonic()
    try:
        code, out = check(checkout)
        if code == READY:
            return
        if code != NOT_READY:
            say(f"#{number} Prometheus test deps check failed ({_failure(code, out)}): preparing anyway")
        say(f"preparing Prometheus test deps for #{number}")
        ok, detail = prepare(checkout)
    except Exception as e:  # never let the warm-up stop the run
        ok, detail = False, f"{type(e).__name__}: {e}"
    took = round(time.monotonic() - started)
    if ok:
        say(f"#{number} Prometheus test deps ready in {took}s")
    else:
        say(f"#{number} preparing Prometheus test deps failed after {took}s (the run starts anyway): {detail}")
