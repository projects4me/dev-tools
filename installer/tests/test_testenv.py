"""Unit tests for the test-container path logic. Run: python -m unittest discover -s tests"""

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import devmerge  # noqa: E402
import filelock  # noqa: E402
import testenv  # noqa: E402

IMAGE, VOLUME = "p4m-test-prometheus:img", "p4m-test-prometheus-nm-vol"
OWN_MOUNTS = [{"Type": "volume", "Name": VOLUME, "Destination": "/prometheus/node_modules"}]


def prepared():
    """Stub the image and dependency preparation of PrometheusTestContainer.ensure (keys IMAGE, VOLUME)."""
    return mock.patch.multiple(testenv, prometheus_keys=mock.Mock(return_value=(IMAGE, VOLUME)),
                               image_exists=mock.Mock(return_value=True), install_deps=mock.Mock(),
                               build_image=mock.Mock(), _build_image=mock.Mock(), preparing=mock.MagicMock())


class PathTest(unittest.TestCase):
    def test_docker_desktop_host_paths(self):
        self.assertEqual(testenv.host_path("/run/desktop/mnt/host/d/Claude/x"), "D:/Claude/x")
        self.assertEqual(testenv.host_path("D:\\Claude\\x"), "D:/Claude/x")
        self.assertEqual(testenv.host_path("/home/u/x"), "/home/u/x")

    def test_mount_source(self):
        info = {"Mounts": [{"Type": "volume", "Destination": "/var/www/html/vendor", "Name": "v"},
                           {"Type": "bind", "Destination": "/var/www/html",
                            "Source": "/run/desktop/mnt/host/d/Old/gaia"}]}
        self.assertEqual(testenv.mount_source(info, "/var/www/html"), "D:/Old/gaia")
        self.assertIsNone(testenv.mount_source(info, "/app"))

    def test_same_checkout_compares_equal_across_spellings(self):
        a, b = testenv.norm("D:\\Claude\\Pr4M\\gaia\\"), testenv.norm("/run/desktop/mnt/host/d/Claude/Pr4M/gaia")
        if testenv.IS_WINDOWS:
            self.assertEqual(a, b)
        self.assertNotEqual(testenv.norm("D:/Claude/Projects4Me/gaia"), testenv.norm("D:/Claude/Pr4M/gaia"))

    def test_container_names_are_stable_per_checkout(self):
        self.assertEqual(testenv._key("D:/x/gaia"), testenv._key("D:/x/gaia/"))
        self.assertNotEqual(testenv._key("D:/x/gaia"), testenv._key("D:/y/gaia"))



class JobsCapTest(unittest.TestCase):
    """The Prometheus test container caps the Babel worker pool with JOBS."""

    def test_has_jobs_reads_the_container_env(self):
        has = testenv.PrometheusTestContainer.has_jobs
        self.assertTrue(has({"Config": {"Env": ["CI=true", f"JOBS={testenv.PROMETHEUS_JOBS}"]}}))
        self.assertFalse(has({"Config": {"Env": ["CI=true"]}}))
        self.assertFalse(has(None))

    def test_new_container_and_old_container(self):
        calls = []
        box = testenv.PrometheusTestContainer(".", Path("."))
        box.manifest_file = Path("nonexistent-manifest")
        old = (testenv.inspect, testenv._docker)
        old_env = {"Config": {"Env": []}, "State": {"Running": True}}
        testenv.inspect = lambda n: old_env if n == box.name else None
        testenv._docker = lambda *a, **k: calls.append(a)
        try:
            with prepared(), mock.patch.object(testenv, "LOCK_DIR", Path(tempfile.mkdtemp())):
                self.assertTrue(box.ensure())
        finally:
            testenv.inspect, testenv._docker = old
        self.assertIn(("rm", "-f", box.name), calls)
        run = next(c for c in calls if c[0] == "run")
        self.assertIn(f"JOBS={testenv.PROMETHEUS_JOBS}", run)

    def test_install_containers_are_not_test_containers(self):
        out = subprocess.CompletedProcess((), 0, "p4m-test-prometheus-ab12\np4m-test-prometheus-install-cd34\n", "")
        with mock.patch.object(testenv, "_docker", return_value=out), \
                mock.patch.object(testenv, "inspect", return_value={"Config": {"Env": []}}):
            self.assertEqual(testenv.prometheus_containers_without_jobs(), ["p4m-test-prometheus-ab12"])


class TestCommandTest(unittest.TestCase):
    def box(self, packages, **kw):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        (d / "package.json").write_text(json.dumps({"devDependencies": packages}), encoding="utf-8")
        return testenv.PrometheusTestContainer(d, d, **kw)

    def test_unfiltered_run_with_ember_exam_runs_in_parallel(self):
        cmd = self.box({"ember-exam": "9"}).test_command()
        self.assertEqual(cmd[-5:], ["exam", "--path", testenv.BUILD_DIR, "--load-balance",
                                    f"--parallel={testenv.PROMETHEUS_PARALLEL}"])

    def test_parallel_count_comes_from_the_box(self):
        self.assertIn("--parallel=3", self.box({"ember-exam": "9"}, parallel=3).test_command())

    def test_ember_test_without_exam_filter_or_parallel(self):
        for box, flt in ((self.box({}), None), (self.box({"ember-exam": "9"}), "role"),
                         (self.box({"ember-exam": "9"}, parallel=1), None)):
            cmd = box.test_command(flt)
            self.assertIn("test", cmd)
            self.assertNotIn("exam", cmd)
        self.assertEqual(self.box({"ember-exam": "9"}).test_command("role")[-2:], ["--filter", "role"])

    def test_kill_stops_ember_exam_too(self):
        calls = []
        with mock.patch.object(testenv, "_docker", lambda *a, **k: calls.append(a)):
            testenv.PrometheusTestContainer(".", Path(".")).kill_tests()
        self.assertIn("[e]mber exam", calls[0][-1])


class MemoryLimitTest(unittest.TestCase):
    def test_sizes(self):
        self.assertEqual(testenv.memory_bytes("4.5g"), 4831838208)
        self.assertEqual(testenv.memory_bytes("512m"), 512 * 1024 ** 2)
        self.assertEqual(testenv.memory_bytes("1024"), 1024)
        with self.assertRaises(ValueError):
            testenv.memory_bytes("lots")

    def test_run_args_carry_the_limit(self):
        box = testenv.PrometheusTestContainer(".", Path("."), memory="3g")
        args = box.run_args("img", "vol")
        self.assertEqual(args[args.index("--memory") + 1], "3g")
        self.assertEqual(testenv.PrometheusTestContainer(".", Path(".")).memory, testenv.PROMETHEUS_MEMORY)

    def test_container_with_another_limit_is_recreated(self):
        box = testenv.PrometheusTestContainer(".", Path("."))
        box.manifest_file = Path("nonexistent-manifest")
        calls = []
        info = {"Config": {"Env": [f"JOBS={testenv.PROMETHEUS_JOBS}"], "Image": IMAGE}, "State": {"Running": True},
                "HostConfig": {"Memory": 0}, "Mounts": OWN_MOUNTS}
        old = (testenv.inspect, testenv._docker)
        testenv.inspect = lambda n: info if n == box.name else None
        testenv._docker = lambda *a, **k: calls.append(a)
        try:
            with prepared(), mock.patch.object(testenv, "LOCK_DIR", Path(tempfile.mkdtemp())):
                self.assertTrue(box.ensure())
                info["HostConfig"]["Memory"] = box.memory_limit
                calls.clear()
                self.assertFalse(box.ensure())
        finally:
            testenv.inspect, testenv._docker = old
        self.assertEqual(calls, [])


class ClassifyRunTest(unittest.TestCase):
    def test_exit_137_with_a_new_oom_kill_is_oom(self):
        self.assertEqual(testenv.classify_run(137, 0, 1), "oom")

    def test_exit_137_with_an_unreadable_count_is_oom(self):
        self.assertEqual(testenv.classify_run(137, None, None), "oom")

    def test_exit_137_without_an_oom_kill_is_killed(self):
        self.assertEqual(testenv.classify_run(137, 0, 0), "killed")

    def test_a_container_stopped_mid_run_is_stopped_not_oom(self):
        """The 4439 case: Talos' idle sweep ran `docker stop`; exit 137, no oom_kill, container gone."""
        self.assertEqual(testenv.classify_run(137, 0, None, running=False), "stopped")
        self.assertEqual(testenv.classify_run(1, 0, None, "Browser exited unexpectedly", running=False), "stopped")

    def test_browser_gone_with_a_new_oom_kill_is_oom(self):
        self.assertEqual(testenv.classify_run(1, 0, 1, "Browser exited unexpectedly"), "oom")

    def test_browser_gone_without_an_oom_kill_is_not(self):
        self.assertIsNone(testenv.classify_run(1, 1, 1, "Browser exited unexpectedly"))
        self.assertIsNone(testenv.classify_run(1, None, None, "Browser exited unexpectedly"))

    def test_plain_failure_and_pass_are_not(self):
        self.assertIsNone(testenv.classify_run(1, 0, 0, "not ok 3 x"))
        self.assertIsNone(testenv.classify_run(0, 0, 0))
        self.assertIsNone(testenv.classify_run(1, 0, 1, "not ok 3 x"))


