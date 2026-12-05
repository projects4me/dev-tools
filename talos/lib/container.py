"""ContainerRunner: an agent's Claude session in a container on a Docker host, instead of on this machine.

The image (talos/container/Dockerfile) holds the Claude CLI, node, python, git, gh and the docker CLI. Its entrypoint
(talos/container/entrypoint.py) clones the workspace, the dev-tools runtime and the issue's repo into the issue's
work volume, then runs the `claude -p` argv with the prompt on stdin, so stdout carries the same JSON result as a
local run. Talos stays the coordinator: it starts `docker run` from here and reads that result.

Credentials are never in the image or on the docker command line: `docker run -e NAME` copies NAME from the docker
CLI's environment, which Talos fills from the agent's environment and the credential files; key files are mounted
read-only.

The image runs as the non-root user `talos`. On a Linux or macOS host with the `bind` claude home the container runs
as this machine's uid:gid, so the files it writes in the mounted folders are the engineer's. The host's docker
socket, which is root on the Docker host, is mounted only when agent.json asks for it (`dockerSocket`).
"""

import os
import shutil
import subprocess
from pathlib import Path

from . import memory, runner
from .config import CONTAINER_DIR, LOCAL_DIR, WORKSPACE, TalosError
from .mcp import mnemosyne_settings

WORK = "/work"                                   # the issue's work volume: workspace, runtime and repo clones
CLAUDE_HOME = "/home/talos/.claude"            # the image user's home (talos/container/Dockerfile)
DOCKER_SOCKET = "/var/run/docker.sock"
SECRETS = "/run/secrets/talos"                   # key files, mounted read-only
GAIA_TOKEN_DIR = "/run/secrets/gaia-token"       # a Gaia-declared agent's token folder, mounted read-only
DELEGATED_GAIA = ("GAIA_URL", "GAIA_EMAIL", "GAIA_CA_FILE")     # its Gaia settings, besides the token file
MCP = WORK + "/.talos/mcp.json"                  # written by the entrypoint: the gaia server from the runtime clone
MEMORY = "/memory"                               # the workspace's auto-memory folder, mounted (claudeHome "bind")
BASE_BRANCH = {"dev-tools": "main"}
CLAUDE_CREDENTIALS = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY")
ENV_FILES = ("odysseus/odysseus.env", "talos/container.env")   # under <workspace>/dev-tools; missing ones are skipped
FILES = {   # variable -> default host path
    "ODYSSEUS_SSH_KEY": "~/.ssh/agent_odysseus",
    "GAIA_CA_FILE": None,
    "MNEMOSYNE_CA_FILE": None,
}
CLAUDE_HOMES = ("bind", "volume", "none")
GITHUB_TOKEN = "GH_TOKEN"                        # only from the credential files: always Odysseus's


def read_env_file(path):
    """KEY=VALUE lines (blank lines, # comments and `export ` prefixes allowed; quotes stripped)."""
    values = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.removeprefix("export ").split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def volume(agent_name, issue, what):
    return f"talos-{agent_name}-{issue}-{what}"


def container_name(agent_name, issue):
    return f"talos-{agent_name}-{issue}"


def claude_home(agent_name, issue):
    """The host folder bind-mounted as the container's ~/.claude (claudeHome "bind"): sessions resume and
    runner.transcript finds the transcripts for the run stats and `talos status`."""
    return CONTAINER_DIR / f"{agent_name}-{issue}" / "claude"


