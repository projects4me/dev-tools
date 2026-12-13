"""Test containers that run a suite against a given checkout (the workspace's by default).

The shared containers (gaia-test, hermes, prometheus-dev) serve whichever folder `p4m up` was run from.
Several workspaces can exist on one machine, so `p4m test` checks what the shared container really runs:

- hermes bind-mounts its source. If the shared container mounts another folder, a throwaway container is
  started from the same image, network, env and mounts, with the source mount (and any bind under it)
  pointed at the checkout under test. It is kept for reuse and keyed by the checkout path.
- gaia always runs its tests in its own container per checkout, with the source copied in (only changed
  files on later runs) instead of bind-mounted: on Docker Desktop every PHP file read through a Windows bind
  mount crosses the file-sharing layer (~1 s per request instead of ~30 ms). It reuses gaia-test's image,
  network, env and volumes, with OPcache on and Xdebug off. Reports are copied back to the checkout.
  In a test slot (see testslots.py) it is keyed by the slot instead (`p4m-test-gaia-slot<k>`), uses the slot's
  database (DB_NAME), and is emptied and re-filled when another checkout is synced into it.
- prometheus has no source mount (a Windows bind mount makes the Ember build crawl). Its test container
  gets the source copied in (only changed files on later runs), keeps an incremental
  `ember build --environment=test --watch` running, and runs `ember test --path` on the result. The copy is the
  checkout merged with origin/dev when `sync` gets a devmerge.DevMerge (p4m test lint|ember). It runs on an
  image built from the checkout's own Dockerfile, with node_modules in a volume installed from its package.json,
  both keyed by content hash (see "prometheus image and dependencies"); the dev stack's are never touched.

Containers are labelled `p4m.test` and removed by `p4m test clean`, which also prunes the Prometheus test images
and volumes no container uses (so does `talos gc`).
"""

import hashlib
import io
import json
import os
import queue
import re
import subprocess
import shutil
import tarfile
import tempfile
import threading
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import devmerge
import dockercli
import filelock
import prometheus_deps
from dockercli import DockerTimeout, TestEnvError  # noqa: F401  (callers catch testenv.TestEnvError)
from prometheus_deps import DEPS_STAMP, PROMETHEUS_DEPS, PROMETHEUS_LOCKFILES, PROMETHEUS_RESOURCE  # noqa: F401

IS_WINDOWS = os.name == "nt"
LABEL = "p4m.test"
BUILD_DIR = "/tmp/p4m-test-dist"
BUILD_LOG = "/tmp/p4m-build.log"
APP_DIR = "/tmp/p4m-app-dist"      # development build of `p4m test build` (ai look serves it)
BUILD_PID = "/tmp/p4m-build.pid"   # pid of the watch build p4m started (it execs ember, so pid == ember)
# Pids (one per line) with the build log open whose process group is not the recorded watch build's.
STALE_SCRIPT = f"""keep=$(cat {BUILD_PID} 2>/dev/null); kg=
[ -n "$keep" ] && kg=$(awk '{{print $5}}' /proc/$keep/stat 2>/dev/null)
for d in /proc/[0-9]*; do
  p=${{d#/proc/}}; [ "$p" = "$$" ] && continue
  ls -l $d/fd 2>/dev/null | grep -q {BUILD_LOG} || continue
  g=$(awk '{{print $5}}' $d/stat 2>/dev/null)
  [ -n "$kg" ] && [ "$g" = "$kg" ] && continue
  echo $p
done"""
# The recorded watch build is alive and still ember. Its title is plain `ember` (it renames itself), so
# `pgrep -f 'ember build'` only finds builds started the old way (under `sh -c '... ember build ...'`).
RECORDED_BUILDER = (f"p=$(cat {BUILD_PID} 2>/dev/null); [ -n \"$p\" ] && kill -0 \"$p\" 2>/dev/null "
                    f"&& tr '\\0' ' ' < /proc/$p/cmdline 2>/dev/null | grep -q ember")
# [e]mber: the pattern must not match the sh -c command line running it
BUILDER_RUNNING_SCRIPT = f"{{ {RECORDED_BUILDER}; }} || pgrep -f '[e]mber build' >/dev/null"
STOP_BUILDER_SCRIPT = (f"{{ {RECORDED_BUILDER} && kill \"$p\"; }}; pkill -f '[e]mber build'; "
                       f"rm -f {BUILD_PID}; sleep 1")
# Babel worker threads of the watch build (broccoli reads JOBS, default os.cpus().length = 24 in Docker). Each
# worker keeps its own V8 heap: 24 of them hold ~4 GiB idle, JOBS=4 about 1.3 GiB with the same build time.
PROMETHEUS_JOBS = 4
# Memory limit of a Prometheus test container (page cache counts). Measured 2026-11-10 (1290 tests, JOBS=4, one
# browser): a cold full suite peaks at ~3.5 GiB during the first build (anon 3.2, page cache 0.2); a warm run peaks
# at ~3.1 GiB, the idle watch build holding ~1.0 GiB and Chrome growing to ~1.5 GiB through the run. Page cache stays
# ~0.25 GiB. Each extra browser of a parallel run (PROMETHEUS_TEST_PARALLEL) adds about 1.5 GiB, so ~7.6 GiB warm
# with 4 (estimated from the figures above, not measured per browser: re-measure cold and warm and update).
# 4 browsers since 2026-12 (adt-5489): on the Linux host each test is ~6x slower than on the old desktop (memory
# access in the VM); 4 browsers ran the 2938 tests in ~935 s, 2 would need ~1300 s.
# Without a limit one runaway container takes down Docker's whole VM. Override with PROMETHEUS_TEST_MEMORY in p4m.env.
PROMETHEUS_MEMORY = "9g"
# Browsers of an unfiltered `ember exam --load-balance` run; PROMETHEUS_TEST_PARALLEL in p4m.env (1 = plain ember test)
PROMETHEUS_PARALLEL = 4
OOM_MESSAGE = ("out of memory (container limit {limit}; raise PROMETHEUS_TEST_MEMORY in p4m.env "
               "if the suite has grown). Not a test failure: run it again")
STOPPED_MESSAGE = ("the test container was stopped during the run (docker stop, e.g. Talos' idle sweep). "
                   "Not a test failure: run it again")
KILLED_MESSAGE = ("ember test got SIGKILL, not from the out-of-memory killer (another `p4m test ember` "
                  "on this checkout?). Not a test failure: run it again")
RUN_ENDS = {"oom": OOM_MESSAGE, "stopped": STOPPED_MESSAGE, "killed": KILLED_MESSAGE}
# printed as "p4m: killed [<end>]: <message>"; `ai test` reads the token, not the wording (ai/lib/tests.py)
KILLED_LINE = "p4m: killed [{end}]: {message}"
CGROUP_EVENTS = ("/sys/fs/cgroup/memory.events", "/sys/fs/cgroup/memory/memory.oom_control")
# testem's report of a browser that went away
BROWSER_GONE = re.compile(r"browser (exited|disconnected)|Browser .*(crashed|disconnected)|"
                          r"Chrome (exited|crashed)|disconnected,? .*reconnect", re.I)
LINT_SCRIPTS = ("lint:js", "lint:hbs")     # fallback when the checkout's ci.yml can't be read
CI_WORKFLOW = Path(".github") / "workflows" / "ci.yml"
CI_LINT_STEP = re.compile(r"^\s*(?:-\s+)?run:\s*npm run (lint[\w:-]*|test:lint[\w-]*)\s*$")
STYLE_STATE = ("scripts/legacy-styles.json", "scripts/style-guards.json")    # what lint:styles --update rewrites


def ci_lint_scripts(checkout):
    """The lint and lint-test `npm run` steps of the checkout's ci.yml, in order (LINT_SCRIPTS when it is
    missing, unreadable or names none)."""
    try:
        text = (Path(checkout) / CI_WORKFLOW).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return LINT_SCRIPTS
    found = []
    for line in text.splitlines():
        m = CI_LINT_STEP.match(line)
        if m and m.group(1) not in found:
            found.append(m.group(1))
    return tuple(found) or LINT_SCRIPTS