class RunTestsTest(unittest.TestCase):
    """run_tests stops a run that testem would never finish, and always cleans the container up."""

    def _box(self, script):
        box = testenv.PrometheusTestContainer(".", Path("."))
        box.kills = 0
        box.kill_tests = lambda: setattr(box, "kills", box.kills + 1)
        box.oom_kills = lambda: 0
        box.test_command = lambda flt=None: [sys.executable, "-c", script]
        return box

    def test_unmatched_filter_is_stopped_and_cleaned_up(self):
        script = "import time;print('No tests matched the filter',flush=True);time.sleep(60)"
        box = self._box(script)
        old = testenv.STUCK_GRACE
        testenv.STUCK_GRACE = 1
        try:
            self.assertEqual(box.run_tests("x"), 1)
        finally:
            testenv.STUCK_GRACE = old
        self.assertEqual(box.kills, 2)

    def test_timeout_is_stopped(self):
        box = self._box("import time;time.sleep(60)")
        self.assertEqual(box.run_tests(timeout=1), 1)

    def test_stalled_run_is_stopped_and_says_so(self):
        box = self._box("import time;print('ok 1 Chrome - a',flush=True);time.sleep(60)")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(box.run_tests(stall=2), 1)
        self.assertIn("no test result for 2s", out.getvalue())
        self.assertEqual(box.kills, 2)

    def test_slow_run_that_keeps_reporting_is_not_stopped(self):
        # 5 results 1s apart: longer than the stall limit in total, never that long without a result
        script = ("import time\nfor i in range(5):\n    time.sleep(1)\n    print(f'ok {i} Chrome - t',flush=True)\n"
                  "print('# pass 5')")
        box = self._box(script)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(box.run_tests(stall=3), 0)

    def test_indented_and_failed_results_reset_the_stall(self):
        script = ("import time\nfor i in range(5):\n    time.sleep(1)\n"
                  "    print(f'  ok {i} Chrome - t' if i % 2 else f'not ok {i} Chrome - t',flush=True)")
        box = self._box(script)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(box.run_tests(stall=3), 0)

    def test_stall_message_names_the_last_result(self):
        box = self._box("import time;print('ok 7 Chrome - Feature: x',flush=True);time.sleep(60)")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            box.run_tests(stall=2)
        self.assertIn("last result: ok 7 Chrome - Feature: x", out.getvalue())

    def test_output_that_is_not_a_result_does_not_reset_the_stall(self):
        script = "import time\nfor i in range(60):\n    print('Hermes connect_error',flush=True)\n    time.sleep(0.2)"
        box = self._box(script)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(box.run_tests(stall=2), 1)
        self.assertIn("no test result for 2s", out.getvalue())

    def test_backstop_message_names_the_total(self):
        script = "import time\nfor i in range(60):\n    print(f'ok {i} Chrome - t',flush=True)\n    time.sleep(0.2)"
        box = self._box(script)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(box.run_tests(timeout=2, stall=30), 1)
        self.assertIn("did not finish within 2s", out.getvalue())

    def test_normal_run_returns_exit_code(self):
        box = self._box("print('# pass 1');raise SystemExit(0)")
        self.assertEqual(box.run_tests(), 0)


class LintRunTest(unittest.TestCase):
    """run_lint runs lint:js then lint:hbs in the container and returns the worst exit code."""

    def _box(self, codes):
        box = testenv.PrometheusTestContainer(".", Path("."))
        box.lint_commands = lambda: [(n, [sys.executable, "-c", f"print({n!r});raise SystemExit({c})"])
                                     for n, c in zip(testenv.LINT_SCRIPTS, codes)]
        return box

    def test_all_clean_is_zero(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self._box([0, 0]).run_lint(), 0)

    def test_one_failing_script_fails_but_both_run(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self._box([1, 0]).run_lint(), 1)
        self.assertIn("== lint:hbs (exit 0)", out.getvalue())

    def test_lint_commands_run_npm_scripts(self):
        box = testenv.PrometheusTestContainer(".", Path("."))
        self.assertEqual([n for n, _ in box.lint_commands()], ["lint:js", "lint:hbs"])
        self.assertEqual(box.lint_commands()[0][1][-3:], ["npm", "run", "lint:js"])


