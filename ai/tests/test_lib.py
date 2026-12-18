"""Unit tests for dev-tools/ai's deterministic helpers. Run: python -m unittest discover -s tests"""

import json
import os
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import context, review, ship, testmap, tests, workflow  # noqa: E402
from lib.common import AiError  # noqa: E402

MODULES = {
    "tests/acceptance/settings/email.feature": "Feature: Settings | email",
    "tests/acceptance/settings/issue-types.feature": "Feature: Settings | issue types",
    "tests/integration/components/role/card-test.js": "Integration | Component | role/card",
    "tests/unit/services/acl-test.js": "Unit | Service | acl",
}


class PrometheusMappingTest(unittest.TestCase):
    def map(self, *changed):
        return testmap.prometheus_tests(list(changed), MODULES)

    def test_route_files_map_to_their_feature(self):
        for f in ("app/controllers/app/settings/email.js", "app/templates/app/settings/email.hbs",
                  "app/routes/app/settings/email.js"):
            self.assertEqual(self.map(f), (["tests/acceptance/settings/email.feature"], []), f)

    def test_steps_map_to_the_feature_of_the_same_name(self):
        tests, _ = self.map("tests/acceptance/steps/settings/email-steps.js")
        self.assertEqual(tests, ["tests/acceptance/settings/email.feature"])

    def test_component_template_and_class_map_to_the_integration_test(self):
        for f in ("app/components/role/card.js", "app/templates/components/role/card.hbs"):
            self.assertEqual(self.map(f)[0], ["tests/integration/components/role/card-test.js"], f)

    def test_service_maps_to_unit_test(self):
        self.assertEqual(self.map("app/services/acl.js")[0], ["tests/unit/services/acl-test.js"])

    def test_unmappable_files_are_reported(self):
        tests, unmapped = self.map("translations/en-us.json", "app/styles/app.scss")
        self.assertEqual(tests, [])
        self.assertEqual(unmapped, ["translations/en-us.json", "app/styles/app.scss"])

    def test_filter_is_a_case_insensitive_regex_of_escaped_module_names(self):
        flt = testmap.qunit_filter(["tests/acceptance/settings/email.feature",
                                    "tests/integration/components/role/card-test.js"], MODULES)
        self.assertEqual(flt, r"/(Feature: Settings \| email|Integration \| Component \| role\/card)/i")
        self.assertIsNone(testmap.qunit_filter([], MODULES))


class GaiaMappingTest(unittest.TestCase):
    def test_metadata_or_routes_change_makes_backend_catalog_stale(self):
        self.assertTrue(testmap.backend_catalog_stale(["app/metadata/model/Idea.php"]))
        self.assertTrue(testmap.backend_catalog_stale(["core/config/routes.php"]))
        self.assertFalse(testmap.backend_catalog_stale(["app/api/v1/models/Idea.php"]))

    def test_controllers_and_models_map_to_resource_terms(self):
        flt, terms, unmapped = testmap.gaia_api_filter(".", "origin/dev", [
            "app/api/v1/controllers/SettingController.php", "app/metadata/model/Issue.php",
            "tests/libraries/utils/X.php", "core/libs/utils/SmtpSettings.php"])
        self.assertEqual(terms, ["issue", "setting"])
        self.assertEqual(flt, "issue|setting")
        self.assertEqual(unmapped, ["core/libs/utils/SmtpSettings.php"])

    def test_gaia_dev_and_generated_docs_are_covered_by_phpunit_not_the_api_filter(self):
        flt, terms, unmapped = testmap.gaia_api_filter(".", "origin/dev", [
            "tools/gaia-dev/src/Scaffold/ResourceSeed.php", "docs/generated/graph.json"])
        self.assertIsNone(flt)
        self.assertEqual((terms, unmapped), ([], []))

    def test_phpunit_runs_the_whole_suite_without_the_quarantine_group(self):
        self.assertEqual(tests.phpunit_args("/src"), ["--src", "/src", "--exclude-group", "quarantine"])
        self.assertEqual(tests.phpunit_args("/src", 2),
                         ["--src", "/src", "--slot", "2", "--exclude-group", "quarantine"])
        self.assertEqual(tests.SUITES["gaia"], ["api", "phpunit", "diagnostics"])

    def test_phpunit_reports_the_runs_counts_and_skipped_tests_do_not_fail(self):
        out = "OK, but incomplete, skipped, or risky tests!\nTests: 120, Assertions: 300, Skipped: 4."
        with mock.patch.object(tests, "_run_logged", return_value=(0, out, Path("."))) as run:
            r = tests.phpunit("/src")
        cmd = run.call_args.args[1]
        self.assertEqual(cmd[-2:], ["--exclude-group", "quarantine"])
        self.assertNotIn("tests/libraries", " ".join(cmd))
        self.assertEqual((r.suite, r.ran, r.failed_count), ("phpunit", 120, 0))
        self.assertTrue(tests.judge(r, set())[0])

    def test_a_container_that_could_not_be_set_up_is_setup_failed_not_no_summary(self):
        out = "  ✗ setup failed: could not copy /src into p4m-test-gaia-slot3, twice: tar: Cannot mkdir\n"
        with mock.patch.object(tests, "_run_logged", return_value=(1, out, Path("."))), \
                mock.patch.object(tests, "_p4m", return_value=["p4m"]):
            php = tests.phpunit("/src")
            api = tests.api("/src", api_filter="x", prepare=False, slot=3)
        for r, suite in ((php, "phpunit"), (api, "api")):
            self.assertTrue(r.summary.startswith(f"{suite}: setup failed: could not copy"), r.summary)
            self.assertTrue(tests.setup_failed(r.summary))
            self.assertFalse(tests.judge(r, set())[0])

    def test_services_and_tasks_are_covered_by_phpunit_not_the_api_filter(self):
        flt, terms, unmapped = testmap.gaia_api_filter(".", "origin/dev", [
            "core/services/NotificationRelatedEntityResolver.php", "core/tasks/Backfill.php"])
        self.assertEqual((flt, terms, unmapped), (None, [], []))


