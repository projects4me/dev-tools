"""Unit tests for prometheus_deps: the node_modules install in a named, detached container."""

import contextlib
import io
import json
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import filelock  # noqa: E402
import prometheus_deps as deps  # noqa: E402

IMAGE, VOLUME = "p4m-test-prometheus:img", "p4m-test-prometheus-nm-vol"
WAIT = 1800


class InstallDocker:
    """Fakes the docker calls of install_deps: the volume (its stamp and ember) and the install container.

    `container` is None, "created" (never started), "running" (another run's npm) or "exited" (a leftover).
    The stamp appears only when an install script ran and exited 0, or, with `other_installs`, when the other
    run's container finishes. `conflict` makes our create lose to another run's container; `vanish` removes the
    container under a wait; `fail` makes that docker command fail; `stuck` makes a wait time out."""

    STAMP_CHECK = "test -f /nm/.bin/ember && cat /nm/"

    def __init__(self, stamp="", ember=True, container=None, exit_code=0, logs="", other_installs=False,
                 conflict=False, vanish=False, fail=None, stuck=False):
        self.stamp, self.ember, self.container = stamp, ember, container
        self.exit_code, self.logs, self.other_installs = exit_code, logs, other_installs
        self.conflict, self.vanish, self.fail, self.stuck = conflict, vanish, fail, stuck
        self.calls, self.copied, self.waits, self.ours, self.scripts = [], None, [], False, []

    def __call__(self, *args, check=True, input=None, text=True, timeout=None):
        self.calls.append(args)
        out, err, code, cmd = "", "", 0, args[0]
        if cmd == self.fail:
            code, err = 1, f"{cmd} broke"
        elif cmd == "inspect":
            if self.container is None:
                code = 1
            else:
                out = json.dumps([{"State": {"Running": self.container == "running", "ExitCode": self.exit_code}}])
        elif cmd == "run":                      # the stamp check
            assert args[-1].startswith(self.STAMP_CHECK), args[-1]
            out, code = (self.stamp, 0) if self.stamp and self.ember else ("", 1)
        elif cmd == "create":
            if self.conflict:                   # another run's install got the name first
                self.conflict, self.container, self.other_installs = False, "running", True
                code, err = 1, 'Conflict. The container name "/x" is already in use by container "abc".'
            else:
                self.container, self.ours = "created", True
                self.scripts.append(args[-1])
        elif cmd == "cp":
            self.copied = input
        elif cmd == "start":
            self.container = "running"
        elif cmd == "wait":
            if self.container != "running":
                raise AssertionError(f"docker wait on a {self.container} container (blocks on older docker)")
            self.waits.append(timeout)
            if self.stuck:
                raise deps.DockerTimeout("`docker wait x` still running after 1800 s")
            if self.vanish:
                self.container = None
                code, err = 1, "Error response from daemon: wait failed"   # inspect, not the text, says it is gone
            else:
                if self.exit_code == 0 and (self.ours or self.other_installs):
                    self.stamp, self.ember = VOLUME + "\n", True
                self.container, out = "exited", f"{self.exit_code}\n"
        elif cmd == "logs":
            out = self.logs
        elif cmd == "rm":
            self.container = None
        if check and code:
            raise deps.TestEnvError(f"docker {cmd} failed: {err}")
        return subprocess.CompletedProcess(args, code, out, err)

    def ran(self, cmd):
        return [a for a in self.calls if a[0] == cmd]