class CiLintScriptsTest(unittest.TestCase):
    """The lint steps come from the checkout's ci.yml, falling back to LINT_SCRIPTS."""

    CI = """jobs:
  test:
    steps:
    - name: Lint JavaScript
      run: npm run lint:js
    - run: npm run lint:hbs
    - name: Test our template-lint rules
      run: npm run test:lint-rules
    - name: Lint style layers
      run: npm run lint:styles
    - run: npm run test:lint-styles
    - name: Run Ember test
      run: |
        npm run build
        ember test
"""

    def _scripts(self, text=None):
        with tempfile.TemporaryDirectory() as d:
            if text is not None:
                f = Path(d) / testenv.CI_WORKFLOW
                f.parent.mkdir(parents=True)
                f.write_text(text, encoding="utf-8")
            return testenv.ci_lint_scripts(d)

    def test_reads_the_lint_and_lint_test_steps_in_order(self):
        self.assertEqual(self._scripts(self.CI), ("lint:js", "lint:hbs", "test:lint-rules", "lint:styles",
                                                  "test:lint-styles"))

    def test_missing_ci_yml_falls_back(self):
        self.assertEqual(self._scripts(), testenv.LINT_SCRIPTS)

    def test_ci_yml_without_lint_steps_falls_back(self):
        self.assertEqual(self._scripts("steps:\n- run: npm test\n"), testenv.LINT_SCRIPTS)

    def test_unreadable_ci_yml_falls_back(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / testenv.CI_WORKFLOW
            f.parent.mkdir(parents=True)
            f.write_bytes(b"\xff\xfe\x00bad")
            self.assertEqual(testenv.ci_lint_scripts(d), testenv.LINT_SCRIPTS)

    def test_lint_commands_use_the_ci_steps(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / testenv.CI_WORKFLOW
            f.parent.mkdir(parents=True)
            f.write_text(self.CI, encoding="utf-8")
            box = testenv.PrometheusTestContainer(d, Path(d))
            self.assertEqual([n for n, _ in box.lint_commands()][-1], "test:lint-styles")
            self.assertEqual(box.lint_commands()[3][1][-3:], ["npm", "run", "lint:styles"])


class FixLintTest(unittest.TestCase):
    """fix_lint runs the todo/suppression fixes in the container, then copies back what they rewrote."""

    def _run(self, code, clean_todo=("app/a.hbs",), prune=True, copied=True, box=None, styles=False):
        box = box or testenv.PrometheusTestContainer(".", Path("."))
        calls = []
        box.copy_lint_state_back = lambda rels: calls.append(rels) or copied
        if box.checkout == Path(".").resolve():
            box.forget = mock.Mock()
        done = subprocess.CompletedProcess([], code, stdout="out")
        out = io.StringIO()
        with mock.patch.object(testenv.subprocess, "run", return_value=done) as run, \
                contextlib.redirect_stdout(out):
            rc = box.fix_lint(list(clean_todo), prune, styles)
        return rc, calls, run.call_args_list, out.getvalue()

    def test_commands_run_in_the_container_and_state_is_copied(self):
        rc, calls, runs, out = self._run(0)
        self.assertEqual((rc, calls), (0, [[".lint-todo", "eslint-suppressions.json"]]))
        cmds = [c.args[0] for c in runs]
        self.assertTrue(all(c[:2] == ["docker", "exec"] for c in cmds))
        self.assertEqual(cmds[0][-3:], ["./node_modules/.bin/ember-template-lint", "app/a.hbs", "--clean-todo"][-3:])
        self.assertEqual(cmds[1][-3:], ["npm", "run", "lint:js:prune"])

    def test_styles_fix_updates_and_copies_the_style_state_back(self):
        rc, calls, runs, _ = self._run(0, clean_todo=(), prune=False, styles=True)
        self.assertEqual((rc, calls), (0, [["scripts/legacy-styles.json", "scripts/style-guards.json"]]))
        self.assertEqual(runs[0].args[0][-5:], ["npm", "run", "lint:styles", "--", "--update"])

    def test_failure_copies_nothing_back(self):
        rc, calls, _, _ = self._run(1)
        self.assertEqual((rc, calls), (1, []))

    def test_each_fix_copies_back_only_the_file_it_rewrites(self):
        self.assertEqual(self._run(0, prune=False)[1], [[".lint-todo"]])
        self.assertEqual(self._run(0, clean_todo=())[1], [["eslint-suppressions.json"]])

    def test_a_failed_copy_back_fails_the_fix(self):
        self.assertEqual(self._run(0, copied=False)[0], 1)

    def test_the_rewritten_lint_state_is_forgotten_by_the_sync(self):
        """The fix changes the container's copy: the next sync must push the checkout's, copied back or not."""
        for code in (0, 1):
            with tempfile.TemporaryDirectory() as d:
                box = testenv.PrometheusTestContainer(d, Path(d))
                box.manifest_file.write_text(
                    '{".lint-todo": [1, 2], "eslint-suppressions.json": [3, 4], "app/a.hbs": [5, 6]}',
                    encoding="utf-8")
                self._run(code, prune=False, box=box)
                self.assertEqual(json.loads(box.manifest_file.read_text(encoding="utf-8")),
                                 {"eslint-suppressions.json": [3, 4], "app/a.hbs": [5, 6]})


class SyncWithDevMergeTest(unittest.TestCase):
    """sync(merge): the files the merge with dev changed come from git, keyed by blob in the manifest."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        d = Path(self._tmp.name)
        self.box = testenv.PrometheusTestContainer(d, d / "state")
        for rel, text in {"app/a.js": "branch a\r\n", "app/b.js": "b\n", "app/gone.js": "gone\n"}.items():
            (d / rel).parent.mkdir(parents=True, exist_ok=True)
            (d / rel).write_bytes(text.encode())
        self.files = ["app/a.js", "app/b.js", "app/gone.js"]
        self.merge = devmerge.DevMerge("origin/dev", "c" * 40, {
            "app/a.js": devmerge.Blob("1" * 40, "100644"),       # merged with dev's change
            "app/dev.js": devmerge.Blob("2" * 40, "100755"),     # added on dev
            "app/gone.js": None,                                 # deleted on dev
            ".git/x": devmerge.Blob("3" * 40, "100644")})        # excluded paths stay excluded
        self.blobs = {"1" * 40: b"merged a\r\n", "2" * 40: b"dev\n"}

    def tearDown(self):
        self._tmp.cleanup()

    def sync(self, merge):
        tars, removed = [], []

        def docker(*args, **kw):
            if "tar" in args:
                with tarfile.open(fileobj=io.BytesIO(kw["input"]), mode="r:") as tar:
                    tars.append({m.name: (tar.extractfile(m).read(), m.mode) for m in tar.getmembers()})
            elif "rm" in args:
                removed.extend(a.removeprefix("/prometheus/") for a in args if a.startswith("/prometheus/"))
            return subprocess.CompletedProcess(args, 0, stdout=b"")

        with mock.patch.object(testenv, "_tracked_files", return_value=self.files), \
                mock.patch.object(testenv, "_docker", side_effect=docker), \
                mock.patch.object(devmerge, "read_blobs", side_effect=lambda _c, shas: {s: self.blobs[s] for s in shas}):
            changed = self.box.sync(merge)
        return sorted(changed), (tars[0] if tars else {}), removed

    def test_merged_files_come_from_git_and_deleted_ones_are_removed(self):
        changed, copied, removed = self.sync(self.merge)
        self.assertEqual(changed, ["app/a.js", "app/b.js", "app/dev.js"])
        self.assertEqual(copied["app/a.js"], (b"merged a\n", 0o644))      # LF like the checkout's files
        self.assertEqual(copied["app/dev.js"], (b"dev\n", 0o755))
        self.assertNotIn("app/gone.js", copied)
        self.assertEqual(removed, [])                                   # never synced before: nothing to remove

    def test_an_unchanged_dev_copies_nothing_again(self):
        self.sync(self.merge)
        self.assertEqual(self.sync(self.merge), ([], {}, []))

    def test_a_merge_after_a_plain_sync_replaces_and_removes(self):
        self.sync(None)
        changed, copied, removed = self.sync(self.merge)
        self.assertEqual(changed, ["app/a.js", "app/dev.js", "app/gone.js"])
        self.assertEqual(removed, ["app/gone.js"])

    def test_once_dev_is_merged_into_the_branch_the_checkouts_copy_is_pushed(self):
        self.sync(self.merge)
        changed, copied, removed = self.sync(devmerge.DevMerge("origin/dev", "c" * 40))
        self.assertEqual(changed, ["app/a.js", "app/dev.js", "app/gone.js"])
        self.assertEqual(copied["app/a.js"][0], b"branch a\n")
        self.assertEqual(removed, ["app/dev.js"])


class ForgetTest(unittest.TestCase):
    def test_a_folder_forgets_every_file_under_it(self):
        with tempfile.TemporaryDirectory() as d:
            box = testenv.PrometheusTestContainer(d, Path(d))
            box.manifest_file.write_text('{".lint-todo/a": [1], ".lint-todo/b": [2], ".lint-todo-x": [3]}',
                                         encoding="utf-8")
            box.forget(".lint-todo")
            self.assertEqual(json.loads(box.manifest_file.read_text(encoding="utf-8")), {".lint-todo-x": [3]})

    def test_no_manifest_is_left_alone(self):
        with tempfile.TemporaryDirectory() as d:
            box = testenv.PrometheusTestContainer(d, Path(d))
            box.forget(".lint-todo")
            self.assertFalse(box.manifest_file.exists())


class CopyLintStateBackTest(unittest.TestCase):
    """The container's `.lint-todo` (a file in Prometheus, a folder in older template-lint) and
    `eslint-suppressions.json` replace the checkout's."""

    def _copy_back(self, checkout, container_files):
        """copy_lint_state_back with `docker cp` served from {name: file text | {child: text}}: (ok, output)."""
        def docker(*args, check=True, **_):
            src, dst = args[1].split(":", 1)[1].rsplit("/", 1)[1], Path(args[2])
            item = container_files.get(src)
            if item is None:
                return subprocess.CompletedProcess(args, 1, stdout="", stderr="no such file")
            if isinstance(item, dict):
                dst.mkdir()
                for k, v in item.items():
                    (dst / k).write_text(v, encoding="utf-8")
            else:
                dst.write_text(item, encoding="utf-8")
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        box = testenv.PrometheusTestContainer(checkout, Path(checkout))
        out = io.StringIO()
        with mock.patch.object(testenv, "_docker", side_effect=docker), contextlib.redirect_stdout(out):
            ok = box.copy_lint_state_back([".lint-todo", "eslint-suppressions.json"])
        return ok, out.getvalue()

    def test_a_todo_file_replaces_the_checkouts_file(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / ".lint-todo").write_text("stale\n", encoding="utf-8")
            (Path(d) / "eslint-suppressions.json").write_text("{}", encoding="utf-8")
            ok, _ = self._copy_back(d, {".lint-todo": "clean\n", "eslint-suppressions.json": '{"a": 1}'})
            self.assertTrue(ok)
            self.assertEqual((Path(d) / ".lint-todo").read_text(encoding="utf-8"), "clean\n")
            self.assertEqual((Path(d) / "eslint-suppressions.json").read_text(encoding="utf-8"), '{"a": 1}')
            self.assertEqual(sorted(p.name for p in Path(d).iterdir()), [".lint-todo", "eslint-suppressions.json"])

    def test_a_todo_folder_replaces_the_checkouts_folder_dropping_deleted_todos(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / ".lint-todo").mkdir()
            (Path(d) / ".lint-todo" / "old").write_text("x", encoding="utf-8")
            self._copy_back(d, {".lint-todo": {"new": "y"}})
            self.assertEqual(sorted(p.name for p in (Path(d) / ".lint-todo").iterdir()), ["new"])

    def test_a_failed_copy_keeps_the_checkouts_file_and_is_reported(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / ".lint-todo").write_text("mine\n", encoding="utf-8")
            ok, out = self._copy_back(d, {})
            self.assertFalse(ok)
            self.assertIn("copy back .lint-todo failed", out)
            self.assertEqual((Path(d) / ".lint-todo").read_text(encoding="utf-8"), "mine\n")


class LineEndingsTest(unittest.TestCase):
    def test_crlf_templates_and_scripts_are_copied_as_lf(self):
        box = testenv.PrometheusTestContainer(".", Path("."))
        self.assertEqual(box.content("a.hbs", b"<a>\r\n</a>\r\n"), b"<a>\n</a>\n")
        self.assertEqual(box.content("app/x.js", b"a\r\nb"), b"a\nb")

    def test_other_files_are_untouched(self):
        box = testenv.PrometheusTestContainer(".", Path("."))
        self.assertIsNone(box.content("logo.png", b"\r\n"))
        self.assertIsNone(box.content("a.hbs", b"a\nb"))


class BuildWaitTest(unittest.TestCase):
    """build() sees a rebuild that finished before it started, and kills stale watchers."""

    def _box(self, log, stale=()):
        box = testenv.PrometheusTestContainer(".", Path("."))
        box.log, box.calls = log, []
        box._build_log = lambda: box.log
        box._builder_running = lambda: True
        box.stale_builders = lambda: list(stale)
        box.run_docker = None
        return box

    def test_rebuild_finished_before_build_starts(self):
        # before=0 was taken ahead of the sync; the log already shows the rebuild when build() runs
        box = self._box("Build successful (6000ms)\n")
        ok, message = box.build(["app/a.js"], before=0, timeout=10, progress=0)
        self.assertTrue(ok, message)

    def test_no_new_build_times_out(self):
        box = self._box("Build successful (6000ms)\n")
        ok, message = box.build(["app/a.js"], before=1, timeout=1, progress=0)
        self.assertFalse(ok)
        self.assertIn("did not finish", message)

    def test_stale_watcher_is_killed(self):
        box = self._box("Build successful\n", stale=[2214])
        old = testenv._docker
        testenv._docker = lambda *a, **k: box.calls.append(a)
        try:
            self.assertEqual(box.kill_stale_builders(), [2214])
        finally:
            testenv._docker = old
        self.assertIn(("exec", box.name, "kill", "-9", "2214"), box.calls)

    def test_build_cleans_stale_watchers_first(self):
        box = self._box("Build successful\n", stale=[7])
        killed = []
        box.kill_stale_builders = lambda: killed.append(1) or []
        box.build([], before=1, progress=0)
        self.assertEqual(killed, [1])

    def test_running_check_uses_the_recorded_pid(self):
        # the watch build execs ember, which renames itself to plain `ember`: pgrep -f 'ember build' misses it
        box = testenv.PrometheusTestContainer(".", Path("."))
        sent = []
        old = testenv._docker
        testenv._docker = lambda *a, **k: sent.append(a) or subprocess.CompletedProcess(a, 0)
        try:
            self.assertTrue(box._builder_running())
        finally:
            testenv._docker = old
        script = sent[0][-1]
        self.assertIn(testenv.BUILD_PID, script)
        self.assertIn("kill -0", script)
        self.assertIn("/proc/$p/cmdline", script)

    def test_restart_stops_the_recorded_build(self):
        box = self._box("Build successful\nBuild successful\n")
        stopped = []
        box._stop_builder = lambda: stopped.append(1)
        box.kill_stale_builders = lambda: []
        box.build(["package.json"], before=1, timeout=5, progress=0)
        self.assertEqual(stopped, [1])


class FakeDocker:
    """Records docker calls in place of testenv._docker; `outputs` maps a call to its stdout."""

    def __init__(self, outputs=None):
        self.calls, self.outputs = [], outputs or (lambda args: b"")
        self._old = testenv._docker

    def __enter__(self):
        testenv._docker = self
        return self

    def __exit__(self, *exc):
        testenv._docker = self._old

    def __call__(self, *args, check=True, input=None, text=True):
        self.calls.append((args, input))
        return subprocess.CompletedProcess(args, 0, self.outputs(args), "")


@unittest.skipUnless(shutil.which("git"), "needs git")
class GaiaSyncTest(unittest.TestCase):
    """The incremental copy into the gaia test container, and the copy of results back."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.src = Path(self.tmp.name) / "gaia"
        self.src.mkdir()
        subprocess.run(["git", "init", "-q", str(self.src)], check=True)
        (self.src / ".gitignore").write_text("vendor/\noutput/api-tester-*-report.json\n", encoding="utf-8")
        (self.src / "app").mkdir()
        (self.src / "app" / "a.php").write_text("<?php // a\n", encoding="utf-8")
        (self.src / "app" / "b.php").write_text("<?php // b\n", encoding="utf-8")
        (self.src / "vendor").mkdir()
        (self.src / "vendor" / "v.php").write_text("<?php\n", encoding="utf-8")
        self.box = testenv.GaiaTestContainer(self.src, Path(self.tmp.name) / "state")

    def tearDown(self):
        self.tmp.cleanup()

    def _copied(self, docker):
        """{path: content} of the files sent in tar -x calls."""
        import io
        import tarfile
        files = {}
        for args, data in docker.calls:
            if "tar" in args and "-x" in args:
                self.assertIn("www-data", args)              # owned like the image's source
                self.assertEqual(args[args.index("-C") + 1], "/var/www/html")
                with tarfile.open(fileobj=io.BytesIO(data)) as tar:
                    files.update({m.name: tar.extractfile(m).read() for m in tar.getmembers()})
        return files

    def test_first_sync_copies_everything_but_vendor(self):
        with FakeDocker() as docker:
            changed = self.box.sync()
        self.assertEqual(sorted(changed), [".gitignore", "app/a.php", "app/b.php"])
        self.assertEqual(sorted(self._copied(docker)), [".gitignore", "app/a.php", "app/b.php"])

    def test_later_syncs_copy_changes_and_delete_removed_files(self):
        with FakeDocker():
            self.box.sync()
        with FakeDocker() as docker:
            self.assertEqual(self.box.sync(), [])
        self.assertEqual(docker.calls, [])
        (self.src / "app" / "a.php").write_bytes(b"<?php // a, edited\n")
        (self.src / "app" / "b.php").unlink()
        with FakeDocker() as docker:
            changed = self.box.sync()
        self.assertEqual(changed, ["app/a.php", "app/b.php"])
        self.assertEqual(self._copied(docker), {"app/a.php": b"<?php // a, edited\n"})
        removals = [args for args, _ in docker.calls if "rm" in args]
        self.assertEqual(len(removals), 1)
        self.assertEqual(removals[0][-1], "/var/www/html/app/b.php")

    def test_fetch_copies_reports_back_and_skips_unsafe_paths(self):
        import io
        import tarfile
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            for name, body in (("output/api-tester-acl-report.json", b'{"ok":1}'), ("../escape.json", b"x")):
                info = tarfile.TarInfo(name)
                info.size = len(body)
                tar.addfile(info, io.BytesIO(body))
        with FakeDocker(lambda args: buf.getvalue()) as docker:
            copied = self.box.fetch_reports()
        self.assertEqual(copied, ["output/api-tester-acl-report.json"])
        self.assertEqual((self.src / "output" / "api-tester-acl-report.json").read_bytes(), b'{"ok":1}')
        self.assertFalse((Path(self.tmp.name) / "escape.json").exists())
        self.assertIn(testenv.REPORTS, docker.calls[0][0][-1])

    def test_fetch_without_matches_copies_nothing(self):
        with FakeDocker():
            self.assertEqual(self.box.fetch("tools/api-tester/apis/backend.json"), [])


class GaiaContainerTest(unittest.TestCase):
    """The gaia test container: gaia-test's settings, no source bind mount, OPcache on, Xdebug off."""

    SHARED = {
        "Image": "sha256:abc",
        "Config": {"Image": "gaia-gaia-test", "Entrypoint": ["docker-php-entrypoint"], "Cmd": ["apache2-foreground"],
                   "WorkingDir": "/var/www/html", "User": "",
                   "Env": ["DB_NAME=pr4m_test", "XDEBUG_MODE=debug,develop"]},
        "NetworkSettings": {"Networks": {"backend": {}, "frontend": {}}},
        "Mounts": [
            {"Type": "bind", "Source": "D:\\Old\\gaia", "Destination": "/var/www/html", "RW": True},
            {"Type": "volume", "Name": "gaia_vendor", "Destination": "/var/www/html/vendor", "RW": True},
            {"Type": "bind", "Source": "/run/desktop/mnt/host/d/Old/gaia/docker/php/conf.d/custom.ini",
             "Destination": "/usr/local/etc/php/conf.d/zz-custom.ini", "RW": False},
        ],
    }

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.box = testenv.GaiaTestContainer(Path(self.tmp.name) / "gaia", Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_run_args(self):
        args, image, command = self.box.run_args(self.SHARED)
        self.assertEqual(image, "gaia-gaia-test")
        volumes = [args[i + 1] for i, a in enumerate(args) if a == "-v"]
        self.assertIn("gaia_vendor:/var/www/html/vendor", volumes)
        self.assertFalse([v for v in volumes if v.endswith(":/var/www/html")])     # no source bind mount
        ini = next(v for v in volumes if "zz-custom.ini" in v)
        self.assertTrue(ini.startswith(self.box.checkout.as_posix() + "/docker/php/conf.d/custom.ini:"))
        self.assertTrue(ini.endswith(":ro"))
        self.assertEqual(args[args.index("--network") + 1], "backend")
        self.assertEqual(command[-2:], ["docker-php-entrypoint", "apache2-foreground"])
        self.assertIn("zend_extension=opcache", command[1])
        self.assertIn("opcache.validate_timestamps=1", command[1])
        self.assertIn(testenv.GAIA_TEST_INI_FILE, command[1])

    def test_xdebug_is_off(self):
        env = self.box.env(self.SHARED)
        self.assertIn("XDEBUG_MODE=off", env)
        self.assertNotIn("XDEBUG_MODE=debug,develop", env)
        self.assertIn("DB_NAME=pr4m_test", env)

    def test_running_container_from_the_current_image_is_reused(self):
        own = {"Image": "sha256:abc", "State": {"Running": True}, "Args": self.box.startup_args(self.SHARED)}
        old = testenv.inspect
        testenv.inspect = lambda name: self.SHARED if name == "gaia-test" else own
        self.box._create = lambda shared: None
        try:
            with FakeDocker() as docker:
                self.assertFalse(self.box.ensure())
            self.assertEqual(docker.calls, [])
            for key, value in (("Image", "sha256:new"),        # gaia-test was rebuilt: start over
                               ("Args", ["-c", "printf 'zend_extension=opcache\\n' > x && exec \"$@\""])):
                with self.subTest(changed=key):                # or an older p4m started it (another test ini)
                    with FakeDocker() as docker, mock.patch.dict(own, {key: value}):
                        self.assertTrue(self.box.ensure())
                    self.assertEqual(docker.calls[0][0], ("rm", "-f", self.box.name))
        finally:
            testenv.inspect = old

    def test_opcache_is_loaded_only_where_php_does_not_build_it_in(self):
        script = self.box.run_args(self.SHARED)[2][1]
        self.assertIn("php -n -m | grep -qx 'Zend OPcache' || echo zend_extension=opcache", script)
        self.assertNotIn("printf 'zend_extension", script)

    def test_emptied_tree_gets_writable_runtime_folders_and_empty_diagnostics_logs(self):
        with FakeDocker() as docker:
            self.box.empty()
        scripts = [args[-1] for args, _ in docker.calls]
        self.assertTrue(any("chmod 777" in c and "a+rwX" in c for c in scripts))
        self.assertTrue(any("install -m 666 /dev/null logs/php-diagnostics.log" in c for c in scripts))
        self.assertTrue(any("output" in args[-1] for args, _ in docker.calls))

    TOP = ("PID                 COMMAND\n"
           "4100                apache2 -DFOREGROUND\n"
           "4200                bash tools/api-tester/harness/run-api-tests.sh --mode backend\n"
           "4210                php vendor/bin/phpunit -c tests/phpunit.xml\n")

    def test_run_processes_are_the_test_runs_not_apache(self):
        with FakeDocker(lambda args: self.TOP if args[0] == "top" else "") as docker:
            found = self.box.run_processes()
        self.assertEqual(docker.calls[0][0], ("top", self.box.name, "-o", "pid,args"))
        self.assertEqual([l.split()[0] for l in found], ["4200", "4210"])

    def test_a_process_that_only_mentions_phpunit_is_not_a_test_run(self):
        top = "PID COMMAND\n4300 rg phpunit tests\n4310 python3 ai test gaia --slot 2\n"
        with FakeDocker(lambda args: top):
            self.assertEqual(self.box.run_processes(), [])

    def test_orphans_are_stopped_by_a_restart_before_the_tree_is_touched(self):
        with FakeDocker(lambda args: self.TOP if args[0] == "top" else "") as docker:
            found = self.box.stop_run_processes()
        self.assertEqual(len(found), 2)
        self.assertEqual(docker.calls[1][0], ("restart", "-t", "5", self.box.name))
        self.assertIn("/dev/tcp/127.0.0.1/80", docker.calls[2][0][-1])      # serving again before the run goes on

    def test_no_orphans_no_restart(self):
        with FakeDocker(lambda args: "PID COMMAND\n4100 apache2 -DFOREGROUND\n") as docker:
            self.assertEqual(self.box.stop_run_processes(), [])
        self.assertEqual([a[0] for a, _ in docker.calls], ["top"])

    def test_name_is_per_checkout(self):
        other = testenv.GaiaTestContainer(Path(self.tmp.name) / "other", Path(self.tmp.name))
        self.assertTrue(self.box.name.startswith("p4m-test-gaia-"))
        self.assertNotEqual(self.box.name, other.name)


class GaiaSlotContainerTest(unittest.TestCase):
    """A test slot's gaia container: keyed by the slot, on the slot's database, re-filled per checkout."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state"
        self.old = testenv.inspect

    def tearDown(self):
        testenv.inspect = self.old
        self.tmp.cleanup()

    def _box(self, checkout, slot=2):
        return testenv.GaiaTestContainer(Path(self.tmp.name) / checkout, self.state, slot=slot,
                                         db_name=f"pr4m_test_{slot}")

    def test_name_and_label_are_per_slot_not_per_checkout(self):
        a, b = self._box("a"), self._box("b")
        self.assertEqual(a.name, "p4m-test-gaia-slot2")
        self.assertEqual(a.name, b.name)
        self.assertEqual(a.manifest_file, b.manifest_file)
        self.assertNotEqual(a.name, self._box("a", slot=1).name)
        args, _, _ = a.run_args(GaiaContainerTest.SHARED)
        self.assertEqual(args[args.index("--label") + 1], f"{testenv.LABEL}=slot2")

    def test_db_name_is_overridden(self):
        env = self._box("a").env(GaiaContainerTest.SHARED)
        self.assertIn("DB_NAME=pr4m_test_2", env)
        self.assertNotIn("DB_NAME=pr4m_test", env)
        self.assertIn("XDEBUG_MODE=off", env)

    def test_another_checkout_empties_the_slot_first(self):
        a, b = self._box("a"), self._box("b")
        own = {"Image": "sha256:abc", "State": {"Running": True}, "Args": a.startup_args(GaiaContainerTest.SHARED)}
        testenv.inspect = lambda name: GaiaContainerTest.SHARED if name == "gaia-test" else own
        with FakeDocker():
            self.assertTrue(a.ensure())                  # nothing recorded yet: start from an empty tree
        a.manifest_file.parent.mkdir(parents=True, exist_ok=True)
        a.manifest_file.write_text("{}", encoding="utf-8")
        with FakeDocker() as docker:
            self.assertFalse(a.ensure())                 # same checkout: keep the copy, sync only changes
        self.assertEqual(docker.calls, [])
        with FakeDocker() as docker:
            self.assertTrue(b.ensure())                  # another checkout: empty it, copy everything
        self.assertIn("find /var/www/html", docker.calls[0][0][-1])
        self.assertNotIn(("rm", "-f", b.name), [c[0] for c in docker.calls])   # the container is kept
        self.assertFalse(b.manifest_file.exists())

    def test_slot_with_a_deleted_bind_source_is_recreated(self):
        gone = Path(self.tmp.name) / "issue-1" / "gaia" / "custom.ini"
        kept = Path(self.tmp.name) / "kept.ini"
        kept.write_text("x", encoding="utf-8")
        own = {"Image": "sha256:abc", "State": {"Running": True}, "Mounts": [
            {"Type": "bind", "Source": str(kept), "Destination": "/a.ini"},
            {"Type": "bind", "Source": str(gone), "Destination": "/b.ini"}]}
        testenv.inspect = lambda name: GaiaContainerTest.SHARED if name == "gaia-test" else own
        box = self._box("a")
        own["Args"] = box.startup_args(GaiaContainerTest.SHARED)
        box._create = lambda shared: None
        self.assertEqual(testenv.missing_binds(own), [str(gone)])
        with FakeDocker() as docker:
            self.assertTrue(box.ensure())
        self.assertEqual(docker.calls[0][0], ("rm", "-f", box.name))
        gone.parent.mkdir(parents=True)
        gone.write_text("x", encoding="utf-8")
        box.checkout_file.write_text(testenv.norm(box.checkout), encoding="utf-8")
        with FakeDocker() as docker:
            self.assertFalse(box.ensure())             # every source present: reused
        self.assertEqual(docker.calls, [])

    def test_clean_without_src_removes_slot_containers(self):
        with FakeDocker(lambda a: "p4m-test-gaia-slot1\n" if f"label={testenv.LABEL}" in a else "") as docker:
            self.assertEqual(testenv.clean(), ["p4m-test-gaia-slot1"])
        self.assertIn((("rm", "-f", "p4m-test-gaia-slot1"), None), docker.calls)

    def test_containers_under_a_folder_by_their_checkout_label(self):
        under = Path(tempfile.gettempdir()) / "ws" / ".runs"
        base = testenv.norm(under)
        listing = (f"p4m-test-prometheus-aa\t{base}/issue-7/prometheus\n"
                   f"p4m-test-gaia-bb\t{base}/issue-8/gaia\n"
                   f"p4m-test-prometheus-cc\t{testenv.norm(under.parent)}/prometheus\n"
                   f"p4m-test-gaia-slot1\tslot1\n"
                   f"p4m-test-other\t{base}-old/issue-9/gaia\n")
        with FakeDocker(lambda a: listing if a[0] == "ps" else "") as docker:
            found = testenv.containers(under)
        self.assertEqual(found, [("p4m-test-prometheus-aa", "issue-7/prometheus"), ("p4m-test-gaia-bb", "issue-8/gaia")])
        self.assertIn(f"label={testenv.LABEL}", docker.calls[0][0])

    def test_remove_raises_when_a_container_cant_be_removed(self):
        with FakeDocker() as docker:
            testenv.remove(["a", "b"])
        self.assertEqual([c[0] for c in docker.calls], [("rm", "-f", "a"), ("rm", "-f", "b")])
        failing = subprocess.CompletedProcess([], 1, "", "no daemon")
        with mock.patch.object(testenv.subprocess, "run", return_value=failing), \
                self.assertRaises(testenv.TestEnvError):
            testenv.remove(["a"])


class BindContainerChoiceTest(unittest.TestCase):
    """Which container a checkout's gaia commands (tests, migrations) run in."""

    def setUp(self):
        self.checkout = Path(tempfile.gettempdir()).resolve() / "ws-gaia"
        self.old = testenv.inspect, testenv._docker
        self.created = []

    def tearDown(self):
        testenv.inspect, testenv._docker = self.old

    def _shared(self, source):
        return {"Config": {"Image": "gaia", "Env": [], "Cmd": [], "Entrypoint": []},
                "State": {"Running": True}, "NetworkSettings": {"Networks": {"backend": {}}},
                "Mounts": [{"Type": "bind", "Source": str(source), "Destination": "/var/www/html"}]}

    def _resolve(self, source):
        shared = self._shared(source)
        testenv.inspect = lambda name: shared if name == "gaia-dev" else None
        testenv._docker = lambda *a, **k: self.created.append(a) or subprocess.CompletedProcess(a, 0, "", "")
        return testenv.BindTestContainer("gaia-dev", self.checkout, "/var/www/html").resolve()

    def test_shared_container_serving_the_checkout_is_used(self):
        self.assertEqual(self._resolve(self.checkout), ("gaia-dev", ""))
        self.assertEqual(self.created, [])

    def test_shared_container_with_another_checkout_gets_a_throwaway(self):
        name, note = self._resolve(self.checkout.parent / "other-gaia")
        self.assertTrue(name.startswith("p4m-test-gaia-dev-"))
        self.assertIn("started", note)
        run = next(c for c in self.created if c[0] == "run")
        self.assertIn(f"{self.checkout.as_posix()}:/var/www/html", run)


class CleanMatchTest(unittest.TestCase):
    """`p4m test clean --src <path>` finds the container started for that path, however --src is spelt."""

    def test_clean_filter_matches_the_gaia_container_label(self):
        with tempfile.TemporaryDirectory() as d:
            checkout = Path(d) / "baseline" / "gaia"
            box = testenv.GaiaTestContainer(checkout, Path(d))
            args, _, _ = box.run_args(GaiaContainerTest.SHARED)
            label = args[args.index("--label") + 1]
            spellings = [str(checkout), str(checkout) + os.sep, checkout.as_posix()]
            if testenv.IS_WINDOWS:
                spellings.append(str(checkout).upper())
            for src in spellings:
                with FakeDocker(lambda a: box.name + "\n" if f"label={label}" in a else "") as docker:
                    self.assertEqual(testenv.clean(src), [box.name], src)
                self.assertIn((("rm", "-f", box.name), None), docker.calls)


@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("bash"), "needs /proc and bash")
class BuilderScriptTest(unittest.TestCase):
    """The shell checks against real processes: a live `ember`, a dead pid, a live non-ember pid."""

    def _run(self, script, pid_file):
        return subprocess.run(["sh", "-c", script.replace(testenv.BUILD_PID, pid_file)
                               .replace("pgrep -f '[e]mber build'", "false")]).returncode

    def test_recorded_builder(self):
        with tempfile.TemporaryDirectory() as tmp:
            pid_file = os.path.join(tmp, "build.pid")
            ember = subprocess.Popen(["bash", "-c", "exec -a ember sleep 30"])
            other = subprocess.Popen(["sleep", "30"])
            try:
                Path(pid_file).write_text(str(ember.pid))
                self.assertEqual(self._run(testenv.BUILDER_RUNNING_SCRIPT, pid_file), 0)
                Path(pid_file).write_text(str(other.pid))                  # pid reused by something else
                self.assertNotEqual(self._run(testenv.BUILDER_RUNNING_SCRIPT, pid_file), 0)
                Path(pid_file).write_text(str(ember.pid))
                self._run(testenv.STOP_BUILDER_SCRIPT.replace("sleep 1", "true"), pid_file)
                self.assertIsNotNone(ember.wait(timeout=5))
                self.assertFalse(os.path.exists(pid_file))
                self.assertNotEqual(self._run(testenv.BUILDER_RUNNING_SCRIPT, pid_file), 0)  # no pid file
            finally:
                for p in (ember, other):
                    p.kill()


class PrometheusKeysTest(unittest.TestCase):
    """The test image is keyed by the Dockerfile, the node_modules volume by the image and package.json (+ lock)."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        (self.dir / "Dockerfile").write_bytes(b"FROM node:22-bookworm\n")
        (self.dir / "package.json").write_bytes(b'{"name": "prometheus"}\n')

    def test_names(self):
        image, volume = testenv.prometheus_keys(self.dir)
        self.assertRegex(image, r"^p4m-test-prometheus:[0-9a-f]{12}$")
        self.assertRegex(volume, r"^p4m-test-prometheus-nm-[0-9a-f]{12}$")

    def test_same_files_same_keys_whatever_the_line_endings(self):
        keys = testenv.prometheus_keys(self.dir)
        other = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, other, ignore_errors=True)
        (other / "Dockerfile").write_bytes(b"FROM node:22-bookworm\r\n")
        (other / "package.json").write_bytes(b'{"name": "prometheus"}\r\n')
        self.assertEqual(testenv.prometheus_keys(other), keys)

    def test_package_json_changes_only_the_volume(self):
        image, volume = testenv.prometheus_keys(self.dir)
        (self.dir / "package.json").write_bytes(b'{"name": "prometheus", "overrides": {}}\n')
        self.assertEqual(testenv.prometheus_keys(self.dir)[0], image)
        self.assertNotEqual(testenv.prometheus_keys(self.dir)[1], volume)

    def test_a_lockfile_changes_the_volume(self):
        volume = testenv.prometheus_keys(self.dir)[1]
        (self.dir / "package-lock.json").write_bytes(b"{}\n")
        self.assertNotEqual(testenv.prometheus_keys(self.dir)[1], volume)

    def test_dockerfile_changes_image_and_volume(self):
        """Another npm resolves the same package.json differently (npm 8 ignored `overrides`)."""
        image, volume = testenv.prometheus_keys(self.dir)
        (self.dir / "Dockerfile").write_bytes(b"FROM node:16\n")
        new_image, new_volume = testenv.prometheus_keys(self.dir)
        self.assertNotEqual(new_image, image)
        self.assertNotEqual(new_volume, volume)

    def test_no_dockerfile_is_a_clear_error(self):
        (self.dir / "Dockerfile").unlink()
        with self.assertRaisesRegex(testenv.TestEnvError, "no Dockerfile"):
            testenv.prometheus_keys(self.dir)


class PrometheusPrepareTest(unittest.TestCase):
    """Image build and dependency install: done once per key, reused after, never on the dev stack's volume."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        (self.dir / "Dockerfile").write_text("FROM node:22-bookworm\n", encoding="utf-8")
        (self.dir / "package.json").write_text('{"name": "prometheus"}\n', encoding="utf-8")
        patcher = mock.patch.object(testenv, "LOCK_DIR", self.dir / "locks")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_build_uses_a_context_of_the_dockerfile_alone(self):
        seen = {}

        def docker(*args, check=True, input=None, text=True):
            if args[0] == "image":
                return subprocess.CompletedProcess(args, 1, "", "")
            context = Path(args[-1])
            seen["files"] = sorted(p.name for p in context.iterdir())
            seen["dockerfile"] = (context / "Dockerfile").read_text(encoding="utf-8")
            seen["args"] = args
            return subprocess.CompletedProcess(args, 0, "", "")
        with mock.patch.object(testenv, "_docker", docker):
            self.assertTrue(testenv.build_image(self.dir, "p4m-test-prometheus:abc"))
        self.assertEqual(seen["files"], ["Dockerfile", "package.json"])
        self.assertEqual(seen["dockerfile"], "FROM node:22-bookworm\n")
        self.assertIn(f"{testenv.PROMETHEUS_RESOURCE}=image", seen["args"])

    def test_an_existing_image_is_not_rebuilt(self):
        calls = []

        def docker(*args, check=True, input=None, text=True):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, "", "")
        with mock.patch.object(testenv, "_docker", docker):
            self.assertFalse(testenv.build_image(self.dir, "p4m-test-prometheus:abc"))
        self.assertEqual([c[0] for c in calls], ["image"])


class PrometheusReadyTest(unittest.TestCase):
    """Whether a checkout's image and node_modules install exist: cheap, and never creates the volume."""

    def ready(self, image=True, volume=True, stamp=VOLUME):
        calls = []

        def docker(*args, check=True, **kw):
            calls.append(args)
            if args[:2] == ("image", "inspect"):
                return subprocess.CompletedProcess(args, 0 if image else 1, "", "")
            if args[:2] == ("volume", "inspect"):
                return subprocess.CompletedProcess(args, 0 if volume else 1, "", "")
            return subprocess.CompletedProcess(args, 0, stamp + "\n", "")
        with mock.patch.object(testenv, "prometheus_keys", return_value=(IMAGE, VOLUME)), \
                mock.patch.object(testenv, "_docker", docker):
            return testenv.prometheus_ready("."), [c[0] for c in calls]

    def test_ready_when_the_volume_holds_its_install(self):
        self.assertEqual(self.ready(), (True, ["image", "volume", "run"]))

    def test_missing_image_is_not_ready_without_reading_the_volume(self):
        self.assertEqual(self.ready(image=False), (False, ["image"]))

    def test_missing_volume_is_not_ready_and_is_not_created_by_the_check(self):
        self.assertEqual(self.ready(volume=False), (False, ["image", "volume"]))

    def test_volume_without_a_valid_stamp_is_not_ready(self):
        self.assertEqual(self.ready(stamp=""), (False, ["image", "volume", "run"]))


class PrometheusPrepareCheckoutTest(unittest.TestCase):
    """prepare_prometheus: the image and the install, under their locks (volume, then image), and no container."""

    def prepare(self, built, installed):
        with prepared(), mock.patch.object(testenv, "_docker") as docker:
            testenv.build_image.return_value = built
            testenv.install_deps.return_value = installed
            result = testenv.prepare_prometheus("co")
            testenv.build_image.assert_called_once_with("co", IMAGE)
            testenv.install_deps.assert_called_once_with("co", IMAGE, VOLUME)
            self.assertEqual([c.args[0] for c in testenv.preparing.call_args_list], [VOLUME])
        docker.assert_not_called()          # build_image and install_deps make no container of their own here
        return result

    def test_ready_is_a_no_op(self):
        self.assertEqual(self.prepare(False, False), (False, False))

    def test_missing_image_builds_and_installs(self):
        self.assertEqual(self.prepare(True, True), (True, True))

    def test_missing_stamp_installs_only(self):
        self.assertEqual(self.prepare(False, True), (False, True))

    def test_a_failed_install_raises(self):
        with prepared():
            testenv.install_deps.side_effect = testenv.TestEnvError("npm install into v failed (exit 1)")
            with self.assertRaisesRegex(testenv.TestEnvError, "npm install"):
                testenv.prepare_prometheus("co")


class PrometheusEnsureTest(unittest.TestCase):
    """The container is reused while it runs on the checkout's image and volume, and replaced when they change."""

    def setUp(self):
        self.box = testenv.PrometheusTestContainer(".", Path("."))
        self.box.manifest_file = Path("nonexistent-manifest")
        self.info = {"Config": {"Env": [f"JOBS={testenv.PROMETHEUS_JOBS}"], "Image": IMAGE},
                     "State": {"Running": True}, "HostConfig": {"Memory": self.box.memory_limit},
                     "Mounts": OWN_MOUNTS}
        self.calls = []
        locks = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, locks, ignore_errors=True)
        for name, value in (("inspect", lambda n: self.info if n == self.box.name else None),
                            ("_docker", lambda *a, **k: self.calls.append(a)),
                            ("LOCK_DIR", locks)):
            p = mock.patch.object(testenv, name, value)
            p.start()
            self.addCleanup(p.stop)

    def test_matching_container_is_reused(self):
        with prepared():
            self.assertFalse(self.box.ensure())
            testenv.install_deps.assert_not_called()
        self.assertEqual(self.calls, [])

    def test_changed_package_json_gets_a_new_container_on_the_new_volume(self):
        with prepared():
            testenv.prometheus_keys.return_value = (IMAGE, "p4m-test-prometheus-nm-new")
            self.assertTrue(self.box.ensure())
            testenv.install_deps.assert_called_once_with(self.box.checkout, IMAGE, "p4m-test-prometheus-nm-new")
        self.assertIn(("rm", "-f", self.box.name), self.calls)
        run = next(c for c in self.calls if c[0] == "run")
        self.assertIn("p4m-test-prometheus-nm-new:/prometheus/node_modules", run)

    def test_changed_dockerfile_builds_the_new_image(self):
        with prepared():
            testenv.prometheus_keys.return_value = ("p4m-test-prometheus:new", VOLUME)
            self.assertTrue(self.box.ensure())
            testenv.build_image.assert_called_once_with(self.box.checkout, "p4m-test-prometheus:new")
            testenv._build_image.assert_called_once_with(self.box.checkout, "p4m-test-prometheus:new")
            self.assertEqual([c.args[0] for c in testenv.preparing.call_args_list],
                             [VOLUME, "p4m-test-prometheus:new"])
        run = next(c for c in self.calls if c[0] == "run")
        self.assertIn("p4m-test-prometheus:new", run)