class FoldTest(unittest.TestCase):
    BODY = ("**Major**\n<details>\n<summary>🧩 Analysis chain</summary>\nscript output\n</details>\n"
            "<!-- cr-marker -->\nThe finding text.\n"
            "<details><summary>🧹 Nitpick comments (1)</summary>keep this nit</details>\n"
            "<details>\n<summary>🤖 Prompt for AI Agents</summary>\nrestated\n</details>")

    def test_folds_boilerplate_and_markers_but_keeps_findings(self):
        out = review.fold(self.BODY)
        self.assertIn("The finding text.", out)
        self.assertIn("keep this nit", out)
        self.assertNotIn("script output", out)
        self.assertNotIn("restated", out)
        self.assertNotIn("cr-marker", out)
        self.assertIn("[folded: 🧩 Analysis chain", out)

    def test_nested_details_fold_inside_a_kept_block(self):
        out = review.fold("<details><summary>ℹ️ Review info</summary>a<details><summary>📥 Commits</summary>"
                          "x</details>b</details>")
        self.assertIn("[folded: 📥 Commits", out)
        self.assertIn("a", out)
        self.assertNotIn(">x<", out)


class OutlineTest(unittest.TestCase):
    def test_php_and_js_declarations_only(self):
        with tempfile.TemporaryDirectory() as d:
            php = Path(d) / "A.php"
            php.write_text("<?php\nclass A extends B\n{\n    public function f($x)\n    {\n"
                           "        if ($x) { return 1; }\n    }\n    protected static function g() {}\n}\n")
            js = Path(d) / "c.js"
            js.write_text("export default class C {\n  @tracked a = 1;\n  @action save() {\n"
                          "    if (x) {\n    }\n  }\n  get dirty() {\n  }\n}\n")
            self.assertEqual(context.outline(php)[1:], ["2: class A extends B", "4: public function f($x)",
                                                        "8: protected static function g() {}"])
            out = context.outline(js)[1:]
            self.assertIn("3: @action save() {", out)
            self.assertIn("7: get dirty() {", out)
            self.assertFalse(any("if (" in l for l in out))

    def test_candidates(self):
        paths, classes, endpoints = context._candidates(
            "Change <code>core/libs/utils/SmtpSettings.php</code> and SettingController via PATCH /api/v1/setting")
        self.assertIn("core/libs/utils/SmtpSettings.php", paths)
        self.assertIn("SettingController", classes)
        self.assertEqual(endpoints, {"setting"})


class WithinCapTest(unittest.TestCase):
    def test_files_named_by_path_come_before_classes_and_endpoints(self):
        found = {"a/Z.php": "endpoint /api/v1/z", "a/B.php": "class B", "z/main.js": "named", "a/aux.js": "named"}
        self.assertEqual([f for f, _ in context.by_relevance(found)], ["a/aux.js", "z/main.js", "a/B.php", "a/Z.php"])

    def test_sections_that_fit_are_kept_in_order(self):
        sections = [("a", ["", "== a"]), ("b", ["", "== b"])]
        self.assertEqual(context.within_cap(sections, cap=4), ["", "== a", "", "== b"])

    def test_sections_over_the_cap_are_named_and_a_later_small_one_still_fits(self):
        sections = [("a", ["x"] * 3), ("big", ["y"] * 5), ("c", ["z"])]
        self.assertEqual(context.within_cap(sections, cap=4),
                         ["x", "x", "x", "z", "", "over the 4-line cap, not outlined: big"])

    def test_the_default_cap_bounds_a_wordy_issue(self):
        out = context.within_cap([(f"f{i}", ["l"] * 10) for i in range(100)])
        self.assertEqual(len(out), context.FILE_LINES + 2)
        self.assertTrue(out[-1].startswith(f"over the {context.FILE_LINES}-line cap, not outlined: f20, f21"))


