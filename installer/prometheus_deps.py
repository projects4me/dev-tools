"""The node_modules volume of the Prometheus test containers: installed once per key by the test image's npm.

npm runs in a detached container named after the volume (`p4m-test-prometheus-install-<volume hash>`), not under
the calling process. A caller killed mid-install (a cold install takes ~3 min) leaves npm running there, and the
next caller waits for it instead of starting a second npm on the same tree: docker refuses a second container of
that name, so the name is the cross-process mutex, even between callers that don't share testenv's lock folder.
A fresh install empties the volume first and writes the stamp only over a working ember; a stamp without one
counts as no install, so a broken volume heals on the next run.

The docker runner is passed in (testenv's), so the callers' fakes cover these calls too.
"""

import io
import sys
import tarfile
from pathlib import Path

import filelock
from dockercli import DockerTimeout, TestEnvError, inspect, running

PROMETHEUS_RESOURCE = "p4m.test.prometheus"         # label on the test images, volumes and install containers
PROMETHEUS_DEPS = "p4m-test-prometheus-nm-"         # + the hash of the image tag and package.json (+ lockfile)
PROMETHEUS_LOCKFILES = ("package.json", "package-lock.json", "npm-shrinkwrap.json", "yarn.lock")
DEPS_STAMP = ".p4m-deps-stamp"                      # in the volume, written after an install with a working ember
INSTALL_PREFIX = "p4m-test-prometheus-install-"     # + the volume's hash: the container running its npm install
NPM_CACHE = "p4m-test-prometheus-npm-cache"         # npm's download cache, shared by every install; never pruned
LOCKFILES_DIR = "p4m-lockfiles"                     # the checkout's lockfiles, copied into the install's /tmp
INSTALL_TAIL = 40                                   # lines of npm output shown when an install fails
INSTALL_ATTEMPTS = 3                                # tries to create the install container against other runs


def install_container(volume):
    """Name of the container that installs `volume`: one per volume, so docker refuses a second install."""
    return INSTALL_PREFIX + volume[len(PROMETHEUS_DEPS):]


def is_install_container(name):
    """Whether a container name is an install container's."""
    return name.startswith(INSTALL_PREFIX)


def _volume_of(name):
    """The volume an install container installs."""
    return PROMETHEUS_DEPS + name[len(INSTALL_PREFIX):]


def deps_stamp(docker, image, volume):
    """The key of the install a node_modules volume holds: "" for none, an unfinished one, or a stamp over a tree
    without a working ember (another npm broke it after the stamp was written)."""
    r = docker("run", "--rm", "-v", f"{volume}:/nm", "--entrypoint", "sh", image, "-c",
               f"test -f /nm/.bin/ember && cat /nm/{DEPS_STAMP}", check=False)
    return (r.stdout or "").strip() if r.returncode == 0 else ""


def install_script(volume):
    """The install container's script. The image's own lockfiles are the stub's: only the checkout's are used. The
    volume is emptied first (dot files too), so npm never installs over a partial tree, and the stamp is written
    over a working ember only."""
    return (f"rm -f {' '.join(PROMETHEUS_LOCKFILES)} && cp -a /tmp/{LOCKFILES_DIR}/. /prometheus/ "
            f"&& find node_modules -mindepth 1 -maxdepth 1 -exec rm -rf {{}} + "
            f"&& npm install --no-audit --no-fund "
            f"&& test -f node_modules/.bin/ember && echo {volume} > node_modules/{DEPS_STAMP}")