class PrometheusLockTest(unittest.TestCase):
    def setUp(self):
        self.locks = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.locks, ignore_errors=True)
        p = mock.patch.object(testenv, "LOCK_DIR", self.locks)
        p.start()
        self.addCleanup(p.stop)

    def test_preparing_holds_the_lock_and_a_second_run_waits(self):
        with testenv.preparing(VOLUME):
            self.assertTrue(filelock.is_held(testenv._lock_file(VOLUME)))
            with mock.patch.object(testenv, "LOCK_WAIT", 0), mock.patch.object(filelock, "POLL_SECONDS", 0.01):
                with self.assertRaisesRegex(testenv.TestEnvError, "held by a running process"):
                    with testenv.preparing(VOLUME):
                        pass
        self.assertFalse(filelock.is_held(testenv._lock_file(VOLUME)))

    def test_other_keys_do_not_wait(self):
        with testenv.preparing(VOLUME), mock.patch.object(testenv, "LOCK_WAIT", 0):
            with testenv.preparing("p4m-test-prometheus-nm-other"):
                pass

    def test_lock_file_names_are_safe(self):
        self.assertEqual(testenv._lock_file("p4m-test-prometheus:abc").name, "p4m-test-prometheus_abc.lock")

    def test_prune_waits_for_preparing_runs(self):
        calls = []
        with mock.patch.object(testenv, "_docker", lambda *a, **k: calls.append(a)):
            with testenv.preparing(VOLUME):
                self.assertEqual(testenv.prune_prometheus(), [])
        self.assertEqual(calls, [])