LINT_TODO, ESLINT_SUPPRESSIONS = ".lint-todo", "eslint-suppressions.json"    # what the lint fixes rewrite
# A run is stopped when no test result has arrived for TEST_STALL seconds (testem hung, Chrome gone quiet), and in
# any case after TEST_TIMEOUT seconds. Not a fixed short cap: a slower host (2026-12, a 16 vCPU VPS ~6x slower per
# test than the old desktop) needs far longer for the same suite while still reporting a result every few seconds.
# The stall clock starts with the run (Chrome start-up counts) and restarts at every result. Measured on that host with
# 4 browsers: the longest test took 19 s. The backstop plus lint stays under the Bash cap Talos gives Prometheus runs
# (60 min: talos/config.json repoSettings; ai/lib/tests.py BASH_TIMEOUT_MS), so the agent sees this tool's message.
# PROMETHEUS_TEST_STALL / PROMETHEUS_TEST_TIMEOUT in p4m.env.
TEST_STALL = 300
TEST_TIMEOUT = 2400
RESULT_LINE = re.compile(r"^\s*(?:not )?ok \d+\b")     # testem TAP: one line per finished test
STUCK_GRACE = 20          # seconds after a hang marker before the run is stopped (the other tests may still finish)
# Output after which testem never reports completion: no test matched, or QUnit/TestLoader failed globally.
HANG_MARKER = re.compile(r"No tests matched the filter|Global failure|TestLoader Failures", re.I)
BUILD_DONE = re.compile(r"Build successful|Built project successfully|Build Error|Build failed", re.I)
BUILD_FAILED = re.compile(r"Build Error|Build failed", re.I)
# What `ember build --watch` rebuilds on: a sync that touches none of these won't produce a new build.
WATCHED = ("app/", "tests/", "mirage/", "translations/", "config/", "public/", "vendor/", "lib/", "addon/")
# Read once when the build starts: a change needs a fresh builder.
RESTART_ON = ("ember-cli-build.js", "package.json", "testem.js", "config/environment.js")
# Not copied into the prometheus test container (SYNC_TRACKED_ONLY brings some back): generated, large or irrelevant to the tests.
SYNC_EXCLUDE = ("node_modules/", "dist/", "tmp/", "docs/", "coverage/", ".git/", ".idea/")
# Excluded folders that still contribute their tracked files with these suffixes: test:lint-rules reads
# docs/ui/design-system.md. Untracked docs (local prototypes, generated output) stay out.
SYNC_TRACKED_ONLY = {"docs/": (".md",)}


# --- docker helpers -----------------------------------------------------------------------------

_docker = dockercli.run             # module-level, so tests can fake every docker call of this module


def inspect(name):
    """`docker inspect` of one container, or None if it doesn't exist."""
    return dockercli.inspect(name, _docker)


def host_path(source):
    """A bind-mount source as reported by docker, as a host path usable in `-v` (Docker Desktop reports
    some Windows binds as /run/desktop/mnt/host/<drive>/...)."""
    s = str(source).replace("\\", "/")
    m = re.match(r"^/run/desktop/mnt/host/([a-zA-Z])/(.*)$", s)
    if m:
        return f"{m.group(1).upper()}:/{m.group(2)}"
    return s


def norm(path):
    """A path in comparable form (forward slashes, no trailing slash, case-insensitive on Windows)."""
    s = host_path(path).rstrip("/")
    return s.lower() if IS_WINDOWS else s


def mount_source(info, destination):
    """Host source of the bind mount at `destination` in a container, or None."""
    for m in (info or {}).get("Mounts", []):
        if m.get("Destination") == destination and m.get("Type") == "bind":
            return host_path(m["Source"])
    return None


def missing_binds(info):
    """Bind-mount sources of a container that no longer exist on the host (a run folder that was cleaned up)."""
    return [m["Source"] for m in (info or {}).get("Mounts", [])
            if m.get("Type") == "bind" and not Path(host_path(m["Source"])).exists()]


def _key(path):
    return hashlib.sha1(norm(path).encode("utf-8")).hexdigest()[:8]


def memory_bytes(text):
    """Bytes in a docker memory setting such as 4.5g, 512m or 1073741824; ValueError when it isn't one."""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([kmg]?)b?\s*", str(text), re.I)
    if not m:
        raise ValueError(f"not a memory size: {text!r} (e.g. 4.5g)")
    return int(float(m.group(1)) * {"": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}[m.group(2).lower()])


def classify_run(code, oom_before, oom_after, output="", running=True):
    """Why an `ember test` run ended, when it was not the tests: "stopped" when the container is no longer running
    (someone stopped it mid-run), "oom" when the kernel's out-of-memory killer struck (the oom_kill count rose
    with exit 137 or testem reporting its browser gone, or exit 137 when the count can't be read), "killed" for an
    exit 137 the count doesn't explain, else None."""
    if not running:
        return "stopped"
    counted = oom_before is not None and oom_after is not None
    rose = counted and oom_after > oom_before
    if code == 137:
        return "oom" if rose or not counted else "killed"
    if rose and BROWSER_GONE.search(output):
        return "oom"
    return None


def prometheus_containers_without_jobs():
    """Names of p4m-test-prometheus-* containers whose environment lacks the JOBS cap."""
    r = _docker("ps", "-a", "--filter", "name=p4m-test-prometheus-", "--format", "{{.Names}}", check=False)
    names = [n for n in (r.stdout or "").split() if n and not prometheus_deps.is_install_container(n)]
    return [n for n in names if not PrometheusTestContainer.has_jobs(inspect(n))]


_running = dockercli.running


# --- bind-mounted services (gaia-test, hermes) ---------------------------------------------------

class BindTestContainer:
    """A container that runs `base`'s image with its source mount pointed at `checkout`."""

    def __init__(self, base, checkout, dest, wait_port=None):
        self.base = base
        self.checkout = Path(checkout).resolve()
        self.dest = dest
        self.wait_port = wait_port

    def resolve(self):
        """(container name, note): the shared container if it already serves `checkout`, else a
        throwaway one (created or reused)."""
        shared = inspect(self.base)
        if not shared:
            raise TestEnvError(f"{self.base} does not exist - `p4m up` first (its image and settings are reused)")
        source = mount_source(shared, self.dest)
        if _running(shared) and source and norm(source) == norm(self.checkout):
            return self.base, ""
        name = f"p4m-test-{self.base}-{_key(self.checkout)}"
        own = inspect(name)
        if own and _running(own) and norm(mount_source(own, self.dest) or "") == norm(self.checkout) \
                and own["Config"]["Image"] == shared["Config"]["Image"]:
            return name, f"{self.base} serves {source or 'nothing'}; using {name} for {self.checkout}"
        if own:
            _docker("rm", "-f", name)
        self._create(name, shared, source)
        return name, f"{self.base} serves {source or 'nothing'}; started {name} for {self.checkout}"

    def _create(self, name, shared, old_source):
        args = ["run", "-d", "--name", name, "--label", f"{LABEL}={norm(self.checkout)}"]
        networks = list((shared.get("NetworkSettings") or {}).get("Networks") or {})
        if networks:
            args += ["--network", networks[0]]
        for m in shared.get("Mounts", []):
            dest = m["Destination"]
            mode = "" if m.get("RW", True) else ":ro"
            if m["Type"] == "volume":
                args += ["-v", f"{m['Name']}:{dest}{mode}"]
            elif m["Type"] == "bind":
                src = host_path(m["Source"])
                if dest == self.dest:
                    src = self.checkout.as_posix()
                elif old_source and norm(src).startswith(norm(old_source) + "/"):
                    src = (self.checkout / src[len(old_source.rstrip("/")) + 1:]).as_posix()
                args += ["-v", f"{src}:{dest}{mode}"]
        # Same process as the shared container, including compose-level command/entrypoint overrides.
        cfg = shared["Config"]
        entrypoint, command = list(cfg.get("Entrypoint") or []), list(cfg.get("Cmd") or [])
        if entrypoint:
            args += ["--entrypoint", entrypoint[0]]
            command = entrypoint[1:] + command
        if cfg.get("WorkingDir"):
            args += ["-w", cfg["WorkingDir"]]
        if cfg.get("User"):
            args += ["-u", cfg["User"]]
        env_file = Path(os.environ.get("TEMP", "/tmp")) / f"{name}.env"
        env_file.write_text("\n".join(cfg.get("Env") or []) + "\n", encoding="utf-8")
        try:
            _docker(*args, "--env-file", str(env_file), cfg["Image"], *command)
        finally:
            env_file.unlink(missing_ok=True)
        for extra in networks[1:]:
            _docker("network", "connect", extra, name, check=False)
        if self.wait_port:
            probe = (f"for i in $(seq 1 60); do (exec 3<>/dev/tcp/127.0.0.1/{self.wait_port}) 2>/dev/null "
                     f"&& exit 0; sleep 0.5; done; exit 1")
            if _docker("exec", name, "bash", "-c", probe, check=False).returncode != 0:
                raise TestEnvError(f"{name} did not open port {self.wait_port} within 30s "
                                   f"(`docker logs {name}`)")


