import json
import re
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ai"))

from lib import common, ship, tests  # noqa: E402

PYTEST_OUT = ("=== short test summary info ===\nFAILED tests/test_a.py::test_x - boom\n"
              "=== 1 failed, 4 passed in 0.50s ===\n")


class StaleProjectsTest(unittest.TestCase):
    NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)

    def test_old_projects_are_selected_and_recent_ones_kept(self):
        items = [("/mnemosyne-test-aaaaaaaaaa-db-1", self.NOW - timedelta(hours=11)),
                 ("mnemosyne-test-bbbbbbbbbb-db-1", self.NOW - timedelta(minutes=20))]
        self.assertEqual(tests.stale_projects(items, self.NOW), ["mnemosyne-test-aaaaaaaaaa"])

    def test_a_project_is_judged_by_its_newest_item(self):
        items = [("/mnemosyne-test-aaaaaaaaaa-db-1", self.NOW - timedelta(hours=11)),
                 ("[mnemosyne-test-aaaaaaaaaa-tests:latest]", self.NOW - timedelta(minutes=5))]
        self.assertEqual(tests.stale_projects(items, self.NOW), [])

    def test_other_names_are_ignored(self):
        items = [("/gaia-test-db", self.NOW - timedelta(days=3)), ("/mnemosyne-test-x-db-1", self.NOW - timedelta(days=3))]
        self.assertEqual(tests.stale_projects(items, self.NOW), [])


class DockerCreatedTest(unittest.TestCase):
    def test_parses_nanoseconds_and_the_utc_offset(self):
        with mock.patch.object(tests, "_docker_lines",
                               return_value=["2026-12-08T12:03:32.673616395+01:00 /mnemosyne-test-aaaaaaaaaa-db-1", ""]):
            [(name, created)] = tests._docker_created("container", ["abc"])
        self.assertEqual(name, "/mnemosyne-test-aaaaaaaaaa-db-1")
        self.assertEqual(created, datetime(2026, 12, 8, 11, 3, 32, tzinfo=timezone.utc))


class MnemosyneRegistrationTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(tests, "remove_stale_mnemosyne_projects")
        self.cleanup = patcher.start()
        self.addCleanup(patcher.stop)

    def test_repo_project_and_base_branch(self):
        self.assertEqual(common.REPOS["mnemosyne"], "Projects4Me/mnemosyne")
        self.assertEqual(common.PROJECT_FOR_REPO["mnemosyne"], "A Mnemosyne")
        self.assertEqual(common.base_branch("mnemosyne"), "main")
        self.assertEqual(ship.SHORTCODE["A Mnemosyne"], "am")

    def test_suite_is_registered(self):
        self.assertEqual(tests.SUITES["mnemosyne"], ["mnemosyne"])

    def test_agent_configs_map_the_project_to_the_repo(self):
        for rel in ("talos/agents/odysseus/agent.json", "talos/agents/nestor/agent.json",
                    "talos/agents/gaia-runtime/template.json"):
            cfg = json.loads((ROOT / rel).read_text(encoding="utf-8"))
            self.assertEqual(cfg["projects"].get("A Mnemosyne"), "mnemosyne", rel)

    def test_missing_compose_file_fails_with_a_message(self):
        with tempfile.TemporaryDirectory() as d:
            r = tests.mnemosyne(d)
        self.assertNotEqual(r.rc, 0)
        self.assertIn("docker-compose.test.yml", r.summary)

    def test_runs_compose_with_a_unique_project_and_always_tears_down(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "docker-compose.test.yml").write_text("services: {}", encoding="utf-8")
            with mock.patch.object(tests, "_run_logged", return_value=(1, PYTEST_OUT, "log")) as run, \
                    mock.patch.object(tests.subprocess, "run") as down:
                r = tests.mnemosyne(d)
                tests.mnemosyne(d)
            up = run.call_args_list[0].args[1]
            self.assertIn("--exit-code-from", up)
            self.assertEqual(up[up.index("--exit-code-from") + 1], "tests")
            self.assertEqual(down.call_args_list[0].args[0][-4:], ["down", "-v", "--rmi", "local"])
            projects = {c.args[1][c.args[1].index("-p") + 1] for c in run.call_args_list}
            self.assertEqual(len(projects), 2)
        self.assertEqual(r.rc, 1)
        self.assertEqual(r.failures, ["tests/test_a.py::test_x"])
        self.assertIn("1 failed, 4 passed", r.summary)

    def test_compose_prefixed_output_is_parsed(self):
        prefixed = "".join(f"tests-1  | {l}\n" for l in PYTEST_OUT.splitlines())
        prefixed = "db-1  | ready\n" + prefixed
        r = tests._pytest_result(prefixed, "log", 1, "mnemosyne")
        self.assertEqual(r.failures, ["tests/test_a.py::test_x"])
        self.assertEqual(r.summary, "mnemosyne: 1 failed, 4 passed in 0.50s")
        passing = "tests-1  | ===== 1074 passed in 468.53s =====\n"
        self.assertEqual(tests._pytest_result(passing, "log", 0, "mnemosyne").summary,
                         "mnemosyne: 1074 passed in 468.53s")

    def test_teardown_runs_when_the_run_is_interrupted(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "docker-compose.test.yml").write_text("services: {}", encoding="utf-8")
            with mock.patch.object(tests, "_run_logged", side_effect=KeyboardInterrupt), \
                    mock.patch.object(tests.subprocess, "run") as down:
                with self.assertRaises(KeyboardInterrupt):
                    tests.mnemosyne(d)
            down.assert_called_once()

    def test_filter_runs_only_pytest_with_its_arguments_and_tears_down(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "docker-compose.test.yml").write_text("services: {}", encoding="utf-8")
            with mock.patch.object(tests, "_run_logged", return_value=(0, "=== 3 passed in 0.2s ===\n", "log")) as run, \
                    mock.patch.object(tests.subprocess, "run") as down:
                r = tests.mnemosyne(d, 'tests/test_mcp_v2_integration.py -k "tools or refused"')
            cmd = run.call_args.args[1]
            self.assertEqual(cmd[cmd.index("run"):cmd.index("tests") + 1], ["run", "--rm", "--build", "-T", "tests"])
            self.assertNotIn("up", cmd)
            self.assertEqual(cmd[cmd.index("pytest"):],
                             ["pytest", "-rfE", "tests/test_mcp_v2_integration.py", "-k", "tools or refused", "--no-cov"])
            self.assertIs(run.call_args.kwargs["stdin"], tests.subprocess.DEVNULL)
            self.assertEqual(down.call_args.args[0][-4:], ["down", "-v", "--rmi", "local"])
            self.assertEqual(down.call_args.args[0][:5], cmd[:5])      # the same compose project
        self.assertEqual((r.rc, r.ran), (0, 3))

    def test_slash_filter_is_always_escaped_test_names(self):
        for names in (["tests/test_a.py::test_x[1-2]", "tests/test_b.py::test_y"],
                      ["tests/test_a.py::test_x[a\\]", "tests/test_b.py::test_y[p|q]"],     # backslash, | in a name
                      ["tests/test_a.py::test_x[hello world]"]):
            self.assertEqual(tests.pytest_args("/" + "|".join(re.escape(n) for n in names) + "/"), names)

    def test_other_filters_are_shell_words(self):
        self.assertEqual(tests.pytest_args("tests/test_a.py"), ["tests/test_a.py"])
        self.assertEqual(tests.pytest_args("tests/a.py::t tests/b.py"), ["tests/a.py::t", "tests/b.py"])
        self.assertEqual(tests.pytest_args("-k 'a or b' tests/a.py::t"), ["-k", "a or b", "tests/a.py::t"])

    def test_unparsable_filter_fails_without_running(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "docker-compose.test.yml").write_text("services: {}", encoding="utf-8")
            with mock.patch.object(tests, "_run_logged") as run:
                r = tests.mnemosyne(d, 'tests/a.py -k "open')
        run.assert_not_called()
        self.assertNotEqual(r.rc, 0)
        self.assertIn("--filter", r.summary)

    def test_run_suite_passes_the_mnemosyne_filter(self):
        with mock.patch.object(tests, "mnemosyne", return_value="r") as m:
            tests.run_suite("mnemosyne", "mnemosyne", "/src", {"mnemosyne": "tests/x.py"})
        m.assert_called_once_with("/src", "tests/x.py")