class PrometheusPruneTest(unittest.TestCase):
    def test_removes_only_unused_images_and_volumes(self):
        used = {"p4m-test-prometheus-nm-a", "p4m-test-prometheus:a"}
        removed = []

        def docker(*args, check=True, input=None, text=True):
            out = ""
            if args[:2] == ("volume", "ls"):
                out = "p4m-test-prometheus-nm-a\np4m-test-prometheus-nm-b\n"
            elif args[:2] == ("image", "ls"):
                out = "p4m-test-prometheus:a\np4m-test-prometheus:b\n<none>:<none>\n"
            elif args[0] == "ps":
                out = "abc\n" if args[-1].split("=", 1)[1] in used else ""
            elif args[1] == "rm":
                removed.append(args[2])
            return subprocess.CompletedProcess(args, 0, out, "")
        locks = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, locks, ignore_errors=True)
        with mock.patch.object(testenv, "LOCK_DIR", locks), mock.patch.object(testenv, "_docker", docker):
            self.assertEqual(testenv.prune_prometheus(), ["p4m-test-prometheus-nm-b", "p4m-test-prometheus:b"])
        self.assertEqual(removed, ["p4m-test-prometheus-nm-b", "p4m-test-prometheus:b"])

    def test_skips_what_a_run_holds(self):
        locks = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, locks, ignore_errors=True)
        removed = []

        def docker(*args, check=True, input=None, text=True):
            out = "p4m-test-prometheus-nm-b\n" if args[:2] == ("volume", "ls") else ""
            if args[1:2] == ("rm",):
                removed.append(args[2])
            return subprocess.CompletedProcess(args, 0, out, "")
        held = mock.MagicMock(side_effect=filelock.LockTimeout("held"))
        with mock.patch.object(testenv, "LOCK_DIR", locks), mock.patch.object(testenv, "_docker", docker),                 mock.patch.object(filelock, "held", held):
            self.assertEqual(testenv.prune_prometheus(), [])
        self.assertEqual(removed, [])

    def test_keeps_the_npm_cache_volume(self):
        labels = {"p4m-test-prometheus-nm-b": "deps", "p4m-test-prometheus-npm-cache": "cache"}
        removed = []

        def docker(*args, check=True, **kw):
            out = ""
            if args[:2] == ("volume", "ls"):
                want = args[args.index("--filter") + 1].rsplit("=", 1)[1]
                out = "".join(f"{n}\n" for n, what in labels.items() if what == want)
            elif args[1:2] == ("rm",):
                removed.append(args[2])
            return subprocess.CompletedProcess(args, 0, out, "")
        locks = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, locks, ignore_errors=True)
        with mock.patch.object(testenv, "LOCK_DIR", locks), mock.patch.object(testenv, "_docker", docker):
            testenv.prune_prometheus()
        self.assertEqual(removed, ["p4m-test-prometheus-nm-b"])

    def test_stopped_installs_go_first_so_they_do_not_pin_a_volume(self):
        locks = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, locks, ignore_errors=True)
        order = []
        stopped = mock.Mock(side_effect=lambda *a: order.append("installs"))

        def docker(*args, check=True, **kw):
            order.append(args[:2])
            return subprocess.CompletedProcess(args, 0, "", "")
        with mock.patch.object(testenv, "LOCK_DIR", locks), mock.patch.object(testenv, "_docker", docker), \
                mock.patch.object(testenv.prometheus_deps, "prune_stopped_installs", stopped):
            testenv.prune_prometheus()
        stopped.assert_called_once_with(docker, testenv._lock_file)
        self.assertEqual(order[0], "installs")