# --- ares pytest -------------------------------------------------------------------------------
# ares-dev mounts only app/ and its image has no pytest, so an Ares checkout's suite runs in a throwaway container of
# its own on an image that is ares-dev's plus requirements-dev.txt.

ARES_BASE = "ares-dev"
ARES_SRC = "/code"
ARES_IMAGE = "p4m-test-ares"                     # tag: hash of ares-dev's image id and the requirements files
ARES_RESOURCE = "p4m.test.ares"                  # label on those images, for pruning
ARES_BASE_LABEL = "p4m.test.ares.base"           # the ares-dev image id a test image was built from
ARES_REQUIREMENTS = ("requirements.txt", "requirements-dev.txt")


class AresTestImage:
    """The test image for an Ares checkout: ares-dev's image plus requirements-dev.txt, keyed by ares-dev's image id
    and the requirements content, so it is built once and shared by every checkout (a pip install per run would
    download each time)."""

    def __init__(self, checkout, base=ARES_BASE):
        self.checkout = Path(checkout).resolve()
        self.base = base

    def requirements(self):
        """[(name, bytes)] of the checkout's requirements files; TestEnvError without requirements-dev.txt."""
        if not (self.checkout / ARES_REQUIREMENTS[1]).is_file():
            raise TestEnvError(f"{self.checkout} has no {ARES_REQUIREMENTS[1]}")
        return [(n, (self.checkout / n).read_bytes()) for n in ARES_REQUIREMENTS if (self.checkout / n).is_file()]

    def base_image(self):
        """(name, id) of ares-dev's image: the name it was started from, and the id that name has now."""
        shared = inspect(self.base)
        if not shared:
            raise TestEnvError(f"{self.base} does not exist - `p4m up ares` first (its image is reused)")
        name = shared["Config"]["Image"]
        r = _docker("image", "inspect", "--format", "{{.Id}}", name, check=False)
        if r.returncode != 0 or not r.stdout.strip():
            raise TestEnvError(f"image {name} of {self.base} is gone - `p4m up ares` first")
        return name, r.stdout.strip()

    @staticmethod
    def tag(base_id, requirements):
        return f"{ARES_IMAGE}:{_content_hash(base_id, *(x for pair in requirements for x in pair))}"

    @staticmethod
    def build(base_name, base_id, tag, requirements):
        """Build `tag` FROM `base_name` (BuildKit can't build from a bare id) with requirements-dev.txt installed,
        unless it exists. True if built."""
        if image_exists(tag):
            return False
        with tempfile.TemporaryDirectory(prefix="p4m-test-ares-") as context:
            for name, data in requirements:
                (Path(context) / name).write_bytes(data)
            (Path(context) / "Dockerfile").write_text(
                f"FROM {base_name}\nCOPY requirements*.txt /tmp/p4m-req/\n"
                f"RUN pip install --no-cache-dir --progress-bar off --retries 10 -r /tmp/p4m-req/{ARES_REQUIREMENTS[1]}\n",
                encoding="utf-8")
            _docker("build", "-t", tag, "--label", f"{ARES_RESOURCE}=image", "--label", f"{ARES_BASE_LABEL}={base_id}",
                    context)
        return True


def prune_ares(base_id):
    """Remove the Ares test images built from an ares-dev image other than `base_id` that no container uses (images
    of the current one stay, so parallel runs with different requirements never remove each other's). Returns their
    tags."""
    out = _docker("image", "ls", "--filter", f"label={ARES_RESOURCE}=image", "--format",
                  f'{{{{.Repository}}}}:{{{{.Tag}}}}\t{{{{.Label "{ARES_BASE_LABEL}"}}}}').stdout
    removed = []
    for line in out.splitlines():
        tag, _, built_from = line.partition("\t")
        if built_from != base_id and "<none>" not in tag and not _in_use("image", tag):
            if _docker("image", "rm", tag, check=False).returncode == 0:
                removed.append(tag)
    return removed


class AresSuite:
    """One run of an Ares checkout's pytest suite: its test image (built if missing, then the stale ones pruned) and
    a throwaway container on it. The container gets no network and none of ares-dev's environment (the Anthropic
    key, the Gaia client secret), so the unit tests reach no live service; it writes no cache into the checkout, and
    is labelled with the checkout so `p4m test clean` finds a run whose client was killed. The output is quiet with a
    FAILED/ERROR line per failure in its short summary, which ai's `_pytest_result` parses."""

    def __init__(self, checkout, image=None):
        self.checkout = Path(checkout).resolve()
        self.image = image or AresTestImage(self.checkout)

    def prepare(self):
        """(tag, notes): the test image, built if missing; a build prunes the images of older ares-dev images."""
        requirements = self.image.requirements()
        name, base_id = self.image.base_image()
        tag = self.image.tag(base_id, requirements)
        with preparing(tag):
            if not self.image.build(name, base_id, tag, requirements):
                return tag, []
        removed = prune_ares(base_id)
        return tag, [f"built {tag} ({name} + {ARES_REQUIREMENTS[1]})"] + (
            [f"removed unused {', '.join(removed)}"] if removed else [])

    def command(self, tag):
        return ["docker", "run", "--rm", "--label", f"{LABEL}={norm(self.checkout)}", "--network", "none",
                "-v", f"{self.checkout.as_posix()}:{ARES_SRC}", "-w", ARES_SRC,
                "-e", f"PYTHONPATH={ARES_SRC}", "-e", "PYTHONDONTWRITEBYTECODE=1",
                tag, "python", "-m", "pytest", "-q", "-rfE", "-p", "no:cacheprovider"]

    def run(self, say=print):
        """Prepare the image and run the suite, its output going to ours; the pytest exit code."""
        tag, notes = self.prepare()
        for note in notes:
            say(note)
        return subprocess.run(self.command(tag), stdin=subprocess.DEVNULL).returncode


# --- copied-source containers (gaia, prometheus) -------------------------------------------------

def _ls_files(checkout, *flags):
    out = subprocess.run(["git", "-C", str(checkout), "ls-files", *flags, "-z"],
                         capture_output=True, check=True).stdout.decode("utf-8", "replace")
    return [f for f in out.split("\0") if f]


def _tracked_files(checkout, exclude=SYNC_EXCLUDE, tracked_only=None):
    """Tracked plus untracked-but-not-ignored files of a checkout, minus the `exclude` prefixes, plus the
    tracked files with the given suffixes under the `tracked_only` {prefix: suffixes} folders."""
    files = [f for f in _ls_files(checkout, "-co", "--exclude-standard") if not f.startswith(exclude)]
    if tracked_only:
        tracked = _ls_files(checkout, "-c")
        for prefix, suffixes in tracked_only.items():
            files += [f for f in tracked if f.startswith(prefix) and f.endswith(suffixes)]
    return files


def _safe_member(name):
    """A relative tar member name that stays inside the folder it is extracted to."""
    parts = name.replace("\\", "/").split("/")
    return bool(name) and not name.startswith("/") and ":" not in parts[0] and ".." not in parts