class InstallTest(unittest.TestCase):
    """npm install runs in one named, detached container per volume: a killed caller can't start a second npm on
    the same volume, and a stamp is only trusted over a working ember."""

    NAME = "p4m-test-prometheus-install-vol"

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        (self.dir / "Dockerfile").write_text("FROM node:22-bookworm\n", encoding="utf-8")
        (self.dir / "package.json").write_text('{"name": "prometheus"}\n', encoding="utf-8")
        self.err = io.StringIO()
        p = contextlib.redirect_stderr(self.err)
        p.__enter__()
        self.addCleanup(p.__exit__, None, None, None)

    def install(self, docker):
        return deps.PrometheusDepsInstaller(self.dir, IMAGE, VOLUME, docker, WAIT).install()

    def test_deps_stamp_needs_a_working_ember(self):
        seen = []

        def docker(*args, **kw):
            seen.append(args)
            return subprocess.CompletedProcess(args, 1, "", "")
        self.assertEqual(deps.deps_stamp(docker, IMAGE, VOLUME), "")
        self.assertIn(f"{VOLUME}:/nm", seen[0])
        self.assertTrue(seen[0][-1].startswith("test -f /nm/.bin/ember && "))
        ok = mock.Mock(return_value=subprocess.CompletedProcess((), 0, VOLUME + "\n", ""))
        self.assertEqual(deps.deps_stamp(ok, IMAGE, VOLUME), VOLUME)

    def test_install_script(self):
        script = deps.install_script(VOLUME)
        steps = ["rm -f package.json package-lock.json", "cp -a /tmp/p4m-lockfiles/. /prometheus/",
                 "find node_modules -mindepth 1 -maxdepth 1 -exec rm -rf {} +", "npm install --no-audit --no-fund",
                 "test -f node_modules/.bin/ember", f"echo {VOLUME} > node_modules/{deps.DEPS_STAMP}"]
        at = [script.index(s) for s in steps]
        self.assertEqual(at, sorted(at))
        self.assertEqual(script.count("&&"), len(steps) - 1)

    def test_lockfile_tar(self):
        (self.dir / "package-lock.json").write_text("{}\n", encoding="utf-8")
        with tarfile.open(fileobj=io.BytesIO(deps.lockfile_tar(self.dir))) as tar:
            self.assertEqual(tar.getnames(), ["p4m-lockfiles/package.json", "p4m-lockfiles/package-lock.json"])

    def test_installed_volume_is_reused(self):
        docker = InstallDocker(stamp=VOLUME + "\n")
        self.assertFalse(self.install(docker))
        self.assertEqual(docker.ran("create") + docker.ran("start"), [])

    def test_fresh_install_runs_once_and_writes_the_stamp(self):
        docker = InstallDocker()
        self.assertTrue(self.install(docker))
        self.assertIn(("volume", "create", "--label", f"{deps.PROMETHEUS_RESOURCE}=deps", VOLUME), docker.calls)
        self.assertIn(("volume", "create", "--label", f"{deps.PROMETHEUS_RESOURCE}=cache", deps.NPM_CACHE),
                      docker.calls)
        (create,) = docker.ran("create")
        self.assertEqual(len(docker.ran("start")), 1)
        self.assertIn(self.NAME, create)
        self.assertIn(f"{deps.PROMETHEUS_RESOURCE}=install", create)
        self.assertIn(IMAGE, create)
        self.assertIn(f"{VOLUME}:/prometheus/node_modules", create)
        self.assertIn(f"{deps.NPM_CACHE}:/root/.npm", create)
        self.assertNotIn("--rm", create)
        self.assertEqual(create[-1], deps.install_script(VOLUME))
        self.assertEqual(docker.waits, [WAIT])
        self.assertIsNone(docker.container)                 # removed once done
        self.assertEqual(docker.stamp, VOLUME + "\n")
        self.assertFalse(any("prometheus_prometheus_node_modules" in " ".join(a) for a in docker.calls))
        self.assertIn(("cp", "-", f"{self.NAME}:/tmp"), docker.calls)
        self.assertEqual(docker.copied, deps.lockfile_tar(self.dir))

    def test_running_install_is_waited_for_not_repeated(self):
        docker = InstallDocker(container="running", other_installs=True)
        self.assertFalse(self.install(docker))
        self.assertEqual(docker.ran("create") + docker.ran("start"), [])
        self.assertEqual(docker.waits, [WAIT])
        self.assertIsNone(docker.container)
        self.assertIn("waiting", self.err.getvalue())

    def test_running_install_that_leaves_no_stamp_is_followed_by_ours(self):
        docker = InstallDocker(container="running")
        self.assertTrue(self.install(docker))
        self.assertEqual(len(docker.ran("start")), 1)
        self.assertEqual(docker.stamp, VOLUME + "\n")

    def test_exited_leftover_is_removed_and_the_install_retried(self):
        docker = InstallDocker(container="exited", exit_code=137, logs="npm ERR! killed\n")

        def finishing(*args, **kw):                         # the retried install succeeds
            if args[0] == "start":
                docker.exit_code = 0
            return docker(*args, **kw)
        self.assertTrue(self.install(finishing))
        rm = docker.calls.index(("rm", "-f", self.NAME))
        self.assertLess(rm, docker.calls.index(docker.ran("create")[0]))
        self.assertEqual(len(docker.ran("start")), 1)
        self.assertIn("exit 137", self.err.getvalue())
        self.assertIn("npm ERR! killed", self.err.getvalue())
        self.assertEqual(docker.stamp, VOLUME + "\n")

    def test_created_leftover_is_removed_without_a_wait(self):
        docker = InstallDocker(container="created")         # the fake's wait refuses a created container
        self.assertTrue(self.install(docker))
        self.assertEqual(docker.waits, [WAIT])  # only our own install's
        self.assertEqual(len(docker.ran("start")), 1)

    def test_stamp_without_a_working_ember_reinstalls(self):
        docker = InstallDocker(stamp=VOLUME + "\n", ember=False)
        self.assertTrue(self.install(docker))
        self.assertEqual(len(docker.ran("start")), 1)

    def test_create_conflict_waits_for_the_other_install(self):
        docker = InstallDocker(conflict=True)
        self.assertFalse(self.install(docker))
        self.assertEqual(docker.ran("start"), [])
        self.assertEqual(docker.waits, [WAIT])
        self.assertEqual(docker.stamp, VOLUME + "\n")

    def test_create_conflicts_are_bounded(self):
        docker = InstallDocker()

        def losing(*args, **kw):                            # every create loses to a container another run made
            if args[0] == "create":
                docker.calls.append(args)
                docker.container = "exited"
                return subprocess.CompletedProcess(args, 1, "", "Conflict.")
            return docker(*args, **kw)
        with self.assertRaisesRegex(deps.TestEnvError, "keep"):
            self.install(losing)
        self.assertEqual(len(docker.ran("create")), deps.INSTALL_ATTEMPTS)
        self.assertEqual(docker.ran("start"), [])

    def test_leftover_vanishing_under_the_wait_counts_as_finished(self):
        docker = InstallDocker(container="running", vanish=True)

        def then_ours(*args, **kw):                         # the next container (ours) finishes normally
            if args[0] == "create":
                docker.vanish = False
            return docker(*args, **kw)
        self.assertTrue(self.install(then_ours))
        self.assertEqual(len(docker.ran("start")), 1)

    def test_own_install_vanishing_after_another_install_is_not_ours(self):
        docker = InstallDocker(vanish=True)

        def stamped_meanwhile(*args, **kw):
            r = docker(*args, **kw)
            if args[0] == "wait":                           # someone removed ours and installed the volume
                docker.stamp = VOLUME + "\n"
            return r
        self.assertFalse(self.install(stamped_meanwhile))

    def test_own_install_vanishing_is_a_clear_error(self):
        docker = InstallDocker(vanish=True)
        with self.assertRaisesRegex(deps.TestEnvError, "was removed before npm install"):
            self.install(docker)

    def test_failed_cp_or_start_removes_the_container(self):
        for step in ("cp", "start"):
            with self.subTest(step):
                docker = InstallDocker(fail=step)
                with self.assertRaisesRegex(deps.TestEnvError, f"{step} broke"):
                    self.install(docker)
                self.assertIsNone(docker.container)
                self.assertIn(("rm", "-f", self.NAME), docker.calls)

    def test_container_removed_before_its_start_is_a_lost_race(self):
        docker = InstallDocker()
        lost = []

        def removed_under_us(*args, **kw):                  # another run's settle removes our created container
            if args[0] == "cp" and not lost:
                lost.append(args)
                docker.calls.append(args)
                docker.container = None
                return self._fail(args, kw)
            return docker(*args, **kw)
        self.assertTrue(self.install(removed_under_us))
        self.assertEqual(len(docker.ran("create")), 2)
        self.assertEqual(len(docker.ran("start")), 1)
        self.assertEqual(docker.stamp, VOLUME + "\n")

    @staticmethod
    def _fail(args, kw):
        if kw.get("check", True):
            raise deps.TestEnvError(f"docker {args[0]} failed: No such container")
        return subprocess.CompletedProcess(args, 1, "", "No such container")

    def test_wait_timeout_names_the_container(self):
        docker = InstallDocker(container="running", stuck=True)
        with self.assertRaises(deps.TestEnvError) as e:
            self.install(docker)
        msg = str(e.exception)
        self.assertIn(self.NAME, msg)
        self.assertIn("still running", msg)
        self.assertIn(f"docker rm -f {self.NAME}", msg)
        self.assertTrue(e.exception.__suppress_context__)
        self.assertEqual(docker.ran("create"), [])

    def test_npm_failure_raises_with_the_output_tail_and_writes_no_stamp(self):
        logs = "".join(f"line {i}\n" for i in range(200)) + "npm ERR! ENOTEMPTY\n"
        docker = InstallDocker(exit_code=1, logs=logs)
        with self.assertRaises(deps.TestEnvError) as e:
            self.install(docker)
        self.assertIn("npm ERR! ENOTEMPTY", str(e.exception))
        self.assertNotIn("line 0\n", str(e.exception))
        self.assertEqual(docker.stamp, "")
        self.assertIsNone(docker.container)