class JudgeTest(unittest.TestCase):
    def r(self, **kw):
        base = dict(suite="api", summary="api: x", failures=[], rc=0, failed_count=0, ran=5)
        base.update(kw)
        return tests.SuiteResult(**base)

    def test_clean_run_passes(self):
        self.assertTrue(tests.judge(self.r(), set())[0])

    def test_known_failure_explaining_the_exit_code_passes(self):
        self.assertTrue(tests.judge(self.r(failures=["k"], rc=1, failed_count=1), {"k"})[0])

    def test_oom_kill_is_never_a_pass(self):
        self.assertFalse(tests.judge(self.r(suite="ember", rc=137, interrupted=True, failed_count=None, ran=None),
                                     set())[0])
        self.assertFalse(tests.judge(self.r(suite="ember", rc=0, interrupted=True), set())[0])

    def test_ember_exam_prefix_is_stripped_from_failure_names(self):
        out = ("not ok 1 Chrome 120.0 - [12 ms] - Exam Partition 2 - Browser Id 1 - Unit | a: it works\n"
               "not ok 2 Chrome 120.0 - [3 ms] - Exam Partition 1 - Unit | b: it fails\n"
               "not ok 3 Chrome 120.0 - [3 ms] - Unit | c: plain\n# pass 5\n# fail 3\n")
        with mock.patch.object(tests, "_run_logged", return_value=(1, out, Path("x.log"))), \
                mock.patch.object(tests, "_p4m", return_value=["p4m"]):
            r = tests.ember(".")
        self.assertEqual(r.failures, ["Unit | a: it works", "Unit | b: it fails", "Unit | c: plain"])
        self.assertEqual(r.summary, "ember: pass 5, fail 3")

    def test_ember_oom_marker_gives_an_oom_result(self):
        out = "ok 1 a\n\np4m: killed [oom]: out of memory (container limit 6g)\n"
        with mock.patch.object(tests, "_run_logged", return_value=(137, out, Path("x.log"))),                 mock.patch.object(tests, "_p4m", return_value=["p4m"]):
            r = tests.ember(".")
        self.assertTrue(r.interrupted)
        self.assertEqual(r.failures, [])
        self.assertIn("out of memory", r.summary)

    def test_ember_stopped_container_marker_gives_an_interrupted_result(self):
        out = ("ok 1 a\n\np4m: killed [stopped]: the test container was stopped during the run (docker stop, e.g. Talos' "
               "idle sweep). Not a test failure: run it again\n")
        with mock.patch.object(tests, "_run_logged", return_value=(137, out, Path("x.log"))), \
                mock.patch.object(tests, "_p4m", return_value=["p4m"]):
            r = tests.ember(".")
        self.assertTrue(r.interrupted)
        self.assertIn("container was stopped", r.summary)
        self.assertNotIn("out of memory", r.summary)

    def _lint(self, out, code=1):
        with mock.patch.object(tests, "_run_logged", return_value=(code, out, Path("x.log"))), \
                mock.patch.object(tests, "_p4m", return_value=["p4m"]):
            return tests.lint(".")

    def test_lint_clean(self):
        r = self._lint("== lint:js (exit 0)\n== lint:hbs (exit 0)\n", 0)
        self.assertEqual((r.summary, r.failures, r.rc), ("lint: OK", [], 0))
        self.assertTrue(tests.judge(r, set())[0])

    def test_lint_errors_are_named_with_file_and_line(self):
        out = ("== lint:js (exit 1)\n/prometheus/app/a.js\n  12:3  error  'x' is not defined  no-undef\n"
               "== lint:hbs (exit 1)\napp/templates/b.hbs\n  4:1  error  Non-translatable  no-bare-strings\n")
        r = self._lint(out)
        self.assertEqual(r.failures, ["app/a.js:12:3 'x' is not defined (no-undef)",
                                      "app/templates/b.hbs:4:1 Non-translatable (no-bare-strings)"])
        self.assertTrue(r.summary.startswith("lint: 2 errors"))
        self.assertFalse(tests.judge(r, set())[0])

    def test_new_ci_steps_become_failures(self):
        out = ("== test:lint-rules (exit 1)\nTAP version 13\nok 1 - fine\nnot ok 2 - no-bare-strings rejects x\n"
               "== lint:styles (exit 1)\n> p4m@1 lint:styles\n"
               "scripts/style-guards.json: the record is stale: run `npm run lint:styles -- --update` and commit it\n"
               "\nlint:styles: 1 problem(s). See docs/ci/lint.md.\n")
        r = self._lint(out)
        self.assertEqual(r.failures, ["test:lint-rules: no-bare-strings rejects x",
                                      "lint:styles: scripts/style-guards.json: the record is stale: run "
                                      "`npm run lint:styles -- --update` and commit it"])
        self.assertIn("p4m test lint --styles", r.summary)
        self.assertFalse(tests.judge(r, set())[0])

    def test_clean_new_steps_pass(self):
        out = ("== test:lint-rules (exit 0)\nok 1 - fine\n== lint:styles (exit 0)\nlint:styles: ok\n"
               "== test:lint-styles (exit 0)\nok 1 - x\n")
        self.assertEqual(self._lint(out, 0).summary, "lint: OK")

    def test_stale_suppression_prints_the_prune_command(self):
        out = ("== lint:js (exit 1)\nThere are suppressions left that do not occur anymore. "
               "Consider re-running the command with `--prune-suppressions`.\n")
        r = self._lint(out)
        self.assertIn("p4m test lint --prune", r.summary)
        self.assertEqual(len(r.failures), 1)

    def test_stale_template_todo_prints_clean_todo_for_the_file(self):
        out = ("== lint:hbs (exit 1)\napp/templates/b.hbs\n  -:-  error  Todo violation passes "
               "`no-bare-strings` rule. Please run `--clean-todo` to remove this todo from the project.  "
               "invalid-todo-violation-rule\n")
        r = self._lint(out)
        self.assertIn("p4m test lint --clean-todo app/templates/b.hbs", r.summary)
        self.assertIn("recorded todo for no-bare-strings stale", r.summary)
        self.assertNotIn("npx", r.summary.replace("never a host npx", ""))

    def test_lint_crash_without_errors_is_a_failure(self):
        r = self._lint("== lint:js (exit 1)\nnpm ERR! missing script\n")
        self.assertFalse(tests.judge(r, set())[0])

    def test_lint_and_ember_show_the_dev_commit_they_were_merged_with(self):
        merged = "p4m: merged with origin/dev 0123456789 (2 file(s) differ from the checkout)\n"
        r = self._lint(merged + "== lint:js (exit 0)\n", 0)
        self.assertEqual(r.summary, "lint: OK (merged with origin/dev 0123456789)")
        r = self._lint(merged + "== lint:js (exit 1)\n/prometheus/app/a.js\n  1:1  error  bad  no-undef\n")
        self.assertTrue(r.summary.startswith("lint: 1 error (merged with origin/dev 0123456789)\n"))
        out = merged + "# pass 3\n# fail 0\n"
        with mock.patch.object(tests, "_run_logged", return_value=(0, out, Path("x.log"))), \
                mock.patch.object(tests, "_p4m", return_value=["p4m"]):
            self.assertEqual(tests.ember(".").summary, "ember: pass 3, fail 0 (merged with origin/dev 0123456789)")

    def test_a_merge_with_a_stale_dev_says_so(self):
        r = self._lint("p4m: merged with origin/dev 0123456789 [stale: fetch failed] (already in the branch)\n"
                       "== lint:js (exit 0)\n", 0)
        self.assertEqual(r.summary, "lint: OK (merged with origin/dev 0123456789 [stale: fetch failed])")

    def test_an_unmerged_run_says_why(self):
        r = self._lint("p4m: not merged with dev: no origin/dev in x\n== lint:js (exit 0)\n", 0)
        self.assertEqual(r.summary, "lint: OK (not merged with dev: no origin/dev in x)")

    def test_a_conflict_with_dev_is_a_failure_not_a_result(self):
        out = "p4m: conflicts with dev: merge origin/dev into the branch first (app/a.js)\n"
        r = self._lint(out)
        self.assertEqual(r.summary, "lint: conflicts with dev: merge origin/dev into the branch first (app/a.js); "
                                    "not a lint result")
        self.assertFalse(tests.judge(r, set())[0])
        with mock.patch.object(tests, "_run_logged", return_value=(1, out, Path("x.log"))), \
                mock.patch.object(tests, "_p4m", return_value=["p4m"]):
            r = tests.ember(".")
        self.assertTrue(r.summary.startswith("ember: conflicts with dev"))
        self.assertFalse(tests.judge(r, set())[0])

    def test_lint_runs_before_ember(self):
        self.assertEqual(tests.SUITES["prometheus"], ["lint", "ember"])

    def test_unexpected_failure_fails(self):
        ok, unexpected = tests.judge(self.r(failures=["k", "new"], rc=1, failed_count=2), {"k"})
        self.assertFalse(ok)
        self.assertEqual(unexpected, ["new"])

    def test_exit_code_not_explained_by_named_failures_fails(self):
        self.assertFalse(tests.judge(self.r(failures=["k"], rc=1, failed_count=2), {"k"})[0])
        self.assertFalse(tests.judge(self.r(rc=2), set())[0])
        self.assertFalse(tests.judge(self.r(failures=["k"], rc=1, failed_count=None), {"k"})[0])

    def test_run_that_executed_nothing_fails(self):
        self.assertFalse(tests.judge(self.r(ran=0), set())[0])

    def test_phpunit_counts(self):
        self.assertEqual(tests.parse_phpunit_counts("OK (61 tests, 139 assertions)"), (61, 0))
        self.assertEqual(tests.parse_phpunit_counts("Tests: 9, Assertions: 20, Errors: 1, Failures: 2."), (9, 3))
        self.assertEqual(tests.parse_phpunit_counts("no summary (see log)"), (None, None))