class CopiedSourceContainer:
    """A container holding a copy of a checkout at `root`, kept current by an incremental sync."""

    root = "/"
    exclude = SYNC_EXCLUDE
    tracked_only = None     # {prefix: suffixes}: tracked files in otherwise excluded folders that are copied
    owner = None            # user the copied files belong to (None: the container's default user)
    lf_suffixes = ()        # text files copied with LF line endings, whatever the checkout has

    def content(self, rel, data):
        """The bytes to copy for a file when its line endings are normalised, else None (copy it as is)."""
        if self.lf_suffixes and rel.endswith(self.lf_suffixes) and b"\r\n" in data:
            return data.replace(b"\r\n", b"\n")
        return None

    def __init__(self, checkout, state_dir, prefix):
        self.checkout = Path(checkout).resolve()
        self.name = f"{prefix}-{_key(self.checkout)}"
        self.manifest_file = Path(state_dir) / f"{self.name}.manifest.json"

    def _synced(self, rel):
        """Whether a file at `rel` belongs in the container: not excluded, or one of the tracked_only files."""
        if not rel.startswith(self.exclude):
            return True
        return any(rel.startswith(prefix) and rel.endswith(suffixes)
                   for prefix, suffixes in (self.tracked_only or {}).items())

    def sync(self, merge=None):
        """Copy new/changed files in and delete removed ones. Returns the paths changed.

        With a devmerge.DevMerge, its files are copied from git (a None one is left out) instead of the checkout:
        the container then holds the working tree merged with dev. Their manifest stamp is the blob, so a dev
        that hasn't moved copies nothing again, and the checkout's copy is pushed once they no longer differ.
        """
        old = json.loads(self.manifest_file.read_text(encoding="utf-8")) if self.manifest_file.exists() else {}
        overlay = {rel: b for rel, b in (merge.files if merge else {}).items() if self._synced(rel)}
        new, changed, blobs = {}, [], {}
        for rel, blob in overlay.items():
            if blob is None:
                continue
            stamp = ["git", blob.sha, blob.mode]
            new[rel] = stamp
            if old.get(rel) != stamp:
                changed.append(rel)
                blobs[rel] = blob
        for rel in _tracked_files(self.checkout, self.exclude, self.tracked_only):
            if rel in overlay:
                continue
            p = self.checkout / rel
            try:
                st = p.stat()
            except FileNotFoundError:          # tracked but deleted in the working tree
                continue
            stamp = [st.st_mtime_ns, st.st_size]
            new[rel] = stamp
            if old.get(rel) != stamp:
                changed.append(rel)
        removed = sorted(set(old) - set(new))
        user = ["-u", self.owner] if self.owner else []
        if changed:
            buf = io.BytesIO()
            data = devmerge.read_blobs(self.checkout, [b.sha for b in blobs.values()])
            with tarfile.open(fileobj=buf, mode="w") as tar:
                for rel in changed:
                    if rel in blobs:
                        self._add_blob(tar, rel, blobs[rel], data[blobs[rel].sha])
                    else:
                        self._add(tar, rel)
            keep_owner = ["--no-same-owner"] if self.owner else []
            _docker("exec", "-i", *user, self.name, "tar", "-x", *keep_owner, "-C", self.root,
                    input=buf.getvalue(), text=False)
        for i in range(0, len(removed), 200):
            _docker("exec", *user, self.name, "rm", "-f", "--", *[f"{self.root}/{r}" for r in removed[i:i + 200]])
        self.manifest_file.parent.mkdir(parents=True, exist_ok=True)
        self.manifest_file.write_text(json.dumps(new), encoding="utf-8")
        return changed + removed

    def forget(self, *rels):
        """Drop files, or every file under a folder, from the sync manifest, so the next sync copies them in
        again (for paths something changed inside the container)."""
        if not self.manifest_file.exists():
            return
        manifest = json.loads(self.manifest_file.read_text(encoding="utf-8"))
        manifest = {k: v for k, v in manifest.items()
                    if not any(k == rel or k.startswith(rel + "/") for rel in rels)}
        self.manifest_file.write_text(json.dumps(manifest), encoding="utf-8")

    def _add(self, tar, rel):
        path = self.checkout / rel
        data = self.content(rel, path.read_bytes()) if self.lf_suffixes else None
        if data is None:
            tar.add(str(path), arcname=rel, recursive=False)
            return
        info = tar.gettarinfo(str(path), arcname=rel)
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))

    def _add_blob(self, tar, rel, blob, data):
        normalised = self.content(rel, data)
        data = data if normalised is None else normalised
        info = tarfile.TarInfo(rel)
        info.size, info.mtime = len(data), int(time.time())
        info.mode = 0o755 if blob.mode == "100755" else 0o644
        tar.addfile(info, io.BytesIO(data))

    def fetch(self, pattern):
        """Copy the container's files matching a shell glob relative to `root` (e.g. `output/*.json`) back
        into the checkout. Returns the relative paths copied. `pattern` goes into a shell unquoted: pass
        only trusted constants."""
        script = f'cd {self.root} && set -- {pattern} && [ -e "$1" ] || exit 0; tar -cf - -- "$@"'
        data = _docker("exec", self.name, "sh", "-c", script, text=False).stdout
        copied = []
        if not data:
            return copied
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as tar:
            for m in tar.getmembers():
                if not m.isfile() or not _safe_member(m.name):
                    continue
                target = self.checkout / m.name
                if not target.resolve().is_relative_to(self.checkout):   # a symlinked folder in the checkout
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(tar.extractfile(m).read())
                copied.append(m.name)
        return copied


# --- gaia ----------------------------------------------------------------------------------------

GAIA_ROOT = "/var/www/html"
# vendor/ is gaia-test's volume; the rest isn't needed to run Gaia or its tests.
GAIA_SYNC_EXCLUDE = (".git/", ".idea/", ".cursor/", "vendor/")
# Folders Gaia writes at runtime, mostly git-ignored (so never copied): created and kept writable.
GAIA_WRITABLE = ("logs", "logs/tests", "output", "filesystem", "filesystem/uploads", "filesystem/img",
                 "filesystem/img/user", "filesystem/translations", "filesystem/tmp")
# Written into the test container only (gaia-dev keeps its settings). Timestamps are checked on every
# request, so the next request after a sync runs the new code.
# OPcache is loaded only where PHP doesn't build it in (PHP 8.5 does): loading it twice makes every php start warn
# "Failed loading Zend extension", which the PHP diagnostics gate counts as an entry in Gaia code. POSIX sh (the
# startup command runs under the image's sh).
OPCACHE_LOAD = "php -n -m | grep -qx 'Zend OPcache' || echo zend_extension=opcache"
GAIA_TEST_INI = ("opcache.enable=1", "opcache.validate_timestamps=1",
                 "opcache.revalidate_freq=0", "opcache.memory_consumption=128",
                 "opcache.max_accelerated_files=20000")
GAIA_TEST_INI_FILE = "/usr/local/etc/php/conf.d/zz-p4m-test.ini"
REPORTS = "output/api-tester-*-report.json"
# The PHP diagnostics gate of Gaia CI (docs/dev/php-diagnostics-gate.md): the logs PHPUnit and Apache write, which a
# run starts empty, then php -l's log and the report that fails on any entry in Gaia code.
DIAGNOSTICS_LOGS = ("logs/php-diagnostics-phpunit.log", "logs/php-diagnostics.log")
LINT_LOG = "logs/php-lint.log"
DIAGNOSTICS_REPORT = "tools/quality/deprecations-report.php"
# a test run's processes in a gaia test container (ps args): one running when a run takes the container is an orphan
RUN_PROCESS = re.compile(r"(?:^|\s)\S*(?:run-api-tests\.sh|vendor/bin/phpunit|tools/api-tester/\S+)(?:\s|$)")


def dockerfile_php_version(checkout):
    """The PHP version the checkout's Dockerfile builds on, from its FROM tag (`...gaia-env:8.5.12-phalcon5.23.0`
    gives 8.5.12), or "" when there is no Dockerfile or its tag names no version."""
    try:
        text = (Path(checkout) / "Dockerfile").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    m = re.search(r"^FROM\s+\S+:(\d+\.\d+(?:\.\d+)?)", text, re.M | re.I)
    return m.group(1) if m else ""


def outdated_php(wanted, actual):
    """True when a container's PHP `actual` differs from the Dockerfile's `wanted` (compared on the parts `wanted`
    names, so a tag of 8.5 accepts 8.5.12). Unknown on either side is not outdated."""
    if not wanted or not actual:
        return False
    parts = wanted.split(".")
    return actual.split(".")[:len(parts)] != parts


OUTDATED_MESSAGE = ("the gaia test container runs PHP {actual} but the checkout's Dockerfile builds on PHP {wanted}: "
                    "its base image is outdated. Rebuild it with `p4m build` then `p4m up --build gaia-test` "
                    "(and `p4m test clean`), then run the tests again")