class PhpVersionTest(unittest.TestCase):
    def _checkout(self, dockerfile):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        if dockerfile is not None:
            (d / "Dockerfile").write_text(dockerfile, encoding="utf-8")
        return d

    def test_version_from_the_from_tag(self):
        d = self._checkout("FROM ghcr.io/projects4me/gaia-env:8.5.12-phalcon5.23.0" + chr(10) + "RUN true" + chr(10))
        self.assertEqual(testenv.dockerfile_php_version(d), "8.5.12")

    def test_no_dockerfile_or_no_version_in_the_tag(self):
        self.assertEqual(testenv.dockerfile_php_version(self._checkout(None)), "")
        self.assertEqual(testenv.dockerfile_php_version(self._checkout("FROM rananoman/gaia:env-dev" + chr(10))), "")

    def test_outdated_compares_the_parts_the_tag_names(self):
        self.assertTrue(testenv.outdated_php("8.5.12", "7.4.33"))
        self.assertTrue(testenv.outdated_php("8.5", "8.4.1"))
        self.assertFalse(testenv.outdated_php("8.5", "8.5.12"))
        self.assertFalse(testenv.outdated_php("8.5.12", "8.5.12"))

    def test_unknown_is_not_outdated(self):
        self.assertFalse(testenv.outdated_php("", "7.4.33"))
        self.assertFalse(testenv.outdated_php("8.5.12", ""))

    def test_container_reports_its_version(self):
        box = testenv.GaiaTestContainer(tempfile.gettempdir(), tempfile.gettempdir())
        out = lambda text, code=0: subprocess.CompletedProcess([], code, text, "")
        with mock.patch.object(testenv, "_docker", return_value=out("8.5.12")):
            self.assertEqual(box.php_version(), "8.5.12")
        with mock.patch.object(testenv, "_docker", return_value=out("", 1)):
            self.assertEqual(box.php_version(), "")