class ShipTest(unittest.TestCase):
    SPEC = {"title": "feat(x): y", "files": ["a.php"], "what": "W", "why": "Y", "body": "B",
            "notes": "<p>n</p>"}

    def test_spec_requires_the_core_fields(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "ship.json"
            p.write_text(json.dumps({"title": "t"}))
            with self.assertRaises(AiError):
                ship.load_spec(p)
            p.write_text(json.dumps(self.SPEC))
            self.assertEqual(ship.load_spec(p)["title"], "feat(x): y")

    def test_message_body_and_notes(self):
        self.assertEqual(ship.commit_message(self.SPEC, "agaia-1"), "feat(x): y\n\nB\n\nRefs agaia-1")
        body = ship.pr_body(self.SPEC, "agaia-1", ["RESULT: PASS"])
        for part in ("## What\nW", "## Why\nY", "```\nRESULT: PASS\n```", "## Contract impact\nNone",
                     "Refs agaia-1"):
            self.assertIn(part, body)
        self.assertIn("<pre>RESULT: PASS</pre>", ship.notes_html(self.SPEC, ["RESULT: PASS"]))

    def test_issue_ref(self):
        self.assertEqual(ship.issue_ref("prometheus", 7), "aprom-7")
        self.assertEqual(ship.issue_ref("dev-tools", 7), "adt-7")
        self.assertEqual(ship.issue_ref("hermes", 7), "ah-7")
        self.assertEqual(ship.issue_ref("ares", 7), "aa-7")


class DeferredHandoffTest(unittest.TestCase):
    URL = "https://github.com/projects4me/dev-tools/pull/9"

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        for target in (workflow, ):
            p = mock.patch.object(target, "STATE_DIR", Path(self.dir.name))
            p.start()
            self.addCleanup(p.stop)
        self.calls = []
        for name, val in (("tracker_call", lambda m, **a: self.calls.append((m, a))),
                          ("config", lambda: {"reviewer": "Rev"}), ("log_elapsed", lambda *a, **k: None)):
            p = mock.patch.object(workflow, name, val)
            p.start()
            self.addCleanup(p.stop)

    def methods(self):
        return [(m, a.get("status")) for m, a in self.calls]

    def test_defer_posts_notes_but_keeps_the_issue_with_the_agent(self):
        workflow.pr_hand_off(5, self.URL, "abc", "def", defer="dev-tools")
        self.assertEqual(self.methods(), [("add_comment", None)])
        self.assertEqual(workflow.load_pending_handoff(5),
                         {"repo": "dev-tools", "pr": self.URL, "issue": 5})

    def test_plain_hand_off_sets_in_review_and_leaves_no_record(self):
        workflow.pr_hand_off(5, self.URL, "abc", "def")
        self.assertEqual(self.methods(), [("add_comment", None), ("update_issue", "in_review")])
        self.assertEqual(self.calls[1][1]["assignee"], "Rev")
        self.assertIsNone(workflow.load_pending_handoff(5))

    def test_handoff_command_finishes_and_clears_the_record(self):
        workflow.pr_hand_off(5, self.URL, "abc", "def", defer="dev-tools")
        self.calls.clear()
        workflow.cmd_handoff(mock.Mock(issue=5))
        self.assertEqual(self.methods(), [("update_issue", "in_review")])
        self.assertIsNone(workflow.load_pending_handoff(5))


if __name__ == "__main__":
    unittest.main()


class ApiModesTest(unittest.TestCase):
    def checkout(self, with_search):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        catalog = Path(d.name, tests.SEARCH_CATALOG)
        catalog.parent.mkdir(parents=True)
        if with_search:
            catalog.write_text("{}", encoding="utf-8")
        return d.name

    def test_search_runs_last_where_the_checkout_has_it(self):
        self.assertEqual(tests.api_modes(self.checkout(True)), (["backend", "acl", "client", "search"], None))

    def test_search_is_skipped_with_a_note_on_an_older_checkout(self):
        modes, note = tests.api_modes(self.checkout(False))
        self.assertEqual(modes, ["backend", "acl", "client"])
        self.assertIn("search: skipped", note)

    def test_a_filter_not_naming_search_leaves_search_out_without_a_note(self):
        self.assertEqual(tests.api_modes(self.checkout(True), "/issue/i"), (["backend", "acl", "client"], None))
        self.assertEqual(tests.api_modes(self.checkout(True), "search")[0][-1], "search")

    def test_summaries_are_named_by_mode(self):
        lines = tests.api_summary_lines(["backend", "search"], [("5", "0", "1"), ("3", "2", "0")])
        self.assertEqual(lines, ["api backend: 5 passed, 0 failed, 1 skipped",
                                 "api search: 3 passed, 2 failed, 0 skipped"])

    def test_summaries_fall_back_to_run_numbers(self):
        self.assertEqual(tests.api_summary_lines(["backend", "search"], [("5", "0", "0")]),
                         ["api run 1: 5 passed, 0 failed, 0 skipped"])


class BadFilterTest(unittest.TestCase):
    def test_converted_windows_path_is_rejected(self):
        from lib import tests
        self.assertTrue(tests.bad_filter("C:/Program Files/Git/idea/i"))
        self.assertTrue(tests.bad_filter("c:\\x"))

    def test_plain_and_regex_filters_pass(self):
        from lib import tests
        self.assertIsNone(tests.bad_filter("/idea/i"))
        self.assertIsNone(tests.bad_filter("idea"))


class StaleResultTest(unittest.TestCase):
    def test_changed_since_compares_with_the_current_tree(self):
        from unittest import mock
        from lib import results
        with mock.patch.object(results, "tree_fingerprint", return_value="now"):
            self.assertTrue(results.changed_since("gaia", "before"))
            self.assertFalse(results.changed_since("gaia", "now"))
            self.assertFalse(results.changed_since("gaia", None))

    def test_stale_run_is_not_shippable(self):
        from unittest import mock
        from lib import results
        with tempfile.TemporaryDirectory() as d, mock.patch.object(results, "STATE_DIR", Path(d)):
            results.record("gaia", True, True, ["x"], "before", stale=True)
            last = results.last("gaia")
            self.assertFalse(last["ok"])
            self.assertTrue(last["stale"])
            self.assertEqual(last["fingerprint"], "before")
            with mock.patch.object(ship.results, "last", return_value=last):
                with self.assertRaises(AiError):
                    ship.test_gate("gaia")

    def test_fresh_run_keeps_its_verdict(self):
        from unittest import mock
        from lib import results
        with tempfile.TemporaryDirectory() as d, mock.patch.object(results, "STATE_DIR", Path(d)):
            results.record("gaia", True, True, ["x"], "same")
            self.assertTrue(results.last("gaia")["ok"])
            self.assertFalse(results.last("gaia")["stale"])


class TerminateAsInterruptTest(unittest.TestCase):
    def test_handlers_are_restored_after_the_block(self):
        import signal
        before = signal.getsignal(signal.SIGTERM)
        with tests.terminate_as_interrupt():
            self.assertIsNot(signal.getsignal(signal.SIGTERM), before)
        self.assertIs(signal.getsignal(signal.SIGTERM), before)

    def test_handlers_are_restored_when_the_run_raises(self):
        import signal
        before = signal.getsignal(signal.SIGTERM)
        with self.assertRaises(RuntimeError):
            with tests.terminate_as_interrupt():
                raise RuntimeError
        self.assertIs(signal.getsignal(signal.SIGTERM), before)


class BaselineContainerTest(unittest.TestCase):
    """A baseline run's container is removed, also when an earlier run was killed before its cleanup."""

    def _require(self, have, suites):
        from unittest import mock
        from lib import baseline
        with tempfile.TemporaryDirectory() as d, mock.patch.object(baseline, "BASELINE_DIR", Path(d)), \
                mock.patch("lib.common.STATE_DIR", Path(d)), \
                mock.patch.object(baseline, "load", return_value=have), \
                mock.patch.object(baseline, "run") as run, mock.patch.object(baseline, "say"):
            (Path(d) / "gaia").mkdir()
            baseline.require("gaia", "abc", suites, runner=None)
            return [c.args[0] for c in run.call_args_list], Path(d) / "gaia"

    def test_leftover_container_is_removed_when_the_baseline_is_complete(self):
        calls, src = self._require({"api": []}, ["api"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][-4:], ["test", "clean", "--src", str(src)])


class CheckoutStateTest(unittest.TestCase):
    """Parallel Talos runs (one workspace per issue) keep their own test logs and results; the ship gate reads
    its own checkout's."""

    def setUp(self):
        from lib import common, results
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        state = Path(self.dir.name)
        for patch in (mock.patch.object(common, "STATE_DIR", state), mock.patch.object(results, "STATE_DIR", state),
                      mock.patch.object(tests, "STATE_DIR", state)):
            patch.start()
            self.addCleanup(patch.stop)

    def in_run(self, issue):
        return mock.patch.dict("os.environ", {"P4M_WORKSPACE": str(Path(self.dir.name) / f"issue-{issue}")})

    def outside_runs(self):
        env = mock.patch.dict("os.environ")
        env.start()
        self.addCleanup(env.stop)
        import os
        os.environ.pop("P4M_WORKSPACE", None)

    def test_runs_from_two_checkouts_record_separate_results(self):
        from lib import results
        with self.in_run(1):
            results.record("prometheus", True, True, ["one"], "tree-1")
        with self.in_run(2):
            results.record("prometheus", False, True, ["two"], "tree-2")
        with self.in_run(1):
            self.assertEqual(results.last("prometheus")["lines"], ["one"])
        with self.in_run(2):
            self.assertEqual(results.last("prometheus")["lines"], ["two"])
        self.outside_runs()
        self.assertIsNone(results.last("prometheus"))

    def test_ship_gate_reads_its_own_checkouts_result(self):
        from lib import results
        with self.in_run(1):
            results.record("prometheus", True, True, ["RESULT: PASS"], "tree-1")
        with self.in_run(2):
            results.record("prometheus", False, True, ["RESULT: FAIL"], "tree-2")
        with mock.patch.object(results, "tree_fingerprint", return_value="tree-1"), self.in_run(1):
            self.assertEqual(ship.test_gate("prometheus"), ["RESULT: PASS"])
        with mock.patch.object(results, "tree_fingerprint", return_value="tree-2"), self.in_run(2):
            with self.assertRaises(AiError):
                ship.test_gate("prometheus")

    def test_runs_from_two_checkouts_write_separate_logs(self):
        logs = []
        for issue in (1, 2):
            with self.in_run(issue):
                _, _, log = tests._run_logged("prometheus-ember", [sys.executable, "-c", f"print({issue})"])
                logs.append(log)
        self.assertEqual([l.name for l in logs], ["test-prometheus-ember-issue-1.log",
                                                  "test-prometheus-ember-issue-2.log"])
        self.assertEqual([l.read_text(encoding="utf-8").strip() for l in logs], ["1", "2"])

    def test_outside_a_talos_run_the_names_are_unchanged(self):
        from lib import results
        self.outside_runs()
        results.record("gaia", True, True, ["x"], "tree")
        self.assertTrue((Path(self.dir.name) / "test-last-gaia.json").exists())

    def test_baseline_runs_one_at_a_time(self):
        from lib import baseline
        with mock.patch("lib.common.STATE_DIR", Path(self.dir.name)), \
                mock.patch.object(baseline, "_require", return_value={"ember": []}) as inner:
            lock = Path(self.dir.name) / "baseline-prometheus.lock"
            inner.side_effect = lambda *a: self.assertTrue(lock.exists()) or {"ember": []}
            self.assertEqual(baseline.require("prometheus", "abc", ["ember"], runner=None), {"ember": []})
            inner.assert_called_once_with("prometheus", "abc", ["ember"], None)

    def test_baseline_lock_timeout_reads_the_other_runs_result(self):
        from lib import baseline
        from lib.common import AiError
        with mock.patch.object(baseline, "state_locked", side_effect=AiError("held")), \
                mock.patch.object(baseline, "load", return_value={"ember": ["x"]}):
            self.assertEqual(baseline.require("prometheus", "abc", ["ember"], runner=None), {"ember": ["x"]})
        with mock.patch.object(baseline, "state_locked", side_effect=AiError("held")), \
                mock.patch.object(baseline, "load", return_value={}):
            with self.assertRaises(AiError):
                baseline.require("prometheus", "abc", ["ember"], runner=None)


class BaselineSchemaTest(unittest.TestCase):
    def test_entries_recorded_before_the_checkout_schema_are_discarded(self):
        import json
        from lib import baseline
        with tempfile.TemporaryDirectory() as d, mock.patch.object(baseline, "STATE_DIR", Path(d)):
            old = Path(d) / "baseline-gaia.json"
            old.write_text(json.dumps({"sha": "abc", "suites": {"api": ["x"]}}), encoding="utf-8")
            self.assertEqual(baseline.load("gaia", "abc"), {})
            baseline.save("gaia", "abc", "models", ["y"])
            self.assertEqual(baseline.load("gaia", "abc"), {"models": ["y"]})


class BaselineCacheTest(unittest.TestCase):
    """Baselines are kept per base commit, so parallel runs on different merge-bases don't evict each other."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        from lib import baseline
        self.baseline = baseline
        patcher = mock.patch.object(baseline, "STATE_DIR", Path(self.dir.name))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_second_commit_keeps_the_first(self):
        self.baseline.save("prometheus", "aaa", "ember", ["x"])
        self.baseline.save("prometheus", "bbb", "ember", ["y"])
        self.assertEqual(self.baseline.load("prometheus", "aaa"), {"ember": ["x"]})
        self.assertEqual(self.baseline.load("prometheus", "bbb"), {"ember": ["y"]})

    def test_a_commit_keeps_its_other_suites(self):
        self.baseline.save("gaia", "aaa", "models", ["x"])
        self.baseline.save("gaia", "aaa", "api", ["y"])
        self.assertEqual(self.baseline.load("gaia", "aaa"), {"models": ["x"], "api": ["y"]})

    def test_the_oldest_commits_are_pruned_beyond_the_limit(self):
        shas = [f"sha{i}" for i in range(self.baseline.KEEP_COMMITS + 2)]
        for sha in shas:
            self.baseline.save("prometheus", sha, "ember", [])
        self.assertEqual(self.baseline.load("prometheus", shas[0]), {})
        self.assertEqual(self.baseline.load("prometheus", shas[1]), {})
        for sha in shas[2:]:
            self.assertEqual(self.baseline.load("prometheus", sha), {"ember": []})

    def test_saving_again_makes_a_commit_the_newest(self):
        limit = self.baseline.KEEP_COMMITS
        for i in range(limit):
            self.baseline.save("prometheus", f"sha{i}", "ember", [])
        self.baseline.save("prometheus", "sha0", "ember", ["x"])
        self.baseline.save("prometheus", "new", "ember", [])
        self.assertEqual(self.baseline.load("prometheus", "sha0"), {"ember": ["x"]})
        self.assertEqual(self.baseline.load("prometheus", "sha1"), {})

    def test_the_single_commit_file_still_loads_and_is_kept(self):
        old = Path(self.dir.name) / "baseline-prometheus.json"
        old.write_text(json.dumps({"sha": "aaa", "schema": "checkout", "suites": {"ember": ["x"]}}), encoding="utf-8")
        self.assertEqual(self.baseline.load("prometheus", "aaa"), {"ember": ["x"]})
        self.assertEqual(self.baseline.load("prometheus", "bbb"), {})
        self.baseline.save("prometheus", "bbb", "ember", [])
        self.assertEqual(self.baseline.load("prometheus", "aaa"), {"ember": ["x"]})
        self.assertEqual(self.baseline.load("prometheus", "bbb"), {"ember": []})

    def test_an_unreadable_file_is_an_empty_baseline(self):
        (Path(self.dir.name) / "baseline-prometheus.json").write_text("{not json", encoding="utf-8")
        self.assertEqual(self.baseline.load("prometheus", "aaa"), {})
        self.baseline.save("prometheus", "aaa", "ember", [])
        self.assertEqual(self.baseline.load("prometheus", "aaa"), {"ember": []})

    def test_a_file_of_another_shape_is_an_empty_baseline(self):
        path = Path(self.dir.name) / "baseline-prometheus.json"
        for data in ({"schema": "checkout", "commits": []}, {"schema": "checkout", "commits": None},
                     {"schema": "checkout", "commits": {"aaa": []}}, {"schema": "checkout", "sha": "aaa", "suites": None},
                     ["not", "a", "dict"]):
            path.write_text(json.dumps(data), encoding="utf-8")
            self.assertEqual(self.baseline.load("prometheus", "aaa"), {}, data)
            self.baseline.save("prometheus", "aaa", "ember", [])
            self.assertEqual(self.baseline.load("prometheus", "aaa"), {"ember": []}, data)

    def test_a_replace_refused_while_another_run_reads_is_retried(self):
        real = os.replace
        calls = []

        def refuse_once(src, dst):
            calls.append(src)
            if len(calls) == 1:
                raise PermissionError("in use")
            real(src, dst)

        with mock.patch.object(self.baseline.os, "replace", side_effect=refuse_once), \
                mock.patch.object(self.baseline.time, "sleep"):
            self.baseline.save("prometheus", "aaa", "ember", ["x"])
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.baseline.load("prometheus", "aaa"), {"ember": ["x"]})

    def test_a_replace_that_keeps_failing_is_a_clear_error_and_leaves_no_temporary_file(self):
        from lib.common import AiError
        with mock.patch.object(self.baseline.os, "replace", side_effect=PermissionError("in use")), \
                mock.patch.object(self.baseline.time, "sleep"):
            with self.assertRaises(AiError):
                self.baseline.save("prometheus", "aaa", "ember", [])
        self.assertEqual(list(Path(self.dir.name).iterdir()), [])

    def test_forget_drops_only_that_commit(self):
        self.baseline.save("prometheus", "aaa", "ember", ["x"])
        self.baseline.save("prometheus", "bbb", "ember", ["y"])
        with mock.patch.object(self.baseline, "state_locked") as locked:
            self.baseline.forget("prometheus", "aaa")
        locked.assert_called_once()
        self.assertEqual(self.baseline.load("prometheus", "aaa"), {})
        self.assertEqual(self.baseline.load("prometheus", "bbb"), {"ember": ["y"]})


class RunWorkspaceSrcTest(unittest.TestCase):
    """In a Talos workspace (P4M_WORKSPACE) the suites run against the worktree, not the main checkout."""

    def test_ai_test_passes_the_worktree_as_src(self):
        import os
        from argparse import Namespace
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            ws = Path(d).resolve()
            (ws / "gaia" / "tests" / "unit").mkdir(parents=True)
            seen = {}

            def record(args, repo, src, targets, full, suites):
                seen.update(src=src, full=full, suites=suites)
                return 0

            args = Namespace(repo="gaia", explain=None, case=None, changed=False, filter=None, suite=None)
            with mock.patch.dict(os.environ, {"P4M_WORKSPACE": str(ws)}), \
                    mock.patch.object(tests, "_run_and_record", record), \
                    mock.patch.object(tests, "require_matching_workspace"), \
                    mock.patch.object(tests, "announce_checkout"):
                tests.cmd_test(args)
            self.assertEqual(Path(seen["src"]), ws / "gaia")
            with mock.patch.object(tests, "_run_logged", return_value=(0, "OK (1 test)", Path(d))) as logged:
                tests.phpunit(seen["src"])
            cmd = logged.call_args.args[1]
            self.assertEqual(cmd[cmd.index("--src") + 1], str(ws / "gaia"))


class SuiteOptionTest(unittest.TestCase):
    """`ai test <repo> --suite <name>` runs only that suite, and it never counts as a full run."""

    def _cmd(self, repo, suite, changed=False, filter=None):
        from argparse import Namespace
        from unittest import mock
        seen, out = {}, []

        def record(args, repo, src, targets, full, suites):
            seen.update(full=full, suites=suites)
            return 0

        args = Namespace(repo=repo, explain=None, case=None, changed=changed, filter=filter, suite=suite)
        with mock.patch.object(tests, "_run_and_record", record), \
                mock.patch.object(tests, "require_matching_workspace"), \
                mock.patch.object(tests, "announce_checkout"), \
                mock.patch.object(tests, "say", out.append):
            rc = tests.cmd_test(args)
        return rc, seen, out

    def test_one_suite_is_a_partial_run(self):
        rc, seen, _ = self._cmd("prometheus", "lint")
        self.assertEqual((rc, seen["suites"], seen["full"]), (0, ["lint"], False))
        rc, seen, _ = self._cmd("prometheus", None)
        self.assertEqual((seen["suites"], seen["full"]), (["lint", "ember"], True))

    def test_a_suite_the_repo_does_not_have_is_refused(self):
        rc, seen, out = self._cmd("hermes", "lint")
        self.assertEqual((rc, seen), (2, {}))
        self.assertIn("has no suite 'lint'", out[0])

    def test_the_only_suite_of_a_repo_is_still_a_partial_run(self):
        rc, seen, _ = self._cmd("hermes", "hermes")
        self.assertEqual((rc, seen["suites"], seen["full"]), (0, ["hermes"], False))

    def test_suite_does_not_combine_with_changed_or_filter(self):
        for kwargs in ({"changed": True}, {"filter": "Avatar"}):
            with self.subTest(**kwargs):
                rc, seen, out = self._cmd("prometheus", "lint", **kwargs)
                self.assertEqual((rc, seen), (2, {}))
                self.assertIn("does not combine", out[0])


class FixtureDriftTest(unittest.TestCase):
    def _run(self, harness_writes):
        from types import SimpleNamespace
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            fixture = Path(d) / tests.FIXTURE
            fixture.parent.mkdir(parents=True)
            fixture.write_text("committed", encoding="utf-8")

            def run_suite(repo, suite, src, targets=None, slot=None):
                if suite == "api":
                    fixture.write_text(harness_writes, encoding="utf-8")
                return tests.SuiteResult(suite, "OK (1 test)", [], Path(d), 0, 0, 1)

            out = []
            with mock.patch.object(tests, "run_suite", run_suite), \
                    mock.patch.object(tests, "say", out.append), \
                    mock.patch.object(tests.results, "tree_fingerprint", return_value="t"), \
                    mock.patch.object(tests.results, "changed_since", return_value=False), \
                    mock.patch.object(tests.results, "record"), \
                    mock.patch.object(tests, "git", return_value=""), \
                    mock.patch.object(tests, "known_failures", return_value=set()):
                rc = tests._run_and_record(SimpleNamespace(no_baseline=True, filter=None), "gaia", d, {}, True,
                                           tests.SUITES["gaia"])
            return rc, "\n".join(out), fixture.read_text(encoding="utf-8")

    def test_api_runs_before_tests_tools(self):
        self.assertEqual(tests.SUITES["gaia"][0], "api")

    def test_harness_rewrite_that_differs_fails_and_restores_the_file(self):
        rc, out, content = self._run("rewritten")
        self.assertEqual(rc, 1)
        self.assertIn(tests.FIXTURE_DRIFT, out)
        self.assertEqual(content, "committed")

    def test_matching_harness_output_passes(self):
        rc, _, _ = self._run("committed")
        self.assertEqual(rc, 0)


class DiagnosticsSuiteTest(unittest.TestCase):
    """`ai test gaia`'s diagnostics suite: Gaia CI's PHP diagnostics gate, read from deprecations-report.php."""

    REPORT = ("# PHP deprecations and warnings\n\n7 entries: 3 in Gaia code, 4 in vendor.\n\n## Gaia code\n\n"
              "### Deprecated x2: Implicitly marking parameter $a as nullable is deprecated\n\n"
              "Example: `PHP Deprecated:  Implicitly ...`\n\n| Location | Count |\n|---|---|\n"
              "| /var/www/html/app/A.php:12 | 1 |\n| ./app/A.php:12 | 1 |\n| /var/www/html/app/B.php:3 | 1 |\n\n"
              "### Warning x1: Undefined array key \"x\"\n\nExample: `x`\n\n| Location | Count |\n|---|---|\n"
              "| /var/www/html/app/C.php:40 | 1 |\n\n## Vendor\n\n### Deprecated x4: old\n\nExample: `y`\n\n"
              "| Location | Count |\n|---|---|\n| /var/www/html/vendor/v/V.php:1 | 4 |\n\n"
              "3 PHP deprecations or warnings in Gaia code: the gate fails.\n")
    CLEAN = ("# PHP deprecations and warnings\n\n4 entries: 0 in Gaia code, 4 in vendor.\n\n## Gaia code\n\nNone.\n\n"
             "## Vendor\n\n### Deprecated x4: old\n\n| Location | Count |\n|---|---|\n"
             "| /var/www/html/vendor/V.php:1 | 4 |\n")

    def _run(self, out, code):
        with mock.patch.object(tests, "_run_logged", return_value=(code, out, Path("x.log"))) as run, \
                mock.patch.object(tests, "_p4m", side_effect=lambda *a: ["p4m", *a]):
            r = tests.diagnostics("/src", slot=2)
        return r, run

    def test_entries_in_gaia_code_fail_and_are_named_by_location(self):
        r, run = self._run(self.REPORT, 1)
        self.assertEqual(r.failures, [
            "app/A.php:12 Deprecated: Implicitly marking parameter $a as nullable is deprecated",
            "app/B.php:3 Deprecated: Implicitly marking parameter $a as nullable is deprecated",
            'app/C.php:40 Warning: Undefined array key "x"'])
        self.assertTrue(r.summary.startswith("diagnostics: 3 PHP deprecation(s) or warning(s) in Gaia code"))
        self.assertIn(tests.DIAGNOSTICS_DOC, r.summary)
        self.assertFalse(tests.judge(r, set())[0])
        cmd = run.call_args[0][1]
        self.assertEqual((cmd[:4], cmd[-2:]), (["p4m", "test", "diagnostics", "--src"], ["--slot", "2"]))

    def test_vendor_entries_alone_pass(self):
        r, _ = self._run(self.CLEAN, 0)
        self.assertEqual((r.failures, r.rc), ([], 0))
        self.assertIn("4 in vendor, not gated", r.summary)
        self.assertTrue(tests.judge(r, set())[0])

    def test_a_report_that_did_not_run_is_a_failure(self):
        r, _ = self._run("php: not found\n", 127)
        self.assertTrue(r.summary.startswith("no summary"))
        self.assertFalse(tests.judge(r, set())[0])

    def test_a_missing_log_fails_and_says_to_run_the_whole_suite(self):
        r, _ = self._run("wrote 0 entries to logs/php-lint.log\nCannot read logs/php-diagnostics.log\n", 1)
        self.assertEqual(r.summary, "diagnostics: logs/php-diagnostics.log is missing: the api and phpunit runs write "
                                    "it; run the whole `ai test gaia`")
        self.assertFalse(tests.judge(r, set())[0])

    def test_it_runs_after_api_and_phpunit_and_is_never_baselined(self):
        self.assertEqual(tests.SUITES["gaia"], ["api", "phpunit", "diagnostics"])
        self.assertIn("diagnostics", tests.GATE_SUITES)
        self.assertIsNone(tests.branch_rerun_targets("gaia", "diagnostics", ["app/A.php:12 x"]))
        self.assertIsNone(tests.recheck_filter("gaia", "diagnostics", ["app/A.php:12 x"]))

    # deprecations-report.php's output, recorded from a real `p4m test diagnostics` run (2026-12-13) on a checkout
    # with an implicitly nullable parameter: the contract the parser reads (the pattern masks digits, pNm; the example
    # keeps them)
    RECORDED = (
        "# PHP deprecations and warnings\n\n2 entries: 2 in Gaia code, 0 in vendor.\n\n## Gaia code\n\n"
        "### Deprecated x2: Gaia\\MVC\\REST\\Controllers\\pNmDiagProbe(): Implicitly marking parameter $X as nullable "
        "is deprecated, the explicit nullable type must be used instead\n\n"
        "Example: `Gaia\\MVC\\REST\\Controllers\\p4mDiagProbe(): Implicitly marking parameter $a as nullable is "
        "deprecated, the explicit nullable type must be used instead`\n\n| Location | Count |\n|---|---|\n"
        "| ./app/api/v1/controllers/ActivityController.php:23 | 1 |\n"
        "| /var/www/html/app/api/v1/controllers/ActivityController.php:23 | 1 |\n\n\n## Vendor\n\nNone.\n"
        "2 PHP deprecations or warnings in Gaia code: the gate fails.\n")

    def test_the_recorded_real_report_names_its_one_location(self):
        r, _ = self._run(self.RECORDED, 1)
        self.assertEqual(r.failures, ["app/api/v1/controllers/ActivityController.php:23 Deprecated: "
                                      "Gaia\\MVC\\REST\\Controllers\\pNmDiagProbe(): Implicitly marking parameter $X "
                                      "as nullable is deprecated, the explicit nullable type must be used instead"])
        self.assertFalse(tests.judge(r, set())[0])


class TestSlotAndTimerLock(unittest.TestCase):
    def test_slot_comes_from_the_flag_then_from_talos(self):
        from unittest import mock
        from lib import tests as ai_tests
        args = type("A", (), {"slot": None})()
        with mock.patch.dict("os.environ", {"P4M_TEST_SLOT": "2"}):
            self.assertEqual(ai_tests.slot_of(args), 2)
            args.slot = 1
            self.assertEqual(ai_tests.slot_of(args), 1)
        with mock.patch.dict("os.environ", {}, clear=True):
            args.slot = None
            self.assertIsNone(ai_tests.slot_of(args))

    def test_timers_survive_concurrent_starts(self):
        import tempfile
        import threading
        from pathlib import Path
        from unittest import mock
        from lib import common
        with mock.patch.object(common, "STATE_DIR", Path(tempfile.mkdtemp())):
            threads = [threading.Thread(target=common.start_timer, args=(n, "gaia")) for n in range(1, 9)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(sorted(common.load_timers()), [str(n) for n in range(1, 9)])