class GaiaTestContainer(CopiedSourceContainer):
    """gaia-test's image, network, env and volumes, with the checkout copied in instead of bind-mounted."""

    root = GAIA_ROOT
    exclude = GAIA_SYNC_EXCLUDE
    owner = "www-data"      # as in the image, so Apache can write where Gaia expects to

    def __init__(self, checkout, state_dir, base="gaia-test", slot=None, db_name=None):
        super().__init__(checkout, state_dir, "p4m-test-gaia")
        self.base = base
        self.slot = slot
        self.db_name = db_name          # overrides gaia-test's DB_NAME (a slot's database)
        if slot:
            self.name = f"p4m-test-gaia-slot{slot}"
            self.manifest_file = Path(state_dir) / f"{self.name}.manifest.json"
        self.checkout_file = Path(state_dir) / f"{self.name}.checkout"

    @property
    def label(self):
        """`p4m.test` label value: the checkout, or `slot<k>` for a slot (it serves any checkout)."""
        return f"slot{self.slot}" if self.slot else norm(self.checkout)

    def ensure(self, fresh=False):
        """Create the container unless one is running from gaia-test's current image with every bind source
        still present. Returns True if it was (re)created (the next sync copies everything)."""
        shared = inspect(self.base)
        if not shared:
            raise TestEnvError(f"{self.base} does not exist - `p4m up` first (its image and settings are reused)")
        own = inspect(self.name)
        if own and not fresh and _running(own) and own.get("Image") == shared.get("Image") \
                and not missing_binds(own) \
                and own.get("Args") == self.startup_args(shared):  # started as this code starts it (the test ini)
            if self._holds_checkout():
                return False
            self.empty()           # a slot that last ran another checkout: copy this one in from scratch
            return True
        if own:
            _docker("rm", "-f", self.name)
        self._create(shared)
        self.empty()               # the image holds an old copy of the source
        return True

    def php_version(self):
        """The PHP version the container runs (e.g. 8.5.12), or "" when it can't be read."""
        r = _docker("exec", self.name, "php", "-r", "echo PHP_VERSION;", check=False)
        m = re.match(r"\d+\.\d+(?:\.\d+)?", (r.stdout or "").strip()) if r.returncode == 0 else None
        return m.group(0) if m else ""

    def _holds_checkout(self):
        """Whether the container's tree is this checkout's (a slot's is whichever checkout ran there last)."""
        if not self.slot:
            return True
        try:
            return self.checkout_file.read_text(encoding="utf-8").strip() == norm(self.checkout)
        except OSError:
            return False

    def empty(self):
        """Start from an empty tree (vendor is a volume); the next sync copies everything."""
        _docker("exec", self.name, "sh", "-c",
                f"find {self.root} -mindepth 1 -maxdepth 1 ! -name vendor -exec rm -rf {{}} +")
        self.manifest_file.unlink(missing_ok=True)
        self.checkout_file.parent.mkdir(parents=True, exist_ok=True)
        self.checkout_file.write_text(norm(self.checkout), encoding="utf-8")
        self.make_writable()        # root-run steps (api-tester reports) create these next: never root-only
        self.clear_diagnostics()    # the logs the PHP diagnostics gate reads exist again, empty

    def run_args(self, shared):
        """(`docker run` arguments before the image, image and command) for a container like `shared`,
        without its source mount."""
        args = ["run", "-d", "--name", self.name, "--label", f"{LABEL}={self.label}"]
        networks = list((shared.get("NetworkSettings") or {}).get("Networks") or {})
        if networks:
            args += ["--network", networks[0]]
        old_source = mount_source(shared, self.root)
        for m in shared.get("Mounts", []):
            dest = m["Destination"]
            mode = "" if m.get("RW", True) else ":ro"
            if m["Type"] == "volume":
                args += ["-v", f"{m['Name']}:{dest}{mode}"]
            elif m["Type"] == "bind" and dest != self.root:
                src = host_path(m["Source"])
                if old_source and norm(src).startswith(norm(old_source) + "/"):
                    src = (self.checkout / src[len(old_source.rstrip("/")) + 1:]).as_posix()
                args += ["-v", f"{src}:{dest}{mode}"]
        cfg = shared["Config"]
        if cfg.get("User"):
            args += ["-u", cfg["User"]]
        args += ["-w", cfg.get("WorkingDir") or self.root, "--entrypoint", "sh"]
        # gaia-test's process, after writing the test-only PHP ini
        ini = "\\n".join(GAIA_TEST_INI)
        command = ["-c", f"{{ {OPCACHE_LOAD}; printf '{ini}\\n'; }} > {GAIA_TEST_INI_FILE} && exec \"$@\"", "sh",
                   *(cfg.get("Entrypoint") or []), *(cfg.get("Cmd") or [])]
        return args, cfg["Image"], command

    def startup_args(self, shared):
        """The arguments of the container's startup command (docker inspect's `Args`): writes the test ini, then runs
        gaia-test's process."""
        return self.run_args(shared)[2]

    def env(self, shared):
        """gaia-test's environment with Xdebug off (it only slows the suite down), on the slot's database."""
        dropped = ("XDEBUG_MODE=",) + (("DB_NAME=",) if self.db_name else ())
        return [e for e in shared["Config"].get("Env") or [] if not e.startswith(dropped)] \
            + ["XDEBUG_MODE=off"] + ([f"DB_NAME={self.db_name}"] if self.db_name else [])

    def _create(self, shared):
        args, image, command = self.run_args(shared)
        env_file = Path(os.environ.get("TEMP", "/tmp")) / f"{self.name}.env"
        env_file.write_text("\n".join(self.env(shared)) + "\n", encoding="utf-8")
        try:
            _docker(*args, "--env-file", str(env_file), image, *command)
        finally:
            env_file.unlink(missing_ok=True)
        for extra in list((shared.get("NetworkSettings") or {}).get("Networks") or {})[1:]:
            _docker("network", "connect", extra, self.name, check=False)
        self._wait_http()

    def _wait_http(self):
        probe = ("for i in $(seq 1 60); do (exec 3<>/dev/tcp/127.0.0.1/80) 2>/dev/null "
                 "&& exit 0; sleep 0.5; done; exit 1")
        if _docker("exec", self.name, "bash", "-c", probe, check=False).returncode != 0:
            raise TestEnvError(f"{self.name} did not open port 80 within 30s (`docker logs {self.name}`)")

    def run_processes(self):
        """`pid command` of each test process (api-tester, phpunit, harness) running in the container; [] when it
        isn't running. Under the container's lock none is the caller's: they are left by a killed run, whose
        host-side `docker exec` died without stopping them."""
        r = _docker("top", self.name, "-o", "pid,args", check=False)
        if r.returncode != 0:
            return []
        lines = [l.strip() for l in (r.stdout or "").splitlines()[1:]]
        return [l for l in lines if l and RUN_PROCESS.search(l.split(None, 1)[-1])]

    def stop_run_processes(self):
        """Restart the container if test processes are still running in it (they would keep writing the tree while
        it is emptied and copied); returns their `pid command` lines. The tree and volumes survive a restart."""
        found = self.run_processes()
        if found:
            _docker("restart", "-t", "5", self.name)
            self._wait_http()
        return found

    def make_writable(self):
        """Create the runtime folders git ignores; Apache (www-data) and root-run tools both write them."""
        dirs = " ".join(GAIA_WRITABLE)
        _docker("exec", "-w", self.root, self.name, "sh", "-c",
                f"mkdir -p {dirs} && chmod 777 {dirs} && chmod -R a+rwX logs output", check=False)

    def runtime_owners(self):
        """`folder owner mode` for each existing runtime folder, for the message of a failed copy ("" if unreadable)."""
        dirs = " ".join(GAIA_WRITABLE)
        r = _docker("exec", "-w", self.root, self.name, "sh", "-c",
                    f"stat -c '%n %U %a' {dirs} 2>/dev/null", check=False)
        return "; ".join(l for l in (r.stdout or "").splitlines() if l.strip())

    def clear_reports(self):
        """Remove earlier runs' api-tester reports, so only this run's are copied back."""
        _docker("exec", "-w", self.root, self.name, "sh", "-c", f"rm -f {REPORTS}", check=False)

    def fetch_reports(self):
        return self.fetch(REPORTS)

    def clear_diagnostics(self):
        """Start the PHP diagnostics logs empty and writable by Apache (www-data) and root-run PHPUnit, as CI does."""
        script = " && ".join(f"rm -f {log} && install -m 666 /dev/null {log}" for log in DIAGNOSTICS_LOGS)
        _docker("exec", "-w", self.root, self.name, "sh", "-c", script)

    def diagnostics_command(self):
        """The command line of CI's PHP diagnostics gate in the container: php -l on every PHP file, then the report
        over the three logs, exiting 1 on any entry in Gaia code, or on a missing log ("Cannot read": clear_diagnostics
        creates them, so the gate never passes on logs nobody wrote)."""
        logs = " ".join(DIAGNOSTICS_LOGS)
        script = (f"bash tools/quality/lint-php.sh {LINT_LOG} && "
                  f"php {DIAGNOSTICS_REPORT} --fail-on-gaia {logs} {LINT_LOG}")
        return ["docker", "exec", "-w", self.root, self.name, "sh", "-c", script]