def lockfile_tar(checkout):
    """A tar of the checkout's package.json and lockfiles under LOCKFILES_DIR/."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for f in PROMETHEUS_LOCKFILES:
            if (Path(checkout) / f).is_file():
                tar.add(str(Path(checkout) / f), arcname=f"{LOCKFILES_DIR}/{f}", recursive=False)
    return buf.getvalue()


class PrometheusDepsInstaller:
    """Installs a checkout's package.json (+ lockfile) into `volume` with `image`'s npm. `docker` runs one docker
    command (dockercli.run's signature); `wait` bounds the wait for an install, in seconds."""

    def __init__(self, checkout, image, volume, docker, wait):
        self.checkout, self.image, self.volume = checkout, image, volume
        self.docker, self.wait = docker, wait
        self.name = install_container(volume)

    def installed(self):
        return deps_stamp(self.docker, self.image, self.volume) == self.volume

    def install(self):
        """Install unless the volume holds this install already. Call it holding testenv.preparing(volume).
        Returns True if it installed."""
        self.docker("volume", "create", "--label", f"{PROMETHEUS_RESOURCE}=deps", self.volume)
        self.docker("volume", "create", "--label", f"{PROMETHEUS_RESOURCE}=cache", NPM_CACHE)
        for _ in range(INSTALL_ATTEMPTS):
            self._settle()
            if self.installed():
                return False
            print(f"installing npm dependencies into {self.volume} (takes a few minutes once)",
                  file=sys.stderr, flush=True)
            if self._start():
                break
        else:
            raise TestEnvError(f"could not start the npm install of {self.volume}: other runs keep creating "
                               f"{self.name}")
        code = self._wait()
        tail = self._remove()
        if code is None:            # someone removed our container: done only if another install finished
            if self.installed():
                return False
            raise TestEnvError(f"the install container {self.name} was removed before npm install into "
                               f"{self.volume} finished")
        if code:
            raise TestEnvError(f"npm install into {self.volume} failed (exit {code}; a good install also needs "
                               f"node_modules/.bin/ember):\n{tail}")
        return True

    def _settle(self):
        """Bring a leftover install container (a killed run's, or another run's) to an end and remove it: wait
        while it runs; one that exited, or was created and never started, is removed at once (its exit code read
        from docker, the output of a failed one shown)."""
        info = inspect(self.name, self.docker)
        if not info:
            return
        if running(info):
            print(f"waiting for the npm install already running in {self.name}", file=sys.stderr, flush=True)
            code = self._wait()
        else:
            code = info.get("State", {}).get("ExitCode", 0)
        tail = self._remove()
        if code:
            print(f"removed the failed install container {self.name} (exit {code}):\n{tail}",
                  file=sys.stderr, flush=True)

    def _start(self):
        """Create and start the install container. Returns False on a lost race with another run (one that doesn't
        share our lock): a container of that name exists already, or ours was removed before it started."""
        r = self.docker("create", "--name", self.name, "--label", f"{PROMETHEUS_RESOURCE}=install",
                        "-v", f"{self.volume}:/prometheus/node_modules", "-v", f"{NPM_CACHE}:/root/.npm",
                        "-w", "/prometheus", "--entrypoint", "sh", self.image, "-c", install_script(self.volume),
                        check=False)
        if r.returncode != 0:
            if inspect(self.name, self.docker):
                return False
            raise TestEnvError(f"docker create {self.name} failed: {(r.stderr or r.stdout or '').strip()[-800:]}")
        try:
            # The lockfiles go in before the start: npm never depends on this process's stdin staying open.
            self.docker("cp", "-", f"{self.name}:/tmp", input=lockfile_tar(self.checkout), text=False)
            self.docker("start", self.name)
        except TestEnvError:
            if inspect(self.name, self.docker) is None:
                return False        # another run settled our container before it started: a lost race too
            self.docker("rm", "-f", self.name, check=False)
            raise
        return True

    def _wait(self):
        """Wait for the running install container to exit. Returns its exit code, or None when it vanished."""
        try:
            r = self.docker("wait", self.name, check=False, timeout=self.wait)
        except DockerTimeout:
            raise TestEnvError(f"the npm install in container {self.name} is still running after {self.wait} s; "
                               f"run again to wait for it again, or `docker rm -f {self.name}` to give up on it"
                               ) from None
        if r.returncode != 0:
            if inspect(self.name, self.docker) is None:
                return None
            raise TestEnvError(f"docker wait {self.name} failed: {(r.stderr or r.stdout or '').strip()[-800:]}")
        code = r.stdout.strip()
        return int(code) if code.lstrip("-").isdigit() else -1

    def _remove(self):
        """Remove the install container (gone already is fine) and return the tail of its output."""
        logs = self.docker("logs", self.name, check=False)
        self.docker("rm", "-f", self.name, check=False)
        return "\n".join(((logs.stdout or "") + (logs.stderr or "")).splitlines()[-INSTALL_TAIL:])


def prune_stopped_installs(docker, lock_file):
    """Remove the install containers that are not running (exited, or created and never started), each holding
    its volume's lock (`lock_file(volume)`, skipped while a run holds it), so a leftover never keeps a volume in use.
    """
    out = docker("ps", "-a", "--format", "{{.Names}}", "--filter", f"label={PROMETHEUS_RESOURCE}=install",
                 "--filter", "status=created", "--filter", "status=exited", "--filter", "status=dead").stdout
    for name in out.split():
        try:
            with filelock.held(lock_file(_volume_of(name)), wait_seconds=0):
                docker("rm", "-f", name, check=False)
        except filelock.LockTimeout:
            continue
