"""Reports this machine's health to Gaia's Runtimehealth every minute while `talos run` is up (AR-004): Gaia retries
contention and service-down blocks only when the runtime's machine is calm. Stdlib only; works on Windows and Linux.

The readers at the top are small and replaceable; build() takes them as arguments, so the report is unit tested
without a machine."""

import os
import sys
import threading
import time

from . import docker_state
from .config import log

INTERVAL = 60       # seconds between reports
RESOURCE = "runtimehealth"


def read_load():
    """(load1, cpuCount); load1 is None where the OS has no load average (Windows)."""
    try:
        load1 = os.getloadavg()[0]
    except (AttributeError, OSError):
        load1 = None
    return load1, os.cpu_count() or 1


def _meminfo_percent():
    with open("/proc/meminfo", encoding="utf-8") as f:
        values = {k: int(v.split()[0]) for k, v in (line.split(":", 1) for line in f if ":" in line)}
    return 100.0 * values["MemAvailable"] / values["MemTotal"]


def _windows_percent():
    import ctypes

    class Status(ctypes.Structure):
        _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong), ("total", ctypes.c_ulonglong),
                    ("avail", ctypes.c_ulonglong), ("pt", ctypes.c_ulonglong), ("pa", ctypes.c_ulonglong),
                    ("vt", ctypes.c_ulonglong), ("va", ctypes.c_ulonglong), ("ev", ctypes.c_ulonglong)]
    status = Status()
    status.length = ctypes.sizeof(Status)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        raise OSError("GlobalMemoryStatusEx failed")
    return 100.0 * status.avail / status.total


def read_mem_available_percent(platform=None):
    """Available memory as a percent of the total, or None when it can't be read."""
    try:
        return round((_windows_percent() if (platform or sys.platform) == "win32" else _meminfo_percent()), 1)
    except (OSError, KeyError, ValueError, ZeroDivisionError, AttributeError):
        return None


def read_docker():
    """{"cli", "daemon"} from `docker info` alone: the full docker_state.read() also runs `docker stats`, which is slow
    under load, exactly when the report matters."""
    try:
        code, out, _ = docker_state.run_info()
    except docker_state.DockerMissing:
        return {"cli": False, "daemon": False}
    info = docker_state.parse_info(out) if code == 0 else {}
    return {"cli": True, "daemon": bool(info) and not info["errors"]}


def running_suites(leases):
    """Repos with a full suite running: the repos of the leases that hold a test slot."""
    return sorted({lease.repo for lease in leases if getattr(lease, "slot", 0) and lease.repo})


def build(docker=None, load=None, mem=None, suites=(), reachable=True):
    """The report's attributes. docker is a docker_state.read() dict; load is (load1, cpuCount)."""
    state = docker if docker is not None else read_docker()
    load1, cpus = load if load is not None else read_load()
    return {"dockerHealthy": bool(state.get("cli") and state.get("daemon")),
            "load1": None if load1 is None else round(load1, 2),
            "cpuCount": cpus,
            "memAvailablePercent": mem if mem is not None else read_mem_available_percent(),
            "runningSuites": list(suites),
            "gaiaReachable": bool(reachable)}


def post(gaia, attributes):
    gaia.request("POST", RESOURCE, body={"data": {"type": RESOURCE, "attributes": attributes}})


def report_once(gaia, leases=lambda: []):
    """Build and post one report. A failed post is logged and returns False; the next minute posts again."""
    try:
        post(gaia(), build(suites=running_suites(leases())))
    except Exception as e:      # noqa: BLE001  (a failed post never stops Talos)
        log(f"health report: not posted: {e}")
        return False
    return True


def start(gaia, leases=lambda: [], interval=INTERVAL):
    """Report now and then every `interval` seconds; `gaia` is a callable returning the service client and `leases`
    the current test-slot leases. Returns the Event that stops the thread."""
    stop = threading.Event()

    def loop():
        while True:
            report_once(gaia, leases)
            if stop.wait(interval):
                return

    threading.Thread(target=loop, name="health-report", daemon=True).start()
    return stop
