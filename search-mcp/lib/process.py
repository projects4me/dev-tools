"""A child process that can be stopped with everything it started: its own process group on POSIX, taskkill /T on
Windows."""

import os
import signal
import subprocess


def start(cmd):
    """`cmd` with stdout piped, stdin and stderr closed off, in a group of its own."""
    if os.name == "nt":
        group = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    else:
        group = {"start_new_session": True}
    return subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **group)


def stop(proc):
    """Kill the process and its children (nothing to do once it has ended)."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True,
                       stdin=subprocess.DEVNULL)
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
