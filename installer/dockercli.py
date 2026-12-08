"""The docker CLI as testenv and prometheus_deps call it: one command at a time, its output captured, failures as
TestEnvError. Stdlib only; no shell, so it runs the same on Windows and Linux."""

import json
import subprocess


class TestEnvError(Exception):
    """The test container could not be prepared."""


class DockerTimeout(TestEnvError):
    """A docker command outlived its timeout."""


def run(*args, check=True, input=None, text=True, timeout=None):
    """`docker <args>`; raises TestEnvError when it fails (with check) and DockerTimeout when it outlives `timeout`."""
    try:
        r = subprocess.run(["docker", *args], capture_output=True, input=input, text=text, timeout=timeout,
                           **({"encoding": "utf-8", "errors": "replace"} if text else {}))
    except subprocess.TimeoutExpired:
        cmd = " ".join(map(str, args))
        raise DockerTimeout(f"`docker {cmd if len(cmd) <= 200 else cmd[:200] + ' ...'}` still running after "
                            f"{timeout} s") from None
    if check and r.returncode != 0:
        detail = (r.stderr or r.stdout or "")
        detail = detail if isinstance(detail, str) else detail.decode("utf-8", "replace")
        raise TestEnvError(f"docker {' '.join(args[:3])} failed: {detail.strip()[-800:]}")
    return r


def inspect(name, docker=run):
    """`docker inspect` of one container, or None if it doesn't exist."""
    r = docker("inspect", "--type", "container", name, check=False)
    if r.returncode != 0:
        return None
    data = json.loads(r.stdout)
    return data[0] if data else None


def running(info):
    """Whether an inspect result is of a running container."""
    return bool(info) and info.get("State", {}).get("Running")