# --- prometheus image and dependencies -----------------------------------------------------------
#
# A Prometheus test container runs on an image built from the checkout's own Dockerfile, with node_modules in a
# volume installed by that image's npm from the checkout's package.json (+ lockfile). Both are keyed by content
# hash and shared by every checkout with the same files; the dev stack's image and node_modules volume are never
# used. The image is built from a context holding only the Dockerfile and a stub package.json, so it depends on
# the Dockerfile alone (the source is copied in later, the dependencies live in the volume). The install itself
# (a detached, name-locked npm container per volume) is prometheus_deps.py.

PROMETHEUS_IMAGE = "p4m-test-prometheus"            # tag: the Dockerfile's hash
STUB_PACKAGE = '{"name": "p4m-test-prometheus-base", "private": true}\n'
# Locks of the images and volumes being prepared: machine-wide, so runs from any workspace see each other.
LOCK_DIR = Path(tempfile.gettempdir()) / "p4m-test-locks"
LOCK_WAIT = 1800                                    # seconds to wait for another run's build or install


def _content_hash(*parts):
    h = hashlib.sha256()
    for p in parts:
        h.update(p.replace(b"\r\n", b"\n") if isinstance(p, bytes) else p.encode("utf-8"))
        h.update(b"\0")
    return h.hexdigest()[:12]


def prometheus_keys(checkout):
    """(image tag, node_modules volume) for a Prometheus checkout. The volume's key includes the image tag: the
    same package.json installed by another npm resolves differently."""
    checkout = Path(checkout)
    dockerfile = checkout / "Dockerfile"
    if not dockerfile.is_file():
        raise TestEnvError(f"{checkout} has no Dockerfile to build the test image from")
    if not (checkout / "package.json").is_file():
        raise TestEnvError(f"{checkout} has no package.json")
    image = f"{PROMETHEUS_IMAGE}:{_content_hash(dockerfile.read_bytes(), STUB_PACKAGE)}"
    deps = [image]
    for name in PROMETHEUS_LOCKFILES:
        f = checkout / name
        if f.is_file():
            deps += [name, f.read_bytes()]
    return image, PROMETHEUS_DEPS + _content_hash(*deps)


def _lock_file(name):
    return LOCK_DIR / (re.sub(r"[^\w.-]", "_", name) + ".lock")


def _waiting(path):
    print(f"waiting for another run preparing the same test image or dependencies ({path.name})",
          file=sys.stderr, flush=True)


@contextmanager
def preparing(name):
    """Hold the lock of an image or volume while it is built or installed and the container that uses it is made."""
    try:
        with filelock.held(_lock_file(name), wait_seconds=LOCK_WAIT, on_wait=_waiting):
            yield
    except filelock.LockTimeout as e:
        raise TestEnvError(str(e))


def image_exists(tag):
    return _docker("image", "inspect", tag, check=False).returncode == 0


def build_image(checkout, tag):
    """Build `tag` from the checkout's Dockerfile, unless it exists (another run may have built it meanwhile)."""
    with preparing(tag):
        return _build_image(checkout, tag)


def _build_image(checkout, tag):
    """build_image() for a caller already holding preparing(tag)."""
    if image_exists(tag):
        return False
    print(f"building test image {tag} from {Path(checkout) / 'Dockerfile'} (takes a few minutes once)",
          file=sys.stderr, flush=True)
    with tempfile.TemporaryDirectory(prefix="p4m-test-image-") as context:
        shutil.copyfile(Path(checkout) / "Dockerfile", Path(context) / "Dockerfile")
        (Path(context) / "package.json").write_text(STUB_PACKAGE, encoding="utf-8")
        _docker("build", "-t", tag, "--label", f"{PROMETHEUS_RESOURCE}=image", context)
    return True


def deps_stamp(image, volume):
    """The key of the install a node_modules volume holds ("" for none, an unfinished one or a broken one)."""
    return prometheus_deps.deps_stamp(_docker, image, volume)


def install_deps(checkout, image, volume):
    """Install the checkout's package.json (+ lockfile) into `volume` with the image's npm, unless it holds that
    install already. Call it holding preparing(volume). Returns True if it installed."""
    return prometheus_deps.PrometheusDepsInstaller(checkout, image, volume, _docker, LOCK_WAIT).install()


def prometheus_ready(checkout):
    """Whether the checkout's test image exists and its node_modules volume holds a finished install, so a test
    container needs no cold build or install. Cheap: an image and a volume inspect, then one `docker run --rm`
    reading the stamp; a missing volume is not created by the check. Raises TestEnvError (no Dockerfile, docker)."""
    image, volume = prometheus_keys(checkout)
    return (image_exists(image) and _docker("volume", "inspect", volume, check=False).returncode == 0
            and deps_stamp(image, volume) == volume)


def prepare_prometheus(checkout):
    """Build the checkout's test image and install its node_modules volume, as ensure() would (volume lock, then
    the image's inside build_image), but make no container. Returns (built, installed): (False, False) when both
    were ready. Best effort: the locks are released on return, so a prune (`p4m test clean`, `talos gc`) before the
    first test container uses them can remove them again, and that run then builds and installs itself."""
    image, volume = prometheus_keys(checkout)
    with preparing(volume):
        built = build_image(checkout, image)
        installed = install_deps(checkout, image, volume)
    return built, installed


def _labelled(what):
    """Names of the Prometheus test images ("image") or node_modules volumes ("deps")."""
    if what == "image":
        cmd, fmt = ("image", "ls"), "{{.Repository}}:{{.Tag}}"
    else:
        cmd, fmt = ("volume", "ls"), "{{.Name}}"
    out = _docker(*cmd, "--filter", f"label={PROMETHEUS_RESOURCE}={what}", "--format", fmt).stdout
    return [n for n in out.split() if "<none>" not in n]


def _in_use(what, name):
    """Whether any container (running or not) is on the image / mounts the volume."""
    flt = f"ancestor={name}" if what == "image" else f"volume={name}"
    return bool(_docker("ps", "-a", "-q", "--filter", flt).stdout.strip())


def prune_prometheus():
    """Remove the Prometheus test images and node_modules volumes no container uses. Each is checked and removed
    holding its lock, and skipped while a run holds it (preparing it, or making a container on it). Stopped install
    containers go first, so only a running install keeps a volume. Returns the names of the images and volumes
    removed."""
    if any(filelock.is_held(p) for p in LOCK_DIR.glob("*.lock")):
        return []                       # a run is preparing: leave everything to the next prune
    prometheus_deps.prune_stopped_installs(_docker, _lock_file)
    removed = []
    for what, rm in (("deps", ("volume", "rm")), ("image", ("image", "rm"))):   # volumes first
        for name in _labelled(what):
            try:
                with filelock.held(_lock_file(name), wait_seconds=0):
                    if not _in_use(what, name) and _docker(*rm, name, check=False).returncode == 0:
                        removed.append(name)
            except filelock.LockTimeout:
                continue
    return removed


# --- prometheus ----------------------------------------------------------------------------------