class FilterRefusalTest(unittest.TestCase):
    def _args(self, repo, flt):
        return mock.Mock(repo=repo, filter=flt, explain=None, case=None, suite=None, changed=False, no_baseline=False)

    def test_filter_is_refused_for_repos_whose_suites_run_whole(self):
        for repo in ("hermes", "ares", "deltos", "dev-tools"):
            with mock.patch.object(tests, "require_matching_workspace"), mock.patch.object(tests, "announce_checkout"), \
                    mock.patch.object(tests, "_run_and_record") as run, \
                    mock.patch.object(tests, "say") as say:
                self.assertEqual(tests.cmd_test(self._args(repo, "x")), 2, repo)
            run.assert_not_called()
            self.assertIn("can't run a subset", say.call_args.args[0])

    def test_mnemosyne_filter_targets_its_suite_and_is_not_a_full_run(self):
        with mock.patch.object(tests, "require_matching_workspace"), mock.patch.object(tests, "announce_checkout"), \
                mock.patch.object(tests, "repo_dir", return_value="/src"), \
                mock.patch.object(tests, "_run_and_record", return_value=0) as run, mock.patch.object(tests, "say"):
            tests.cmd_test(self._args("mnemosyne", "tests/a.py"))
        self.assertEqual(run.call_args.args[3:5], ({"mnemosyne": "tests/a.py"}, False))


class CleanBaseTest(unittest.TestCase):
    def _clean(self, head, status, sha="abc"):
        answers = {"rev-parse": head, "status": status}
        with mock.patch.object(tests.baseline, "git", side_effect=lambda repo, cmd, *a, **k: answers[cmd]):
            return tests.baseline.is_clean_base("mnemosyne", sha)

    def test_only_the_base_commit_with_no_tracked_change_is_the_clean_base(self):
        self.assertTrue(self._clean("abc", ""))
        self.assertFalse(self._clean("def", ""))                   # a branch with commits
        self.assertFalse(self._clean("abc", " M app/x.py"))       # uncommitted work on the base
        self.assertFalse(self._clean("abc", "", sha=""))           # no merge-base


class ClassifyTest(unittest.TestCase):
    """How _run_and_record classifies a failure: a filtered run on the clean base commit never reads or builds the
    baseline, so a failure stays a failure; otherwise a stored baseline excuses it, with or without --no-baseline."""
    FAILING = tests.SuiteResult("mnemosyne", "mnemosyne: 1 failed, 2 passed", ["tests/a.py::t"], "log", 1, 1, 3)

    def _run(self, on_clean_base):
        args = mock.Mock(slot=None, filter="tests/a.py::t", no_baseline=False)
        with mock.patch.object(tests, "run_suite", return_value=self.FAILING), \
                mock.patch.object(tests, "git", return_value="abc"), \
                mock.patch.object(tests.baseline, "is_clean_base", return_value=on_clean_base), \
                mock.patch.object(tests.baseline, "load", return_value={"mnemosyne": ["tests/a.py::t"]}) as load, \
                mock.patch.object(tests.baseline, "require") as require, \
                mock.patch.object(tests.results, "tree_fingerprint"), \
                mock.patch.object(tests.results, "changed_since", return_value=False), \
                mock.patch.object(tests.results, "record") as record, mock.patch.object(tests, "say"):
            rc = tests._run_and_record(args, "mnemosyne", "/src", {"mnemosyne": "tests/a.py::t"}, False,
                                       ["mnemosyne"])
        return rc, load, require, record

    def test_filtered_failure_on_the_clean_base_fails(self):
        rc, load, require, record = self._run(on_clean_base=True)
        self.assertEqual(rc, 1)
        load.assert_not_called()
        require.assert_not_called()
        self.assertFalse(record.call_args.args[2])          # never a full run

    def test_no_baseline_still_uses_a_stored_baseline(self):
        args = mock.Mock(slot=None, filter=None, no_baseline=True)
        with mock.patch.object(tests, "run_suite", return_value=self.FAILING), \
                mock.patch.object(tests, "git", return_value="abc"), \
                mock.patch.object(tests.baseline, "is_clean_base", return_value=False), \
                mock.patch.object(tests.baseline, "load", return_value={"mnemosyne": ["tests/a.py::t"]}), \
                mock.patch.object(tests.baseline, "require") as require, \
                mock.patch.object(tests.results, "tree_fingerprint"), \
                mock.patch.object(tests.results, "changed_since", return_value=False), \
                mock.patch.object(tests.results, "record"), mock.patch.object(tests, "say"):
            self.assertEqual(tests._run_and_record(args, "mnemosyne", "/src", {}, True, ["mnemosyne"]), 0)
        require.assert_not_called()

    def test_filtered_failure_on_a_branch_known_on_the_base_passes(self):
        rc, load, _, _ = self._run(on_clean_base=False)
        self.assertEqual(rc, 0)
        load.assert_called_once()


if __name__ == "__main__":
    unittest.main()