class TrackedFilesTest(unittest.TestCase):
    """The sync copies tracked and untracked-but-not-ignored files, so a new test and class reach the container."""

    def test_untracked_files_are_selected_and_ignored_ones_are_not(self):
        with tempfile.TemporaryDirectory() as d:
            git = lambda *a: subprocess.run(["git", "-C", d, *a], check=True, capture_output=True)
            git("init", "-q")
            (Path(d) / ".gitignore").write_text("ignored.txt\n")
            (Path(d) / "tracked.php").write_text("<?php")
            git("add", ".gitignore", "tracked.php")
            (Path(d) / "tests" / "new").mkdir(parents=True)
            (Path(d) / "tests" / "new" / "NewTest.php").write_text("<?php")
            (Path(d) / "ignored.txt").write_text("x")
            (Path(d) / "vendor").mkdir()
            (Path(d) / "vendor" / "a.php").write_text("<?php")
            files = testenv._tracked_files(d, testenv.GAIA_SYNC_EXCLUDE)
            self.assertEqual(sorted(files), [".gitignore", "tests/new/NewTest.php", "tracked.php"])

    def test_tracked_docs_markdown_is_selected_but_other_docs_are_not(self):
        with tempfile.TemporaryDirectory() as d:
            git = lambda *a: subprocess.run(["git", "-C", d, *a], check=True, capture_output=True)
            git("init", "-q")
            (Path(d) / "docs" / "ui").mkdir(parents=True)
            (Path(d) / "docs" / "ui" / "design-system.md").write_text("# ds")
            (Path(d) / "docs" / "ui" / "shot.png").write_text("x")
            git("add", "docs")
            (Path(d) / "docs" / "local.md").write_text("untracked")
            files = testenv._tracked_files(d, testenv.SYNC_EXCLUDE, testenv.SYNC_TRACKED_ONLY)
            self.assertEqual(files, ["docs/ui/design-system.md"])
            self.assertEqual(testenv._tracked_files(d, testenv.SYNC_EXCLUDE), [])

    def test_only_the_prometheus_container_syncs_tracked_docs(self):
        self.assertEqual(testenv.PrometheusTestContainer.tracked_only, testenv.SYNC_TRACKED_ONLY)
        self.assertIsNone(testenv.GaiaTestContainer.tracked_only)

    def test_a_tracked_doc_deleted_from_the_tree_is_still_listed(self):
        with tempfile.TemporaryDirectory() as d:
            subprocess.run(["git", "-C", d, "init", "-q"], check=True, capture_output=True)
            (Path(d) / "docs").mkdir()
            (Path(d) / "docs" / "a.md").write_text("x")
            subprocess.run(["git", "-C", d, "add", "docs"], check=True, capture_output=True)
            (Path(d) / "docs" / "a.md").unlink()
            files = testenv._tracked_files(d, testenv.SYNC_EXCLUDE, testenv.SYNC_TRACKED_ONLY)
            self.assertEqual(files, ["docs/a.md"])