class PruneStoppedInstallsTest(unittest.TestCase):
    def setUp(self):
        self.locks = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.locks, ignore_errors=True)
        self.calls = []

    def docker(self, *args, check=True, **kw):
        self.calls.append(args)
        out = "p4m-test-prometheus-install-b\n" if args[0] == "ps" else ""
        return subprocess.CompletedProcess(args, 0, out, "")

    def lock_file(self, volume):
        return self.locks / f"{volume}.lock"

    def test_removes_only_stopped_installs_holding_the_volume_lock(self):
        held = []
        real = filelock.held

        def holding(path, **kw):
            held.append(Path(path).name)
            return real(path, **kw)
        with mock.patch.object(filelock, "held", holding):
            deps.prune_stopped_installs(self.docker, self.lock_file)
        ps = self.calls[0]
        self.assertIn(f"label={deps.PROMETHEUS_RESOURCE}=install", ps)
        self.assertIn("status=exited", ps)
        self.assertIn("status=created", ps)
        self.assertNotIn("status=running", ps)
        self.assertIn(("rm", "-f", "p4m-test-prometheus-install-b"), self.calls)
        self.assertEqual(held, ["p4m-test-prometheus-nm-b.lock"])

    def test_skips_one_whose_volume_a_run_holds(self):
        with filelock.held(self.lock_file("p4m-test-prometheus-nm-b"), wait_seconds=0):
            deps.prune_stopped_installs(self.docker, self.lock_file)
        self.assertNotIn(("rm", "-f", "p4m-test-prometheus-install-b"), self.calls)


class NamesTest(unittest.TestCase):
    def test_install_container_is_keyed_by_the_volume(self):
        self.assertEqual(deps.install_container("p4m-test-prometheus-nm-1833c5f363c3"),
                         "p4m-test-prometheus-install-1833c5f363c3")
        self.assertTrue(deps.is_install_container("p4m-test-prometheus-install-1833c5f363c3"))
        self.assertFalse(deps.is_install_container("p4m-test-prometheus-26b8cf18"))


if __name__ == "__main__":
    unittest.main()
