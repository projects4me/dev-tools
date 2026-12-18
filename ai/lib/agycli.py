"""The Google Antigravity CLI (`agy -p`) as a one-shot process: finding the binary, running one prompt with a hard
timeout and reading the result of its stream. agyreview.py builds the read-only reviewer on top.

agy signs in from its token file only in an SSH session, so a run outside one gets SSH_CONNECTION. The prompt goes
on stdin as one stream-json message (a Windows command line holds ~32k characters), which requires stream-json
output, ending in a `result` event. agy has no turn cap: the caller's --print-timeout plus a hard timeout here.

talos/lib/engines/agy.py implements the same contract (SSH_CONNECTION, the stream-json message and result, the
grace over --print-timeout) for Talos' runs; keep the two in step until they share a module.
"""

import json
import os
import shutil
import signal
import subprocess
from pathlib import Path

from .common import LOCAL_DIR, AiError, kill_tree

SSH_CONNECTION = "127.0.0.1 1 127.0.0.1 22"     # any value: agy then reads its token file
GRACE_SECONDS = 300         # the hard timeout's margin over --print-timeout, for agy to return its result (as Talos)
KILL_WAIT_SECONDS = 5       # after SIGTERM, before SIGKILL
TALOS_CONFIG = LOCAL_DIR / "talos" / "config.local.json"     # Talos' per-machine config, for its agyBin


def agy_bin():
    """The agy CLI: AGY_BIN, else Talos' agyBin (so a Talos agy run finds the binary Talos runs), else PATH."""
    found = os.environ.get("AGY_BIN") or talos_agy_bin() or shutil.which("agy")
    if not found:
        raise AiError(f"the Antigravity CLI (`agy`) was not found: set AGY_BIN, agyBin in {TALOS_CONFIG}, or put "
                      "agy on PATH")
    if not Path(found).exists() and not shutil.which(found):
        raise AiError(f"the Antigravity CLI `{found}` does not exist")
    return found


def talos_agy_bin():
    """agyBin from Talos' config.local.json, or None (no file, no key, unreadable). Only this key is read."""
    try:
        value = json.loads(TALOS_CONFIG.read_text(encoding="utf-8")).get("agyBin")
    except (OSError, ValueError, AttributeError):
        return None
    return value or None


def run(args, cwd, prompt, timeout):
    """(stdout, stderr, returncode) of `agy` with `args`, `prompt` sent on stdin as one stream-json message. Raises
    subprocess.TimeoutExpired after `timeout` seconds (plus GRACE_SECONDS), having stopped the whole tree."""
    env = dict(os.environ)
    env["SSH_CONNECTION"] = env.get("SSH_CONNECTION") or SSH_CONNECTION
    message = json.dumps({"event": "user", "message": {"content": prompt}}) + "\n"
    with subprocess.Popen([agy_bin(), *args], cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                          start_new_session=(os.name != "nt")) as proc:   # own group, so kill_tree can killpg it
        try:
            out, err = proc.communicate(message, timeout=timeout + GRACE_SECONDS)
        except BaseException:
            stop(proc)
            raise
    return out, err, proc.returncode


def stop(proc):
    """Stop agy's whole tree: SIGTERM to its group (Windows: taskkill /T /F), then SIGKILL to the group, whose other
    members may outlive the leader, once the leader is gone or KILL_WAIT_SECONDS pass; then collect what is left
    without waiting longer."""
    kill_tree(proc.pid)
    try:
        proc.wait(timeout=KILL_WAIT_SECONDS)
    except subprocess.TimeoutExpired:
        if os.name == "nt":
            kill_tree(proc.pid)
    if os.name != "nt":
        try:
            os.killpg(proc.pid, signal.SIGKILL)       # its own session: the group id is its pid
        except (ProcessLookupError, PermissionError):
            pass
    try:
        proc.communicate(timeout=KILL_WAIT_SECONDS)
    except (subprocess.TimeoutExpired, ValueError, OSError):
        pass


def result(stdout, stderr, returncode):
    """The stream's `result` of a run that succeeded; AiError when it failed or gave none (a stream cut off
    mid-line has none)."""
    found = None
    for line in reversed((stdout or "").splitlines()):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("event") == "result" and isinstance(event.get("result"), dict):
            found = event["result"]
            break
    if found is None:
        raise AiError(f"agy -p gave no result ({returncode}): {(stderr or stdout or '').strip()[-2000:]}")
    if found.get("status") != "SUCCESS":
        why = found.get("error") or found.get("finished_reason") or found.get("status")
        raise AiError(f"agy -p failed: {why}")
    return found