class ContainerRunner(runner.Runner):
    """agent.json `runner`: {"type": "container", "image": ..., and optionally
    "dockerHost" (the Docker host to run on; default the docker CLI's own), "network", "addHosts" (["host:ip"]),
    "claudeHome" ("bind" a host folder, default; "volume" a named volume, for a remote Docker host; "none": no
    sessions kept, every run starts cold), "dockerSocket" (true: mount the Docker host's socket for the test suites,
    which gives the agent root on that host; default false), "dockerSocketGroup" (the socket's group id in the
    container; default probed once per runner with `docker run` on the image), "testDockerHost" (DOCKER_HOST inside, for the test suites), "envFiles"
    (credential files under <workspace>/dev-tools), "gitBase" / "pushBase" (where repos are cloned from and pushed to), "dockerArgs" (extra `docker run` args)}."""

    def __init__(self, agent):
        self.agent_name = agent.name
        self.agent_keys = set(agent.env) - {GITHUB_TOKEN}
        self.gaia_env = agent.gaia_env
        self.delegated = bool(agent.gaia_agent_id)       # on a delegated token (gaia_agents.py), no gaiaEnv file
        self.settings = agent.runner
        self.home = self.settings.get("claudeHome", "bind")
        if self.home not in CLAUDE_HOMES:
            raise TalosError(f"{agent.name}: runner.claudeHome must be one of {', '.join(CLAUDE_HOMES)}")
        self.resumable = self.home != "none"
        self.socket_group = self.settings.get("dockerSocketGroup")

    def claude_bin(self, host_claude):
        return "claude"

    def mcp_config(self, host_mcp):
        return MCP if host_mcp else None

    def memory_dir(self, host_memory):
        """The workspace's auto-memory is bind-mounted like the "bind" ~/.claude; a "volume" or "none" home is for
        a Docker host that doesn't have this machine's folders, so those runs keep Claude's own (empty) memory."""
        return MEMORY if host_memory and self.mounted_memory() else None

    def runtime_guard(self, host_runtime):
        """The container has its own tooling, not the host's runtime copy, and the hook's paths are the host's."""
        return None

    def mounted_memory(self):
        """The host folder mounted at MEMORY, or None when this home mounts none."""
        return memory.folder(WORKSPACE) if self.home == "bind" else None

    def execute(self, job):
        if not job.repo or job.repo == "pr4m":
            raise TalosError("the container runner works on a service or dev-tools repo; the workspace repo (pr4m) "
                             "runs locally")
        values, files = self.environment(job)
        if self.home == "bind":
            claude_home(self.agent_name, job.issue).mkdir(parents=True, exist_ok=True)
        cli_env = {**os.environ, **values}
        if self.settings.get("dockerHost"):
            cli_env["DOCKER_HOST"] = self.settings["dockerHost"]
        memory_dir = self.mounted_memory()
        if memory_dir:
            memory_dir.mkdir(parents=True, exist_ok=True)     # else docker creates it, owned by root on Linux
        if self.settings.get("dockerSocket") and self.socket_group is None:
            self.socket_group = docker_socket_group(self.settings["image"], cli_env)
        cmd = docker_command(self.settings, self.agent_name, job, sorted(values), files, self.home, memory_dir,
                             host_user(self.home), self.socket_group)
        # a container left running by a stopped Talos would hold the name; --rm removes it once it exits
        subprocess.run(["docker", "rm", "-f", container_name(self.agent_name, job.issue)], env=cli_env,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        return runner.run(cmd, cli_env, job.agent_name, job.issue, job.prompt)

    def environment(self, job):
        """(variables the container gets, key files to mount as {host path: container path}).
        Only what the run needs crosses over: credentials, the agent's GAIA_* (from its gaiaEnv file, never this
        process's; for a Gaia-declared agent its Tracker's settings and its token's folder, which Talos keeps
        renewed), agent.json env, the test slot and the entrypoint's settings; never the rest of this process's
        environment."""
        forwarded = {*CLAUDE_CREDENTIALS, *(k for k in FILES if not k.startswith("GAIA_")), *self.agent_keys,
                     "P4M_TEST_SLOT"}
        values = {k: v for k, v in job.env.items() if k in forwarded}
        gaia_env = Path(self.gaia_env)
        if self.delegated:
            values.update({k: job.env[k] for k in DELEGATED_GAIA if job.env.get(k)})
        elif gaia_env.is_file():
            values.update({k: v for k, v in read_env_file(gaia_env).items() if k.startswith("GAIA_")})
        values.update(mnemosyne_settings(gaia_env, job.env))     # the entrypoint registers the bridge from these
        for name in self.settings.get("envFiles", ENV_FILES):   # after: GH_TOKEN is Odysseus's, not the engineer's
            path = LOCAL_DIR / name
            if path.is_file():
                values.update({k: v for k, v in read_env_file(path).items() if not k.startswith("GAIA_")})
        values = {k: v for k, v in values.items() if v != ""}
        if not any(values.get(k) for k in CLAUDE_CREDENTIALS):
            raise TalosError(f"no Claude credential for the container: set {' or '.join(CLAUDE_CREDENTIALS)} "
                             f"in {LOCAL_DIR / ENV_FILES[1]}")
        if not values.get(GITHUB_TOKEN):
            raise TalosError(f"no {GITHUB_TOKEN} for the container: set Agent Odysseus's token in "
                             f"{LOCAL_DIR / ENV_FILES[0]}")
        files = {}
        for name, default in FILES.items():
            host = values.get(name) or default
            path = Path(os.path.expanduser(host)) if host else None
            values.pop(name, None)
            if not path:
                continue
            if not path.is_file():                        # pushes or Gaia calls would fail late and obscurely
                raise TalosError(f"{name} {path} not found; the container mounts it from the Docker host")
            values[name] = f"{SECRETS}/{name.lower()}"
            files[str(path)] = values[name]
            if path.with_name(path.name + ".pub").is_file():          # the SSH signing key's public half
                files[str(path) + ".pub"] = values[name] + ".pub"
        if self.delegated:
            # its folder: a renewal replaces the file, which a mount of the file itself would miss
            token = Path(job.env["GAIA_TOKEN_FILE"])
            files[str(token.parent)] = GAIA_TOKEN_DIR
            values["GAIA_TOKEN_FILE"] = f"{GAIA_TOKEN_DIR}/{token.name}"
        ai_config = LOCAL_DIR / "ai" / "config.local.json"
        values.update({
            "TALOS_REPO": job.repo,
            "TALOS_ISSUE": str(job.issue),
            "TALOS_BASE_BRANCH": BASE_BRANCH.get(job.repo, "dev"),
            "TALOS_GIT_BASE": self.settings.get("gitBase", "https://github.com/projects4me"),
            "TALOS_PUSH_BASE": self.settings.get("pushBase", "git@github-odysseus:projects4me"),
            "TALOS_AI_CONFIG": ai_config.read_text(encoding="utf-8") if ai_config.is_file() else "{}",
            "P4M_WORKSPACE": WORK,
        })
        return values, files


def host_user(home):
    """`uid:gid` to run the container as, so the files it writes in this machine's bind-mounted folders are the
    engineer's; None (the image's `talos` user) on Windows, where Docker Desktop maps bind-mount ownership itself,
    and for the `volume` and `none` homes, which mount no host folder."""
    if os.name == "nt" or home != "bind":
        return None
    return f"{os.getuid()}:{os.getgid()}"


def docker_socket_group(image, cli_env):
    """The group that owns the docker socket as the container sees it (the host's `docker` group on Linux, root
    under Docker Desktop): the non-root user is added to it so it can use the socket."""
    cp = subprocess.run(["docker", "run", "--rm", "--entrypoint", "stat", "-v", f"{DOCKER_SOCKET}:{DOCKER_SOCKET}",
                         image, "-c", "%g", DOCKER_SOCKET], env=cli_env, capture_output=True, text=True,
                        stdin=subprocess.DEVNULL)
    if cp.returncode != 0 or not cp.stdout.strip().isdigit():
        raise TalosError(f"runner.dockerSocket: can't read the docker socket's group on the Docker host "
                         f"({cp.stderr.strip() or cp.stdout.strip()}); set runner.dockerSocketGroup")
    return cp.stdout.strip()


def docker_command(settings, agent_name, job, names, files, home, memory_dir=None, user=None, socket_group=None):
    """The `docker run` argv. Variables go by name only (`-e NAME`), so no value is on the command line."""
    cmd = ["docker", "run", "--rm", "-i", "--name", container_name(agent_name, job.issue)]
    if user:
        cmd += ["--user", user]
    if settings.get("network"):
        cmd += ["--network", settings["network"]]
    for host in settings.get("addHosts", []):
        cmd += ["--add-host", host]
    for name in names:
        cmd += ["-e", name]
    cmd += ["-v", f"{volume(agent_name, job.issue, 'work')}:{WORK}"]
    if home == "bind":
        cmd += ["-v", f"{claude_home(agent_name, job.issue)}:{CLAUDE_HOME}"]
    elif home == "volume":
        cmd += ["-v", f"{volume(agent_name, job.issue, 'claude')}:{CLAUDE_HOME}"]
    if memory_dir:
        cmd += ["-v", f"{memory_dir}:{MEMORY}"]
    if settings.get("testDockerHost"):
        cmd += ["-e", f"DOCKER_HOST={settings['testDockerHost']}"]
    if settings.get("dockerSocket"):
        cmd += ["-v", f"{DOCKER_SOCKET}:{DOCKER_SOCKET}", "--group-add", str(socket_group)]
    for host, inside in files.items():
        cmd += ["-v", f"{host}:{inside}:ro"]
    cmd += [str(a) for a in settings.get("dockerArgs", [])]
    return cmd + [settings["image"], "--", *job.cmd]



def _docker_env(settings):
    return {**os.environ, "DOCKER_HOST": settings["dockerHost"]} if settings.get("dockerHost") else None


def _docker_names(args, env):
    cp = subprocess.run(["docker", *args], env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if cp.returncode != 0:
        raise OSError(f"docker {args[0]} failed: {cp.stderr.strip()}")
    return cp.stdout.split()


def leftovers(agent_name, issue, settings):
    """What the container runner left for the issue: [(kind, name)] of its container, volumes and Claude folder."""
    env = _docker_env(settings)
    found = [("container", n) for n in _docker_names(
        ["ps", "-a", "--format", "{{.Names}}", "--filter", f"name=^{container_name(agent_name, issue)}$"], env)]
    found += [("volume", n) for n in _docker_names(
        ["volume", "ls", "-q", "--filter", f"name=^talos-{agent_name}-{issue}-"], env)]
    folder = claude_home(agent_name, issue).parent
    if folder.is_dir():
        found.append(("folder", str(folder)))
    return found


def remove_leftovers(agent_name, issue, settings, found):
    """Delete what `leftovers` found."""
    env = _docker_env(settings)
    for kind, name in found:
        if kind == "folder":
            shutil.rmtree(name, ignore_errors=True)
        else:
            cmd = ["docker", "rm", "-f", name] if kind == "container" else ["docker", "volume", "rm", "-f", name]
            cp = subprocess.run(cmd, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL)
            if cp.returncode != 0:
                raise OSError(f"{' '.join(cmd[:3])} failed: {cp.stderr.strip()}")