class PrometheusTestContainer(CopiedSourceContainer):
    """Source copied in, incremental test build kept warm, `ember test --path` per run."""

    root = "/prometheus"
    tracked_only = SYNC_TRACKED_ONLY
    # template-lint todos hash the source, line endings included: a CRLF checkout (Windows) must lint as LF
    lf_suffixes = (".hbs", ".js", ".json")

    def __init__(self, checkout, state_dir, memory=PROMETHEUS_MEMORY, parallel=PROMETHEUS_PARALLEL):
        super().__init__(checkout, state_dir, "p4m-test-prometheus")
        self.parallel = parallel
        self.memory = memory
        self.memory_limit = memory_bytes(memory)

    def has_memory_limit(self, info):
        """True when a container runs with this box's memory limit."""
        return (info or {}).get("HostConfig", {}).get("Memory") == self.memory_limit

    def run_args(self, image, volume):
        """`docker run` arguments of the test container."""
        return ["run", "-d", "--name", self.name, "--label", f"{LABEL}={norm(self.checkout)}",
                "--memory", self.memory, "-v", f"{volume}:/prometheus/node_modules", "-e", "CI=true",
                "-e", "TRAVIS=true", "-e", f"JOBS={PROMETHEUS_JOBS}",
                "-w", "/prometheus", "--entrypoint", "sh", image, "-c", "sleep infinity"]

    def oom_kills(self):
        """The container's cgroup oom_kill count, or None when it can't be read."""
        r = _docker("exec", self.name, "sh", "-c", f"cat {' '.join(CGROUP_EVENTS)} 2>/dev/null", check=False)
        m = re.search(r"^oom_kill\s+(\d+)", r.stdout or "", re.M)
        return int(m.group(1)) if m else None

    def is_running(self):
        """Whether the container is running (False once something stopped or removed it)."""
        return _running(inspect(self.name))

    @staticmethod
    def has_jobs(info):
        """True when a container's environment carries JOBS=PROMETHEUS_JOBS."""
        return f"JOBS={PROMETHEUS_JOBS}" in (info or {}).get("Config", {}).get("Env", [])

    @staticmethod
    def runs_on(info, image, volume):
        """True when a container runs on `image` with `volume` as its node_modules."""
        mounts = (info or {}).get("Mounts", [])
        return (info or {}).get("Config", {}).get("Image") == image and any(
            m.get("Type") == "volume" and m.get("Name") == volume and m.get("Destination") == "/prometheus/node_modules"
            for m in mounts)

    # container lifecycle
    def ensure(self, fresh=False):
        """Create the container unless one runs on the checkout's current image and dependencies (a changed
        Dockerfile or package.json gets a new one). Returns True if it was (re)created."""
        image, volume = prometheus_keys(self.checkout)
        own = inspect(self.name)
        if own and (fresh or not _running(own)):
            _docker("rm", "-f", self.name)
            own = None
        if own and not (self.has_jobs(own) and self.has_memory_limit(own) and self.runs_on(own, image, volume)):
            _docker("rm", "-f", self.name)      # older settings, or the Dockerfile / package.json changed
            own = None
        if own:
            return False
        # Lock order is always volume, then image (here and in build_image), so two runs can't deadlock. Each lock
        # is held until the container uses its resource, so prune_prometheus() can't remove it before then.
        with preparing(volume):
            build_image(self.checkout, image)
            install_deps(self.checkout, image, volume)
            with preparing(image):
                _build_image(self.checkout, image)      # again, in case a prune removed it after the install
                _docker(*self.run_args(image, volume))
        # The image holds an old copy of the source: start from an empty tree (node_modules is a volume).
        _docker("exec", self.name, "sh", "-c",
                "find /prometheus -mindepth 1 -maxdepth 1 ! -name node_modules -exec rm -rf {} +")
        self.manifest_file.unlink(missing_ok=True)
        return True

    # incremental build
    def _build_log(self):
        r = _docker("exec", self.name, "sh", "-c", f"cat {BUILD_LOG} 2>/dev/null", check=False)
        return r.stdout or ""

    def build_count(self):
        """Builds finished so far. Read it BEFORE sync(): a small change rebuilds faster than the copy returns."""
        return len(BUILD_DONE.findall(self._build_log()))

    def _builder_running(self):
        r = _docker("exec", self.name, "sh", "-c", BUILDER_RUNNING_SCRIPT, check=False)
        return r.returncode == 0

    def _stop_builder(self):
        _docker("exec", self.name, "sh", "-c", STOP_BUILDER_SCRIPT, check=False)

    def stale_builders(self):
        """Pids of processes holding the build log open that are not p4m's own watch build (its process group)."""
        r = _docker("exec", self.name, "sh", "-c", STALE_SCRIPT, check=False)
        return [int(p) for p in (r.stdout or "").split() if p.isdigit()]

    def kill_stale_builders(self):
        """Kill orphaned watchers (e.g. renamed to plain `ember`, so pgrep -f 'ember build' misses them)."""
        pids = self.stale_builders()
        if pids:
            _docker("exec", self.name, "kill", "-9", *map(str, pids), check=False)
        return pids

    def build(self, changed, before=None, timeout=900, progress=30):
        """Make sure the test build is current after syncing `changed` paths. Returns (ok, message).

        `before` is build_count() taken before the sync; without it the count is read now (racy after a copy).
        """
        self.kill_stale_builders()
        if any(c in RESTART_ON for c in changed) and self._builder_running():
            self._stop_builder()
        if before is None:
            before = self.build_count()
        if not self._builder_running():
            _docker("exec", "-d", self.name, "sh", "-c",
                    f"echo $$ > {BUILD_PID}; cd /prometheus && exec ./node_modules/.bin/ember build "
                    f"--environment=test --output-path={BUILD_DIR} --watch > {BUILD_LOG} 2>&1")
            before, changed = 0, ["(new build)"]
        elif changed and not any(c.startswith(WATCHED) for c in changed):
            return True, "build current (changed files are outside the build)"
        if not changed and before:
            return True, "build current"
        deadline = time.time() + timeout
        last, stable_since = None, time.time()
        next_note = time.time() + progress
        while time.time() < deadline:
            log = self._build_log()
            done = len(BUILD_DONE.findall(log))
            if log != last:
                last, stable_since = log, time.time()
            if progress and time.time() >= next_note:
                next_note = time.time() + progress
                print(f"waiting for the test build, {done} builds seen, last log write "
                      f"{int(time.time() - stable_since)}s ago", file=sys.stderr, flush=True)
            # a new build result, and nothing written for 2s (a sync can trigger two rebuilds)
            if done > before and time.time() - stable_since >= 2:
                tail = log[log.rfind("\n", 0, max(0, len(log) - 2000)) + 1:]
                failed = list(BUILD_FAILED.finditer(log))
                ok_marks = list(re.finditer(r"Build successful|Built project successfully", log, re.I))
                if failed and (not ok_marks or failed[-1].start() > ok_marks[-1].start()):
                    return False, "test build failed:\n" + tail.strip()[-1500:]
                return True, "build updated"
            if not self._builder_running():
                return False, "ember build stopped:\n" + log.strip()[-1500:]
            time.sleep(1)
        return False, f"test build did not finish within {timeout}s ({BUILD_LOG} in {self.name})"

    def build_app(self, out_dir, env, timeout=1200):
        """A development build of the synced source (`ember build --environment=development` with `env`, e.g.
        API_HOST_DEV), copied to `out_dir` on the host, which is emptied first. Runs next to the watch test build,
        in its own output folder. Returns (ok, message)."""
        flags = [a for k, v in sorted(env.items()) for a in ("-e", f"{k}={v}")]
        try:
            r = _docker("exec", *flags, "-w", "/prometheus", self.name, "sh", "-c",
                        f"rm -rf {APP_DIR} && exec ./node_modules/.bin/ember build --environment=development "
                        f"--output-path={APP_DIR} 2>&1", check=False, timeout=timeout)
        except DockerTimeout:
            return False, f"the development build did not finish within {timeout}s"
        if r.returncode != 0:
            return False, "development build failed:\n" + (r.stdout or r.stderr or "").strip()[-1500:]
        out = Path(out_dir)
        shutil.rmtree(out, ignore_errors=True)
        out.parent.mkdir(parents=True, exist_ok=True)
        _docker("cp", f"{self.name}:{APP_DIR}/.", str(out))
        return True, f"development build copied to {out}"

    def has_ember_exam(self):
        """True when the checkout's package.json lists ember-exam (branches cut before aprom-5216 don't)."""
        try:
            pkg = json.loads((Path(self.checkout) / "package.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return any("ember-exam" in (pkg.get(k) or {}) for k in ("dependencies", "devDependencies"))

    def test_command(self, filter_text=None):
        """`ember exam` in `parallel` browsers for an unfiltered run when the checkout has ember-exam, else
        `ember test` (a filtered run touches a few modules; one browser means no exam)."""
        cmd = ["docker", "exec", "-w", "/prometheus", self.name, "./node_modules/.bin/ember"]
        if filter_text or self.parallel < 2 or not self.has_ember_exam():
            cmd += ["test", "--path", BUILD_DIR]
            if filter_text:
                cmd += ["--filter", filter_text]
        else:
            cmd += ["exam", "--path", BUILD_DIR, "--load-balance", f"--parallel={self.parallel}"]
        return cmd

    def lint_commands(self):
        """[(script, command)] for the lint scripts the checkout's ci.yml runs before the tests."""
        return [(name, ["docker", "exec", "-w", "/prometheus", self.name, "npm", "run", name])
                for name in ci_lint_scripts(self.checkout)]

    def run_lint(self):
        """Run every lint script on the synced source and print its output under a `== <script> (exit N)`
        header. Returns the worst exit code."""
        worst = 0
        for name, cmd in self.lint_commands():
            r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                               encoding="utf-8", errors="replace")
            print(f"== {name} (exit {r.returncode})\n{r.stdout}", flush=True)
            worst = worst or r.returncode
        return worst

    def fix_lint(self, clean_todo=(), prune=False, styles=False):
        """Run the todo/suppression fixes inside the container (never a host npx) and copy `.lint-todo` and
        `eslint-suppressions.json` (and the style state with `styles`) back to the checkout. Returns the worst exit code."""
        worst = 0
        cmds, rewritten = [], []
        for f in clean_todo:
            cmds.append(("clean-todo " + f, ["./node_modules/.bin/ember-template-lint", f, "--clean-todo"]))
        if clean_todo:
            rewritten.append(LINT_TODO)
        if prune:
            cmds.append(("lint:js:prune", ["npm", "run", "lint:js:prune"]))
            rewritten.append(ESLINT_SUPPRESSIONS)
        if styles:
            cmds.append(("lint:styles --update", ["npm", "run", "lint:styles", "--", "--update"]))
            rewritten.extend(STYLE_STATE)
        for label, cmd in cmds:
            r = subprocess.run(["docker", "exec", "-w", self.root, self.name, *cmd], stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
            print(f"== {label} (exit {r.returncode})\n{r.stdout}", flush=True)
            worst = worst or r.returncode
        # the container's copies changed: the next sync must push the checkout's, copied back or not
        self.forget(*rewritten)
        if worst == 0 and cmds and not self.copy_lint_state_back(rewritten):
            worst = 1
        return worst

    def copy_lint_state_back(self, rels):
        """Replace the checkout's copies of `rels` (`.lint-todo` is a file, or a folder in older template-lint)
        with the container's. A path that can't be copied keeps the checkout's copy and is reported. Returns
        True when every path was copied."""
        ok = True
        # staged next to the target: the swap below is a rename on one drive, never a cross-device copy
        with tempfile.TemporaryDirectory(prefix=".p4m-lint-", dir=self.checkout) as tmp:
            for rel in rels:
                copy = Path(tmp) / rel
                r = _docker("cp", f"{self.name}:{self.root}/{rel}", str(copy), check=False)
                if r.returncode != 0:
                    print(f"== copy back {rel} failed, the checkout keeps its copy: {(r.stderr or '').strip()}",
                          flush=True)
                    ok = False
                    continue
                target = Path(self.checkout) / rel
                if target.is_dir():
                    shutil.rmtree(target)       # deleted todos must disappear from the checkout too
                elif copy.is_dir() and target.exists():
                    target.unlink()
                os.replace(copy, target)        # a file is swapped in one step: never left without one
        return ok

    def kill_tests(self):
        """Stop any `ember test` / `ember exam` and its Chrome in the container (a killed caller leaves them running)."""
        # [e]mber / [c]hrome: the patterns must not match the sh -c command line that runs pkill
        _docker("exec", self.name, "sh", "-c",
                "pkill -f '[e]mber test'; pkill -f '[e]mber exam'; "
                "pkill -f '[c]hrome'; pkill -f '[t]estem'; sleep 1", check=False)

    def run_tests(self, filter_text=None, timeout=TEST_TIMEOUT, stall=TEST_STALL, log=None):
        """Run `ember test` (`ember exam` for an unfiltered multi-browser run), echoing its output as it arrives. Returns the exit code.

        A run that can never finish is stopped: nothing matched the filter, a QUnit global failure /
        TestLoader failure (testem waits forever after those), no test result for `stall` seconds, or `timeout`
        seconds in all. Whatever ends the run,
        the in-container ember test and Chrome are killed.
        """
        self.kill_tests()
        oom_before = self.oom_kills()
        output = []
        cmd = self.test_command(filter_text)
        print(f"p4m: running {'ember exam' if 'exam' in cmd else 'ember test'}"
              + (f" in {self.parallel} browsers" if "exam" in cmd else
                 " (no filter-free exam run: filter, 1 browser or no ember-exam in package.json)"), flush=True)
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8", errors="replace", bufsize=1)
        lines = queue.Queue()

        def pump():
            for l in proc.stdout:
                lines.put(l)
            lines.put(None)

        threading.Thread(target=pump, daemon=True).start()
        logf = open(log, "w", encoding="utf-8") if log else None
        started, stuck_since, reason = time.time(), None, None
        last_result, last_line = started, None
        try:
            while True:
                try:
                    line = lines.get(timeout=1)
                except queue.Empty:
                    line = ""
                else:
                    if line is None:
                        break
                    print(line, end="", flush=True)
                    output.append(line)
                    if logf:
                        logf.write(line)
                        logf.flush()
                    if HANG_MARKER.search(line) and stuck_since is None:
                        stuck_since = time.time()
                    if RESULT_LINE.match(line):
                        last_result, last_line = time.time(), line.strip()
                if stuck_since and time.time() - stuck_since > STUCK_GRACE:
                    reason = "a QUnit global failure / test load failure or an unmatched filter; testem would wait forever"
                    break
                if time.time() - last_result > stall:
                    reason = (f"no test result for {stall}s (stalled; PROMETHEUS_TEST_STALL in p4m.env); last result: "
                              f"{last_line[:200] if last_line else 'none yet'}")
                    break
                if time.time() - started > timeout:
                    reason = f"ember test did not finish within {timeout}s (PROMETHEUS_TEST_TIMEOUT in p4m.env)"
                    break
        except KeyboardInterrupt:
            reason = "interrupted"
        finally:
            if reason or proc.poll() is None:
                proc.kill()
            self.kill_tests()
            if logf:
                if reason:
                    logf.write(f"\n# p4m: stopped ember test: {reason}\n")
                logf.close()
        if reason:
            print(f"\np4m: stopped ember test: {reason}", flush=True)
            return 1
        code = proc.wait()
        end = None
        if code != 0:
            end = classify_run(code, oom_before, self.oom_kills(), "".join(output), self.is_running())
        if end:
            line = KILLED_LINE.format(end=end, message=RUN_ENDS[end].format(limit=self.memory))
            print(f"\n{line}", flush=True)
            if log:
                with open(log, "a", encoding="utf-8") as f:
                    f.write(f"\n# {line}\n")
            return code if code else 137
        return code


# --- cleanup -------------------------------------------------------------------------------------

def clean(checkout=None):
    """Remove the p4m test containers (only those for `checkout` if given). Returns their names."""
    # a container is labelled with the path it was started with, so match the given and the resolved form
    labels = ([f"{LABEL}={norm(p)}" for p in dict.fromkeys([Path(checkout), Path(checkout).resolve()])]
              if checkout else [LABEL])
    names = []
    for label in labels:
        names += [n for n in _docker("ps", "-a", "--filter", f"label={label}", "--format", "{{.Names}}").stdout.split()
                  if n not in names]
    for n in names:
        _docker("rm", "-f", n, check=False)
    return names


def containers(under):
    """[(name, checkout)] of the p4m test containers started for a checkout in the folder `under` (or `under` itself),
    e.g. a Talos issue workspace; checkout is the label's comparable path relative to `under` ("" for `under`). Slot
    containers are labelled by slot, so they never match. Raises TestEnvError when docker can't be asked."""
    prefixes = list(dict.fromkeys(norm(p) for p in (Path(under), Path(under).resolve())))
    out = _docker("ps", "-a", "--filter", f"label={LABEL}", "--format", f'{{{{.Names}}}}\t{{{{.Label "{LABEL}"}}}}')
    found = []
    for line in out.stdout.splitlines():
        name, _, checkout = line.partition("\t")
        for p in prefixes:
            if checkout == p or checkout.startswith(p + "/"):
                found.append((name, checkout[len(p) + 1:]))
                break
    return found


def remove(names):
    """Remove the named test containers (`containers` finds them). Raises TestEnvError when one can't be removed."""
    for n in names:
        _docker("rm", "-f", n)