class DiagnosticsGateTest(unittest.TestCase):
    """Gaia CI's PHP diagnostics gate in a gaia test container (`p4m test diagnostics`)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.box = testenv.GaiaTestContainer(Path(self.tmp.name), Path(self.tmp.name) / "state", slot=2)

    def tearDown(self):
        self.tmp.cleanup()

    def test_clear_recreates_both_logs_empty_and_writable_by_apache_and_phpunit(self):
        with FakeDocker() as docker:
            self.box.clear_diagnostics()
        (args, _), = docker.calls
        self.assertEqual(args[:5], ("exec", "-w", "/var/www/html", "p4m-test-gaia-slot2", "sh"))
        for log in testenv.DIAGNOSTICS_LOGS:
            self.assertIn(f"rm -f {log} && install -m 666 /dev/null {log}", args[-1])

    def test_the_gate_lints_then_reports_on_the_three_logs_failing_on_gaia_code(self):
        cmd = self.box.diagnostics_command()
        self.assertEqual(cmd[:5], ["docker", "exec", "-w", "/var/www/html", "p4m-test-gaia-slot2"])
        script = cmd[-1]
        self.assertLess(script.index("lint-php.sh logs/php-lint.log"), script.index("deprecations-report.php"))
        self.assertNotIn("touch", script)          # a log no step wrote fails the report ("Cannot read")
        self.assertTrue(script.endswith("--fail-on-gaia logs/php-diagnostics-phpunit.log logs/php-diagnostics.log "
                                        "logs/php-lint.log"))


if __name__ == "__main__":
    unittest.main()
