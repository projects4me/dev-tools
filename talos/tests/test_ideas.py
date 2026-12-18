"""Ideas agents (Agent Nestor): event policy, plans, the streamed run, a conversation turn, approval and the worker,
with an in-memory idea client (sim Gaia's contract), a fake launcher and a fake tracker."""

import json
import os
import re
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import agent_spec, db, engines, runs as run_log  # noqa: E402
from lib.ideas import consolidation  # noqa: E402
from lib.ideas import memory as agent_memory  # noqa: E402
from lib.ideas import browser, page, plan, policy, replay, screens, setup, state, stream, styles  # noqa: E402
from lib.config import TalosError  # noqa: E402
from lib.tracker import LinkRefused  # noqa: E402
from lib.ideas.approval import Approval  # noqa: E402
from lib.ideas.images import Images  # noqa: E402
from lib.ideas.context import HISTORY, fresh_context, history_since, plan_line  # noqa: E402
from lib.ideas.conversation import Conversation  # noqa: E402
from lib.ideas.css import MAX_CSS, clean_css  # noqa: E402
from lib.ideas.sanitize import SCREEN, clean_html, clean_screen  # noqa: E402
from lib.ideas.worker import IdeaWorker  # noqa: E402
from lib.registry import Agent  # noqa: E402
from lib.simbus import parse_sse  # noqa: E402

AGENT_ID, OWNER = "nestor-id", "1"
PROJECTS = {"A Gaia": "agaia", "A Prometheus": "aprom"}


def make_agent(**overrides):
    fields = dict(
        name="nestor", display_name="Agent Nestor", role="planning", gaia_env="x.env",
        projects={"A Gaia": "gaia", "A Prometheus": "prometheus"}, accept_from=[OWNER], handoff_to=OWNER,
        milestones=[], actions={}, statuses={}, model_default="opus", model_escalate="opus", model_by_complexity={},
        permission_mode="dontAsk", allowed_tools=["Read", "Edit(dev-tools/talos/state/nestor/map.md)"],
        max_iterations=10, role_prompt="role", reviewer_name="Hammad Hassan", max_turns=40, kind="ideas",
        events=list(policy.EVENTS), builtin_tools="Read,Grep,Glob,Bash,Edit", denied_tools=["Write", "Bash(git:*)"])
    fields.update(overrides)
    return Agent(**fields)


def issue(key, project="A Gaia", depends=(), **kw):
    return {"key": key, "project": project, "subject": f"Do {key}", "description": f"<p>{key}</p>",
            "complexity": "simple", "dependsOn": list(depends), "estimatedFiles": 3, "estimateHours": 2, **kw}


def block(*issues, summary="Build it"):
    return "```nestor-plan\n" + json.dumps({"summary": summary, "issues": list(issues)}) + "\n```"


def env(name, actor=OWNER, changes=None, idea=7, resource_id="1", project=f"user:{AGENT_ID}"):
    return {"eventName": name, "projectId": project, "actorId": actor, "changes": changes or {},
            "meta": {"ideaId": idea}, "resource": {"type": "x", "id": resource_id}}


class TempDb(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.patch = mock.patch.object(db, "DB_FILE", self.tmp / "talos.db")
        self.patch.start()

    def tearDown(self):
        self.patch.stop()


# -- pure parts ---------------------------------------------------------------------------------------------

class PolicyTest(unittest.TestCase):
    def setUp(self):
        self.agent = make_agent()

    def job(self, envelope):
        return policy.job_for(envelope, self.agent, AGENT_ID)

    def test_jobs(self):
        self.assertEqual(self.job(env(policy.MESSAGE, changes={"role": "user"})), ("turn", 7))
        self.assertEqual(self.job(env(policy.PLAN_STATUS, changes={"status": "approved"}, resource_id="12")),
                         ("approve", 7, 12))
        self.assertEqual(self.job(env(policy.UPDATED, changes={"agent_state": "stopping"})), ("stop", 7))

    def test_ignored(self):
        self.assertIsNone(self.job(env(policy.MESSAGE, changes={"role": "agent"})))         # its own reply
        self.assertIsNone(self.job(env(policy.MESSAGE, actor=AGENT_ID, changes={"role": "user"})))
        self.assertIsNone(self.job(env(policy.MESSAGE, actor="99", changes={"role": "user"})))  # not allowed
        self.assertIsNone(self.job(env(policy.MESSAGE, changes={"role": "user"}, project="user:someone")))
        self.assertIsNone(self.job(env(policy.PLAN_STATUS, changes={"status": "created"})))

    def test_intents_are_user_scoped(self):
        self.assertEqual(policy.intents(self.agent, AGENT_ID)[0],
                         {"projectId": f"user:{AGENT_ID}", "eventName": policy.EVENTS[0]})

    def test_unanswered(self):
        msgs = [{"id": 1, "role": "user"}, {"id": 2, "role": "agent"}, {"id": 3, "role": "user"},
                {"id": 4, "role": "system"}, {"id": 5, "role": "user"}]
        self.assertEqual([m["id"] for m in policy.unanswered(msgs, 0)], [3, 5])     # no state: after the last reply
        self.assertEqual([m["id"] for m in policy.unanswered(msgs, 3)], [5])        # sent during a turn still counts

    def test_unanswered_goes_by_order_not_by_id(self):
        msgs = [{"id": "f1", "role": "user"}, {"id": "a2", "role": "agent"}, {"id": "c3", "role": "user"},
                {"id": "b4", "role": "system"}, {"id": "05", "role": "user"}]         # GUIDs: no order of their own
        self.assertEqual([m["id"] for m in policy.unanswered(msgs, None)], ["c3", "05"])
        self.assertEqual([m["id"] for m in policy.unanswered(msgs, "c3")], ["05"])
        self.assertEqual([m["id"] for m in policy.unanswered(msgs, "gone")], ["c3", "05"])

    def test_sse(self):
        lines = ["event: ready\n", 'data: {"accepted": []}\n', "\n", ": keepalive\n", "\n",
                 "event: domain:event\n", 'data: {"eventName": "x"}\n', "\n"]
        self.assertEqual(list(parse_sse(lines)), [("ready", '{"accepted": []}'), ("domain:event", '{"eventName": "x"}')])


class PlanTest(unittest.TestCase):
    def test_extract_takes_the_last_block_and_leaves_the_prose(self):
        text, raw = plan.extract("Here is v1\n" + block(issue("a")) + "\nand v2\n" + block(issue("b")))
        self.assertEqual(json.loads(raw)["issues"][0]["key"], "b")
        self.assertIn("Here is v1", text)
        self.assertEqual(plan.extract("no plan here"), ("no plan here", None))

    def test_parse_normalises_and_reports_every_problem(self):
        p = plan.parse(json.dumps({"summary": "s", "issues": [issue("api", project="agaia"),
                                                             issue("ui", project="A Prometheus", depends=["api", "adt-4061"])]}),
                       PROJECTS)
        self.assertEqual([(i["project"], i["projectCode"], i["type"], i["priority"]) for i in p["issues"]],
                         [("A Gaia", "agaia", "Task", "medium"), ("A Prometheus", "aprom", "Task", "medium")])
        bad = {"summary": "", "issues": [issue("Bad Key"), issue("x", project="A Nowhere", complexity="huge"),
                                         issue("y", depends=["missing"]), issue("y")]}
        with self.assertRaises(ValueError) as e:
            plan.parse(json.dumps(bad), PROJECTS)
        for part in ("summary", "key", "project", "complexity", "missing", "used twice"):
            self.assertIn(part, str(e.exception))

    def test_decisions_are_optional_and_limited(self):
        def parse(**extra):
            return plan.parse(json.dumps({"summary": "s", "issues": [issue("a")], **extra}), PROJECTS)
        self.assertEqual(parse()["decisions"], [])                               # an old plan still loads
        self.assertEqual(parse(decisions=["  Tablets  keep desktop "])["decisions"], ["Tablets keep desktop"])
        self.assertEqual(len(parse(decisions=["d"] * 8)["decisions"]), 8)
        for bad in (["d"] * 9, ["x" * 301], "text", [5], [" "]):
            with self.assertRaises(ValueError) as e:
                parse(decisions=bad)
            self.assertIn("decisions", str(e.exception))

    def test_estimated_files(self):
        def parse(**kw):
            return plan.parse(json.dumps({"summary": "s", "issues": [issue("a", **kw)]}), PROJECTS)["issues"][0]
        self.assertEqual(parse(estimatedFiles=7)["estimatedFiles"], 7)
        got = parse(estimatedFiles=12, sizeReason="  one  migration ")
        self.assertEqual((got["estimatedFiles"], got["sizeReason"]), (12, "one migration"))
        self.assertEqual(parse(estimatedFiles=15, sizeReason="x")["estimatedFiles"], 15)
        self.assertEqual(parse(estimatedFiles=10)["sizeReason"], "")
        for bad in ("3", 3.5, 0, -1, True):
            with self.assertRaisesRegex(ValueError, "estimatedFiles"):
                parse(estimatedFiles=bad)
        with self.assertRaisesRegex(ValueError, "sizeReason"):
            parse(estimatedFiles=11)
        with self.assertRaisesRegex(ValueError, "split"):
            parse(estimatedFiles=16, sizeReason="x")
        raw = {"summary": "s", "issues": [{k: v for k, v in issue("a").items() if k != "estimatedFiles"}]}
        with self.assertRaisesRegex(ValueError, "estimatedFiles"):
            plan.parse(json.dumps(raw), PROJECTS)

    def test_estimate_hours(self):
        def parse(**kw):
            return plan.parse(json.dumps({"summary": "s", "issues": [issue("a", **kw)]}), PROJECTS)["issues"][0]
        for good, want in ((0.5, 0.5), (3, 3), (12.5, 12.5), (6.0, 6), (40, 40)):
            self.assertEqual(parse(estimateHours=good)["estimateHours"], want)
        for bad in ("3", True, None):
            with self.assertRaisesRegex(ValueError, "estimateHours: required"):
                parse(estimateHours=bad)
        for bad in (0, -1, 0.25):
            with self.assertRaisesRegex(ValueError, "less than 0.5"):
                parse(estimateHours=bad)
        with self.assertRaisesRegex(ValueError, "not in steps of 0.5"):
            parse(estimateHours=2.7)
        with self.assertRaisesRegex(ValueError, "estimateHours: 40.5 is more than 40; split"):
            parse(estimateHours=40.5)
        raw = {"summary": "s", "issues": [{k: v for k, v in issue("a").items() if k != "estimateHours"}]}
        with self.assertRaisesRegex(ValueError, "estimateHours"):
            plan.parse(json.dumps(raw), PROJECTS)

    def test_cycles_and_order(self):
        with self.assertRaisesRegex(ValueError, "circular"):
            plan.parse(json.dumps({"summary": "s", "issues": [issue("a", depends=["b"]), issue("b", depends=["a"])]}),
                       PROJECTS)
        issues = [issue("ui", depends=["api"]), issue("docs"), issue("api", depends=["db", "adt-1"]), issue("db")]
        self.assertEqual([i["key"] for i in plan.ordered(issues)], ["docs", "db", "api", "ui"])

    def test_descriptions_are_sanitised(self):
        evil = issue("a", description='<p onclick="x()">Hi <img src=x onerror=alert(1)><script>steal()</script>'
                                      '<a href="javascript:alert(1)">bad</a> <a href="https://ok.example">ok</a></p>')
        p = plan.parse(json.dumps({"summary": "s", "issues": [evil]}), PROJECTS)
        self.assertEqual(p["issues"][0]["description"], '<p>Hi bad <a href="https://ok.example">ok</a></p>')
        self.assertEqual(clean_html("<p>a<br/>b</p>"), "<p>a<br>b</p>")


class RegistryTest(unittest.TestCase):
    def test_an_agent_that_cant_load_doesnt_stop_the_others(self):
        from lib import registry
        tmp = Path(tempfile.mkdtemp())
        local_dir = Path(tempfile.mkdtemp())      # the dev-tools checkout: agent.local.json and the gaia env file
        (local_dir / "agent.env").write_text("GAIA_EMAIL=x\n")
        for name, local in (("aaa", None), ("odysseus", {"acceptAssignmentsFrom": ["1"], "handoffTo": "1"})):
            (tmp / name).mkdir()
            (tmp / name / "agent.json").write_text(json.dumps({
                "name": name, "gaiaEnv": "agent.env", "projects": {}, "acceptAssignmentsFrom": [], "handoffTo": "",
                "actions": {}, "model": {"default": "sonnet"}, "rolePrompt": "agent.json"}))
            if local:
                (local_dir / "talos" / "agents" / name).mkdir(parents=True)
                (local_dir / "talos" / "agents" / name / "agent.local.json").write_text(json.dumps(local))
        with mock.patch.object(registry, "AGENTS_DIR", tmp), mock.patch.object(registry, "LOCAL_DIR", local_dir):
            self.assertEqual([a.name for a in registry.load_agents()], ["odysseus"])   # aaa isn't configured
            self.assertEqual([a.name for a in registry.load_agents("odysseus")], ["odysseus"])
            with self.assertRaises(Exception):
                registry.load_agents("aaa")


class ScreensTest(unittest.TestCase):
    def test_blocks_are_parsed_and_validated(self):
        reply = ('Intro\n```nestor-screen key="a" title="A" size="1200x700" shell="none"\n<p>x</p>\n```\n'
                 '```nestor-screen key="Bad Key" title="B"\n<p>y</p>\n```\n'
                 '```nestor-screen key="c" size="9x9"\n<script>only()</script>\n```\nOutro')
        text, found, problems = screens.extract(reply)
        self.assertEqual(text, "Intro\n\n\n\nOutro")
        self.assertEqual([(f["key"], f["width"], f["height"], f["shell"], f["body"]) for f in found],
                         [("a", 1200, 700, "none", "")])                         # bad body classes dropped
        self.assertEqual(len(problems), 2)

    def test_screen_html_keeps_layout_and_drops_anything_active(self):
        html = clean_html('<div class="box box-primary" style="x" onclick="y()"><a href="https://evil/x">l</a>'
                          '<a href="#top" class="btn">ok</a><img src="https://evil/i.png"><img src="data:image/png;base64,iVBORw0K">'
                          '<input class="form-control" placeholder="Name" onfocus="z()"><script>s()</script>'
                          '<link rel="stylesheet" href="https://evil/c.css"><style>body{}</style></div>', SCREEN)
        self.assertEqual(html, '<div class="box box-primary"><a>l</a><a href="#top" class="btn">ok</a><img>'
                               '<img src="data:image/png;base64,iVBORw0K"><input class="form-control" '
                               'placeholder="Name"></div>')

    def test_page_and_command(self):
        screen = {"key": "a", "title": "A", "width": 1440, "height": 900, "shell": "app", "html": "<p>x</p>",
                  "body": "notifications-sidebar-open", "project": 'A "Gaia" <b>'}
        html_page = page.build(screen, ["http://prom/x.css?a=1&b=2"], "Hammad <Hassan>")
        self.assertIn('class="skin-black-light sidebar-mini notifications-sidebar-open"', html_page)
        self.assertIn("A &quot;Gaia&quot; &lt;b&gt;", html_page)                  # escaped once, in the page
        self.assertIn("Hammad &lt;Hassan&gt;", html_page)
        self.assertIn('href="http://prom/x.css?a=1&amp;b=2"', html_page)
        self.assertNotIn("main-header", page.build(dict(screen, shell="none"), []))
        cmd = browser.command("edge", Path("s.html"), Path("s.png"), 1440, 900, Path("prof"), as_root=False)
        self.assertIn("--window-size=1440,900", cmd)
        self.assertIn("--disable-dev-shm-usage", cmd)
        self.assertTrue(any(c.startswith("--user-data-dir=") for c in cmd))      # never the engineer's profile
        self.assertNotIn("--no-sandbox", cmd)
        self.assertIn("--no-sandbox", browser.command("chromium", Path("s.html"), Path("s.png"), 1, 1, Path("p"),
                                                      as_root=True))
        with self.assertRaises(browser.RenderError):
            browser.find("/no/such/browser")

    def test_the_app_shell_is_todays_prometheus_shell(self):
        screen = {"key": "a", "title": "A", "width": 1440, "height": 900, "shell": "app", "html": "<p>x</p>",
                  "body": "", "project": "A Gaia", "code": "agaia"}
        built = page.build(screen, [], "Hammad Hassan")
        header = built[built.index('<header class="main-header">'):built.index("</header>")]
        self.assertIn('class="project-switcher"', header)                     # the switcher is in the header
        self.assertIn('<span class="project-switcher-name">A Gaia</span>', header)
        self.assertIn('<span class="project-switcher-code">agaia</span>', header)
        self.assertIn("header-avatar-status", header)                         # avatar with its status dot
        self.assertIn('<span class="app-ui-avatar-text">HH</span>', header)
        self.assertIn('<span id="user-name" class="hidden-xs">Hammad Hassan</span>', header)
        sidebar = built[built.index('<aside class="main-sidebar">'):built.index("</aside>")]
        self.assertNotIn("user-panel", built)
        self.assertNotIn("Main Navigation", built)
        groups = re.findall(r'<li class="header"[^>]*>(.*?)</li>', sidebar)
        self.assertEqual([re.sub(r"<[^>]+>", " ", g).split() for g in groups],
                         [["Workspace"], ["Project", "agaia"], ["Admin"]])
        labels = re.findall(r'<i class="fa fa-[a-z-]+"></i>\s*<span>([^<]+)</span>', sidebar)
        self.assertEqual(labels, ["Dashboard", "Projects", "Issues", "Task Board", "Gantt Cal", "Threads", "Ideas",
                                  "Workflows", "Agents", "Settings", "Developer"])
        self.assertIn('<footer class="main-footer">', built)

    def test_without_a_project_the_project_items_are_disabled(self):
        screen = {"key": "a", "title": "A", "width": 1440, "height": 900, "shell": "app", "html": "<p>x</p>",
                  "body": "", "project": "", "code": ""}
        built = page.build(screen, [])
        self.assertIn('<span class="ember-power-select-placeholder">Select a project</span>', built)
        self.assertIn('nav-project-code nav-project-none', built)
        self.assertEqual(built.count('class="nav-disabled"'), 5)               # Issues, Board, Gantt, Threads, Ideas

    def test_a_screen_may_bring_its_own_sidebar(self):
        reply = ('```nestor-screen key="nav" title="Nav" project="A Prometheus" code="aprom"\n'
                 '<aside class="main-sidebar"><section class="sidebar"><ul class="sidebar-menu">'
                 '<li class="header">Home</li><li class="treeview active"><a href="#"><i class="fa fa-cubes"></i>'
                 '<span>Workspace</span></a><ul class="treeview-menu"><li><a href="#">Overview</a></li></ul></li>'
                 '</ul></section></aside>\n'
                 '<section class="content-header"><h1>Overview</h1></section>\n```')
        _, found, problems = screens.extract(reply)
        self.assertEqual(problems, [])
        screen = found[0]
        self.assertEqual((screen["project"], screen["code"]), ("A Prometheus", "aprom"))
        self.assertTrue(screen["sidebar"].startswith('<aside class="main-sidebar">'))
        self.assertTrue(screen["sidebar"].endswith("</aside>"))
        self.assertNotIn("main-sidebar", screen["html"])
        built = page.build(screen, [])
        self.assertEqual(built.count('<aside class="main-sidebar">'), 1)        # replaces the default one
        self.assertIn("<span>Workspace</span>", built)
        self.assertNotIn("<span>Task Board</span>", built)
        self.assertIn('<h1>Overview</h1>', built[built.index('class="content-wrapper"'):])

    def test_a_nested_or_second_sidebar_stays_in_the_content_and_bad_codes_are_dropped(self):
        reply = ('```nestor-screen key="n" code="Bad Code!"\n<div><aside class="main-sidebar">in</aside></div>'
                 '<p>x</p>\n```')
        _, found, _ = screens.extract(reply)
        self.assertEqual(found[0]["sidebar"], "")
        self.assertEqual(found[0]["code"], "")
        self.assertIn("main-sidebar", found[0]["html"])

    def test_nestor_designs_from_the_prototype_and_a_reference_screen(self):
        role = (Path(__file__).resolve().parents[1] / "agents" / "nestor" / "role.md").read_text(encoding="utf-8")
        section = role[role.index("## UI screens"):]
        self.assertIn("prometheus/docs/ui/prototypes/", section)              # looks for a prototype
        self.assertIn("never copy its\n   markup", section)                    # but builds from the design system
        self.assertIn("don't pick one", section)                               # idea vs prototype: asks
        self.assertIn("Copy that template's markup", section)                  # reference first
        self.assertIn('<aside class="main-sidebar">', section)                 # navigation in the real shell

    def test_kill_tree_ends_a_running_process_and_reaps_it(self):
        import subprocess
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                start_new_session=os.name != "nt")
        browser.kill_tree(proc)
        self.assertIsNotNone(proc.poll())

    def test_a_browser_that_writes_no_image_is_an_error(self):
        class Proc:
            pid, returncode = 1, 0

            def wait(self, timeout=None):
                return 0

            def poll(self):
                return 0
        with tempfile.TemporaryDirectory() as tmp, mock.patch("subprocess.Popen", return_value=Proc()), \
                mock.patch.object(browser, "kill_tree"):
            with self.assertRaisesRegex(browser.RenderError, "no image"):
                browser.screenshot("edge", Path(tmp) / "s.html", Path(tmp) / "s.png", 800, 600, tmp)

    def test_stylesheets_prefer_the_built_css_same_origin_only(self):
        built = styles.stylesheets(["http://prom/assets/prometheus.css"])
        self.assertIn("http://prom/assets/prometheus.css", built)
        self.assertFalse([c for c in built if c.endswith("projects4me.css")])   # the overlay is only the fallback
        self.assertTrue([c for c in styles.stylesheets([]) if c.endswith("projects4me.css")])
        index = ('<link integrity="" rel="stylesheet" href="/assets/vendor-1.css">'
                 '<link rel="stylesheet" href="/assets/prometheus-2.css"><link rel="icon" href="/favicon.css">'
                 '<link rel="stylesheet" href="https://elsewhere.example/x.css">')
        with mock.patch("urllib.request.urlopen", mock.mock_open(read_data=index.encode())):
            self.assertEqual(styles.built_css("http://prom"), ["http://prom/assets/vendor-1.css",
                                                              "http://prom/assets/prometheus-2.css"])

    def test_stylesheets_are_looked_up_again_after_a_while(self):
        calls = []
        sheets = styles.Stylesheets("http://prom", fetch=lambda url: calls.append(url) or [])
        sheets.current()
        sheets.current()
        self.assertEqual(len(calls), 1)
        sheets._at -= styles.REFRESH_SECONDS + 1
        sheets.current()
        self.assertEqual(len(calls), 2)

    @mock.patch("lib.ideas.css.MAX_CSS_PROBLEMS", 50)
    def test_css_keeps_palette_class_rules_and_drops_the_rest_with_reasons(self):
        css, problems = clean_css(
            "/* note */ .qb .qb-group > .qb-rule:hover, div.x { display: flex; border: 1px solid #DDD; "
            "color: #b3244f; background-color: red; border-radius: 4px }\n"
            ".qb-dot { border-radius: 50%; background-color: #fff; width: calc(100% - 2px) }\n"
            ".qb { background-color: url(https://evil/x.png) }\n"
            "@import 'x.css';\n@media (min-width: 1px) { .qb { color: #000 } }\n"
            "#id, *, [x], .qb-in { position: fixed; z-index: 2; content: 'x'; color: #123456 !important; "
            "color: inherit }\n"
            ".qb-a { color: \\72 ed } .qb-b { top: 0; grid-template-columns: repeat(2, 1fr) }\n"
            ".qb-c { transform: rotate(1deg) }")
        self.assertEqual(css.split("\n"), [
            ".qb .qb-group > .qb-rule:hover { display: flex; border: 1px solid #ddd; color: #b3244f }",
            ".qb-dot { border-radius: 50%; background-color: #fff; width: calc(100% - 2px) }",
            ".qb-in { z-index: 2; color: inherit }",
            ".qb-b { top: 0; grid-template-columns: repeat(2, 1fr) }"])
        text = "\n".join(problems)
        for reason in ("selector 'div.x'", "colour red is not in", "only as 50%", "'url(' is not allowed",
                       "'@import': at-rules", "'@media': at-rules", "selector '#id'", "selector '*'",
                       "selector '[x]'", "relative or absolute", "property 'content'", "!important",
                       "'\\' is not allowed", "property 'transform'"):
            self.assertIn(reason, text)
        self.assertEqual(clean_css(""), ("", []))
        css, problems = clean_css(".btn, .box-body p, .qb-x { z-index: 99999; z-index: 3 }")
        self.assertEqual(css, ".qb-x { z-index: 3 }")
        text = "\n".join(problems)
        self.assertIn("'.btn' is a Prometheus/Bootstrap class", text)
        self.assertIn("'.box-body' is a Prometheus/Bootstrap class", text)
        self.assertIn("z-index may only be 0 to 10", text)

    def test_css_is_capped_and_nothing_can_close_the_style_element(self):
        css, problems = clean_css("".join(f".c{i} {{ margin: {i}px }}\n" for i in range(800)))
        self.assertLessEqual(len(css), MAX_CSS)
        self.assertTrue(any("over 8 KB" in p for p in problems))
        self.assertLessEqual(len(problems), 13)
        css, problems = clean_css(".a { color: #fff } </style><script>x()</script> .b { color: #fff }")
        self.assertNotIn("<", css)
        self.assertEqual(css, ".a { color: #fff }")

    def test_a_screen_style_block_is_kept_apart_cleaned_and_reported(self):
        reply = ('```nestor-screen key="qb" title="Query builder"\n<style>.qb { display: flex; color: red }</style>'
                 '<div class="qb">x</div><style>.qb { color: #fff }</style>\n```\n'
                 '```nestor-screen key="plain" title="Plain"\n<p>x</p>\n```')
        _, found, problems = screens.extract(reply)
        self.assertEqual([(f["html"], f["css"]) for f in found],
                         [('<div class="qb">x</div>', ".qb { display: flex }"), ("<p>x</p>", "")])
        self.assertEqual(len(problems), 2)
        self.assertTrue(problems[0].startswith("screen 'qb' CSS: '.qb' color: red: colour red"))
        self.assertIn("only one <style> block", problems[1])
        self.assertEqual(clean_html("<style>.a{}</style><p>x</p>", SCREEN), "<p>x</p>")
        self.assertEqual(clean_screen("<svg><style>.a { color: #fff }</style></svg><p>x</p>"), ("<p>x</p>", "", []))

    def test_page_puts_the_screen_css_after_the_stylesheets_in_both_shells(self):
        screen = {"key": "a", "title": "A", "width": 1440, "height": 900, "shell": "app", "html": "<p>x</p>",
                  "css": ".qb { display: flex }"}
        for shell in ("app", "none"):
            built = page.build(dict(screen, shell=shell), ["http://prom/x.css"])
            self.assertIn('<link rel="stylesheet" href="http://prom/x.css">\n<style>\n.qb { display: flex }\n'
                          '</style>\n</head>', built)
            self.assertNotIn("<style>", page.build(dict(screen, shell=shell, css=""), ["http://prom/x.css"]))
        self.assertEqual(page.build(dict(screen, css=""), []),
                         page.build({k: v for k, v in screen.items() if k != "css"}, []))

    def test_sanitiser_edge_cases(self):
        out = clean_html('<a href="JaVaScRiPt:alert(1)">a</a><a href="#ok">b</a><img src="DATA:image/png;base64,AAAA">'
                         '<frame src="x"><p data-x="1" aria-label="l">kept</p><title>t</title><textarea>t&lt;</textarea>'
                         '<p bad"name="1">p</p>', SCREEN)
        self.assertEqual(out, '<a>a</a><a href="#ok">b</a><img><p data-x="1" aria-label="l">kept</p>'
                              '<textarea>t&lt;</textarea><p>p</p>')


class StreamTest(unittest.TestCase):
    def test_events(self):
        delta = {"type": "stream_event", "event": {"type": "content_block_delta",
                                                     "delta": {"type": "text_delta", "text": "Hi"}}}
        self.assertEqual(stream.events(delta), [{"type": "text", "text": "Hi"}])
        self.assertEqual(stream.events(dict(delta, parent_tool_use_id="t")), [])
        tool = {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": "dev-tools/ai/ai kb search  recurring"}}]}}
        self.assertEqual(stream.events(tool), [{"type": "step", "text": "Searching issues: recurring"}])
        said = {"type": "assistant", "message": {"id": "msg_1", "content": [{"type": "text", "text": "The plan"}]}}
        self.assertEqual(stream.events(said), [{"type": "said", "message": "msg_1", "text": "The plan"}])
        self.assertTrue(stream.events({"type": "result", "subtype": "error_max_turns"})[0]["is_error"])

    def test_command_comes_from_the_agent(self):
        agent = make_agent()
        cmd = stream.build_command("claude", agent, "opus", "sys", mcp=Path("m.json"), session_id="s1")
        self.assertEqual(cmd[2:4], ["--model", "opus"])                     # the prompt goes on stdin
        self.assertEqual(cmd[cmd.index("--tools") + 1], "Read,Grep,Glob,Bash,Edit")
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "dontAsk")
        self.assertIn("Bash(git:*)", cmd[cmd.index("--disallowedTools"):])
        self.assertIn("--strict-mcp-config", cmd)
        self.assertEqual(cmd[cmd.index("--resume") + 1], "s1")


# -- with fakes ---------------------------------------------------------------------------------------------

class FakeClient:
    """Sim Gaia's idea resources in memory, as the agent sees them."""

    def __init__(self):
        self.ideas_, self.messages, self.plans, self.issues, self.screens = {}, [], [], [], []
        self.states = []

    def add_idea(self, idea_id=7, title="Recurring issues"):
        self.ideas_[idea_id] = {"id": idea_id, "title": title, "status": "open", "owner": OWNER, "agent": AGENT_ID,
                                "agent_state": "idle"}

    def say(self, idea_id, body):
        self.messages.append({"id": len(self.messages) + 1, "idea_id": idea_id, "role": "user", "body": body})

    def ideas(self):
        return list(self.ideas_.values())

    def idea(self, idea_id):
        plans = [dict(p, issues=[i for i in self.issues if i["plan_id"] == p["id"]])
                 for p in self.plans if p["idea_id"] == idea_id]
        return {"idea": self.ideas_[idea_id], "messages": [m for m in self.messages if m["idea_id"] == idea_id],
                "plans": plans, "screens": [dict(x, png=None) for x in self.screens if x["idea_id"] == idea_id]}

    def set_state(self, idea_id, s):
        self.states.append(s)
        self.ideas_[idea_id]["agent_state"] = s

    def mark_created(self, idea_id):
        self.ideas_[idea_id]["status"] = "created"

    def post(self, idea_id, role, body, steps=None, plan_id=None, cost=None, screens=None):
        self.messages.append({"id": len(self.messages) + 1, "idea_id": idea_id, "role": role, "body": body,
                              "steps": steps, "plan_id": plan_id, "cost_usd": cost, "screens": screens or []})

    def add_screen(self, idea_id, screen, png):
        version = 1 + sum(1 for x in self.screens if x["idea_id"] == idea_id and x["key"] == screen["key"])
        self.screens.append({"id": 900 + len(self.screens), "idea_id": idea_id, "key": screen["key"],
                             "title": screen["title"], "version": version, "png_bytes": png})
        return self.screens[-1]["id"]

    def screen_png(self, screen_id):
        return next(x["png_bytes"] for x in self.screens if x["id"] == screen_id)

    def add_plan(self, idea_id, body):
        for p in self.plans:
            if p["idea_id"] == idea_id and p["status"] in ("proposed", "failed"):
                p["status"] = "superseded"
        version = 1 + sum(1 for p in self.plans if p["idea_id"] == idea_id)
        self.plans.append({"id": 100 + len(self.plans), "idea_id": idea_id, "version": version, "body": body,
                           "status": "proposed"})
        return self.plans[-1]["id"], version

    def set_plan_status(self, plan_id, status, error=None):
        p = next(p for p in self.plans if p["id"] == plan_id)
        p["status"], p["error"] = status, error

    def add_issue(self, plan_id, key, made):
        p = next(p for p in self.plans if p["id"] == plan_id)
        self.issues.append({"plan_id": plan_id, "key": key, "number": made["issueNumber"],
                            "project_code": made["projectShortcode"]})

class FakeProgress:
    def __init__(self):
        self.events = []

    def publish(self, idea, payload):
        self.events.append(payload)


class FakeRun:
    def __init__(self, events):
        self._events, self.stopped = events, False

    def __iter__(self):
        return iter(self._events)

    def stop(self):
        self.stopped = True


class FakeLauncher:
    """Each run costs 0.25; like Claude, a resumed session reports its cumulative cost."""

    engine = engines.get()

    def __init__(self):
        self.replies, self.calls, self.session_cost = [], [], {}

    def start(self, prompt, model, system_prompt, session_id=None, new_session_id=None, label="", bare=False):
        """A reply is the final message, or a list of the run's messages (the last one is the final)."""
        self.calls.append((prompt, session_id))
        self.bare = bare
        reply = self.replies.pop(0)
        if isinstance(reply, dict):        # a turn agy ended on a refused tool: no reply, what it refused
            session = session_id or "sess-1"
            return FakeRun([{"type": "result", "text": "", "session_id": session, "cost": None, "is_error": False,
                             "subtype": "success", **reply}])
        messages = reply if isinstance(reply, list) else [reply]
        text = messages[-1]
        session = session_id or "sess-1"
        self.session_cost[session] = self.session_cost.get(session, 0) + 0.25
        return FakeRun([{"type": "step", "text": "Reading x"}]
                       + [{"type": "said", "message": f"msg_{i}", "text": m} for i, m in enumerate(messages)]
                       + [{"type": "text", "text": text},
                          {"type": "result", "text": text, "session_id": session, "cost": self.session_cost[session],
                           "is_error": False, "subtype": "success"}])


class FakeKb:
    def ensure_fresh(self, step):
        pass


class FakeTracker:
    def __init__(self, fail_on=None):
        self.created, self.fail_on, self.next, self.milestones, self.attached = [], fail_on, 5000, [], []
        self.links, self.refuse, self.appended, self.estimates = [], {}, [], []
        self.comments = []
        self.estimate_fails = False

    def create_issue(self, project, subject, description, type_, priority, complexity, assignee, milestone):
        if self.fail_on and self.fail_on in subject:
            raise RuntimeError("Gaia said no")
        self.next += 1
        self.created.append((subject, description, assignee))
        self.milestones.append(milestone)
        return {"issueNumber": self.next, "projectShortcode": {"A Gaia": "agaia"}.get(project, "aprom"),
                "subject": subject, "url": f"http://prom/{self.next}"}

    def project_ids(self):
        return {"A Gaia": "p-gaia", "A Prometheus": "p-prom"}

    def link_issues(self, source, target, link_type):
        if (source, target) in self.refuse:
            raise LinkRefused(self.refuse[(source, target)])
        self.links.append((source, target, link_type))

    def append_description(self, number, text):
        self.appended.append((number, text))

    def comment(self, number, title, body):
        self.comments.append((number, title, body))

    def log_estimate(self, number, hours, description):
        if self.estimate_fails:
            raise RuntimeError("timelog refused")
        self.estimates.append((number, hours, description))

    def attach_png(self, number, name, png):
        if getattr(self, "attach_fails", False):
            raise RuntimeError("upload refused")
        self.attached.append((number, name, png))


class FakeRenderer:
    def __init__(self, fail=False):
        self.rendered, self.fail = [], fail

    def render(self, screen):
        if self.fail:
            raise RuntimeError("no browser")
        self.rendered.append(screen["key"])
        return b"PNG:" + screen["key"].encode()


MILESTONES = {"A Gaia": ["Claude-v1", "Agents"], "A Prometheus": ["Claude-v1", "v0.6.2"]}


class FlowFixture(TempDb):
    def setUp(self):
        super().setUp()
        self.agent = make_agent()
        self.client, self.launcher, self.tracker = FakeClient(), FakeLauncher(), FakeTracker()
        self.progress = FakeProgress()
        self.client.add_idea()
        self.renderer = FakeRenderer()
        self.conv = Conversation(self.agent, self.client, self.progress, self.launcher, FakeKb(), lambda: PROJECTS,
                                 Path("map.md"), milestones=MILESTONES.get, renderer=self.renderer)
        self.worker = IdeaWorker(self.agent, self.client, self.progress, self.conv,
                                 Approval(self.agent, self.client, self.tracker), AGENT_ID)

    def turn(self, text, *replies):
        self.client.say(7, text)
        self.launcher.replies += list(replies)
        self.worker.handle(("turn", 7))

    def replies(self):
        return [m for m in self.client.messages if m["role"] != "user"]


class DeniedToolFlowTest(FlowFixture):
    """adt-5853: agy, headless, ends a turn with no reply when it refuses a command no rule names."""
    REFUSED = {"denied": ["Bash"], "refused_steps": ["run_command: ls -la prometheus/docs/ui/"]}

    def setUp(self):
        super().setUp()
        self.launcher.engine = engines.get("agy")

    def test_the_turn_is_resumed_with_the_commands_the_agent_may_run(self):
        self.turn("Login animation", self.REFUSED, "Here is the plan.")
        (_, first_session), (note, session) = self.launcher.calls
        self.assertEqual(session, "sess-1")                   # the same conversation, resumed
        self.assertIn("agy refused run_command: ls -la prometheus/docs/ui/", note)
        self.assertIn("list_dir", note)
        self.assertEqual([(m["role"], m["body"]) for m in self.replies()], [("agent", "Here is the plan.")])

    def test_still_refused_after_the_reminders_posts_an_error_not_no_reply(self):
        self.turn("Login animation", self.REFUSED, self.REFUSED, self.REFUSED)
        self.assertEqual(len(self.launcher.calls), 3)
        [reply] = self.replies()
        self.assertEqual(reply["role"], "error")
        self.assertIn("ended without a reply: agy refused run_command: ls -la prometheus/docs/ui/", reply["body"])
        self.assertNotIn("(no reply)", reply["body"])

    def test_a_refusal_after_some_text_is_resumed_too(self):
        # live: a subagent's refused `ls` ended the turn after "I've delegated ...; waiting for its findings."
        self.turn("Login animation", {**self.REFUSED, "text": "Delegated; waiting."}, "The summary.")
        self.assertEqual(len(self.launcher.calls), 2)
        self.assertEqual([m["body"] for m in self.replies()], ["The summary."])

    def test_text_still_cut_off_after_the_reminders_is_posted_with_a_note(self):
        cut = {**self.REFUSED, "text": "Partly done."}
        self.turn("Login animation", cut, cut, cut)
        [reply] = self.replies()
        self.assertEqual(reply["role"], "agent")
        self.assertTrue(reply["body"].startswith("Partly done."))
        self.assertIn("may be unfinished: agy refused run_command: ls", reply["body"])

    def test_an_empty_resume_keeps_the_earlier_text(self):
        self.turn("Login animation", {**self.REFUSED, "text": "The answer."}, {**self.REFUSED}, {**self.REFUSED})
        [reply] = self.replies()
        self.assertEqual(reply["role"], "agent")
        self.assertTrue(reply["body"].startswith("The answer."))

    def test_a_cut_off_reply_that_holds_a_plan_is_posted_not_resumed(self):
        self.turn("Login animation", {**self.REFUSED, "text": "Plan:\n" + block(issue("api"))})
        self.assertEqual(len(self.launcher.calls), 1)
        [reply] = self.replies()
        self.assertEqual(reply["plan_id"], self.client.plans[0]["id"])
        self.assertIn("may be unfinished", reply["body"])

    def test_claude_is_never_resumed_for_an_empty_reply(self):
        self.launcher.engine = engines.get()
        self.turn("Login animation", self.REFUSED)
        self.assertEqual(len(self.launcher.calls), 1)
        self.assertEqual(self.replies()[0]["body"], "(no reply)")


class IdeasFlowTest(FlowFixture):
    def test_a_conversation_resumes_and_posts_plans(self):
        self.turn("Issues that repeat weekly", "Questions first.")
        self.turn("Weekly only", "Plan:\n" + block(issue("api"), issue("ui", "A Prometheus", ["api"])))
        (first, s1), (second, s2) = self.launcher.calls
        self.assertTrue(first.startswith("Idea #7: Recurring issues"))
        self.assertNotIn("fresh session", first)                                  # nothing came before it
        self.assertEqual((s1, second, s2), (None, "Weekly only", "sess-1"))
        self.assertEqual([(m["role"], m["body"], m["cost_usd"]) for m in self.replies()],
                         [("agent", "Questions first.", 0.25), ("agent", "Plan:", 0.25)])   # per run, not cumulative
        self.assertEqual(self.replies()[1]["plan_id"], self.client.plans[0]["id"])
        self.assertEqual(self.client.states, ["working", "idle", "working", "idle"])
        self.assertIn({"phase": "started"}, self.progress.events)
        self.assertIn({"phase": "done"}, self.progress.events)

    def test_nothing_new_means_no_run(self):
        self.turn("hi", "hello")
        self.worker.handle(("turn", 7))                       # the same event twice, or a reconcile
        self.assertEqual(len(self.launcher.calls), 1)

    def test_an_invalid_plan_gets_one_correction_round(self):
        self.turn("go", "My answer\n" + block(issue("a", depends=["nope"])), block(issue("a")))
        self.assertIn("Reply with only the corrected", self.launcher.calls[1][0])
        self.assertEqual(len(self.client.plans), 1)
        reply = self.replies()[-1]
        self.assertEqual((reply["body"], reply["plan_id"], reply["cost_usd"]), ("My answer", self.client.plans[0]["id"], 0.5))

    def test_approval_creates_in_order_and_tells_the_agent(self):
        self.turn("go", block(issue("ui", "A Prometheus", ["api", "adt-4061"]), issue("api")))
        plan_id = self.client.plans[0]["id"]
        self.client.set_plan_status(plan_id, "approved")
        self.worker.handle(("approve", 7, plan_id))
        self.assertEqual([s for s, _, _ in self.tracker.created], ["Do api", "Do ui"])
        self.assertEqual(self.tracker.created[0][2], OWNER)                       # assigned to the idea's owner
        self.assertNotIn("Depends on", self.tracker.created[1][1])
        self.assertEqual(self.tracker.links, [(5001, 5002, "blocks"), (4061, 5002, "blocks")])
        self.assertEqual(self.tracker.appended, [])
        self.assertEqual((self.client.plans[0]["status"], self.client.ideas_[7]["status"]), ("created", "created"))
        self.worker.handle(("approve", 7, plan_id))                               # never twice
        self.assertEqual(len(self.tracker.created), 2)
        self.turn("thanks", "ok")
        self.assertIn("agaia-5001 (api), aprom-5002 (ui)", self.launcher.calls[-1][0])
        self.assertFalse(state.get("nestor", 7)["note"])                          # delivered once

    def approve(self, *issues):
        self.turn("go", block(*issues))
        plan_id = self.client.plans[0]["id"]
        self.client.set_plan_status(plan_id, "approved")
        self.worker.handle(("approve", 7, plan_id))
        return plan_id

    def test_a_refused_link_is_reported_not_written_to_the_description(self):
        self.tracker.refuse[(5001, 5002)] = "Issues are in different workspaces"
        self.approve(issue("ui", "A Prometheus", ["api"]), issue("api"))
        self.assertEqual(self.tracker.links, [])
        self.assertEqual(self.tracker.appended, [])
        self.assertEqual([(n, t) for n, t, _ in self.tracker.comments], [(5002, "Dependency not linked")])
        said = [m["body"] for m in self.client.messages if m["role"] == "system"][-1]
        self.assertIn("Linked 0, Gaia refused these links, link them by hand: aprom-5002 (on agaia-5001)", said)

    def test_a_link_that_exists_already_counts_as_done(self):
        self.tracker.refuse[(5001, 5002)] = "This link already exists"
        self.approve(issue("ui", "A Prometheus", ["api"]), issue("api"))
        self.assertEqual(self.tracker.appended, [])
        self.assertEqual(self.client.plans[0]["status"], "created")

    def home_in_prometheus(self):
        self.client.ideas_[7]["projectId"] = "p-prom"
        self.conv.project_ids = self.tracker.project_ids

    def test_the_prompt_names_the_ideas_project(self):
        self.assertNotIn("belongs to", self.conv.system_prompt(self.client.ideas_[7]))   # no project (sim)
        self.home_in_prometheus()
        self.assertIn("This idea belongs to A Prometheus (short code aprom)", self.conv.system_prompt(self.client.ideas_[7]))

    def test_issues_in_other_projects_are_external_requests(self):
        self.home_in_prometheus()
        self.turn("go", block(issue("api", type="Story"), issue("ui", "A Prometheus", ["api"]),
                              issue("again", subject="External Request: Do again")))
        plan_id = self.client.plans[0]["id"]
        self.client.set_plan_status(plan_id, "approved")
        self.worker.handle(("approve", 7, plan_id))
        made = {s: d for s, d, _ in self.tracker.created}
        self.assertEqual(sorted(made), ["Do ui", "External Request: Do again", "External Request: Do api"])
        self.assertEqual(made["Do ui"], "<p>ui</p><p><strong>Estimated files:</strong> 3</p>")
        self.assertTrue(made["External Request: Do api"].startswith(
            '<p><strong>External Request</strong> from A Prometheus (idea "Recurring issues", raised by Hammad Hassan)'))
        self.assertEqual(made["External Request: Do again"].count("External Request</strong>"), 1)
        self.turn("thanks", "ok")
        note = self.launcher.calls[-1][0]
        self.assertIn("agaia-5001 (api, external request to A Gaia)", note)
        self.assertIn("aprom-5002 (ui)", note)
        self.assertTrue(any("agaia-5001 (api, external request to A Gaia)" in m["body"] for m in self.client.messages if m["role"] == "system"))

    def test_without_a_project_nothing_is_marked(self):
        self.turn("go", block(issue("api")))
        plan_id = self.client.plans[0]["id"]
        self.client.set_plan_status(plan_id, "approved")
        self.worker.handle(("approve", 7, plan_id))
        self.assertEqual([s for s, _, _ in self.tracker.created], ["Do api"])

    def test_a_failed_approval_resumes_where_it_stopped(self):
        self.tracker.fail_on = "ui"
        self.turn("go", block(issue("api"), issue("ui", depends=["api"]), issue("docs")))
        plan_id = self.client.plans[0]["id"]
        self.client.set_plan_status(plan_id, "approved")
        self.worker.handle(("approve", 7, plan_id))
        self.assertEqual(self.client.plans[0]["status"], "failed")
        self.assertIn("Created 1 of 3", self.client.messages[-1]["body"])
        self.tracker.fail_on = None
        self.client.set_plan_status(plan_id, "approved")
        self.worker.handle(("approve", 7, plan_id))
        self.assertEqual([s for s, _, _ in self.tracker.created], ["Do api", "Do ui", "Do docs"])

    def test_stop_before_the_run_starts(self):
        self.client.say(7, "hi")
        self.worker._pending.add(("turn", 7))
        self.worker.stop(7)
        self.worker.handle(("turn", 7))
        self.assertEqual(self.launcher.calls, [])
        self.assertEqual(self.client.messages[-1]["body"], "Stopped.")

    def test_reconcile_queues_waiting_work_and_resumes_plans(self):
        self.client.say(7, "anyone there?")
        self.client.add_plan(7, {"summary": "s", "issues": []})
        self.client.plans[0]["status"] = "creating"                               # Talos died mid-approval
        self.worker.reconcile()
        self.assertEqual(self.worker._queue.get_nowait(), ("approve", 7, self.client.plans[0]["id"]))
        self.assertEqual(self.worker._queue.get_nowait(), ("turn", 7))

    def test_a_message_sent_during_a_turn_gets_its_own_turn(self):
        self.client.say(7, "first")
        conv = self.conv

        class WhileRunning:
            def ensure_fresh(inner, step):
                self.client.say(7, "and also this")              # arrives while the turn runs
                self.worker.submit(("turn", 7), "event")
        conv.kb = WhileRunning()
        self.launcher.replies += ["one", "two"]
        self.worker._pending.add(("turn", 7))
        self.worker.handle(("turn", 7))
        self.assertIn(7, self.worker._again)
        conv.kb = FakeKb()
        self.worker._pending.discard(("turn", 7))
        self.worker._current = None
        self.worker._again.discard(7)
        self.worker.submit(("turn", 7), "message sent during the last turn")
        self.worker.handle(self.worker._queue.get_nowait())
        self.assertEqual(self.launcher.calls[-1][0], "and also this")

    def test_a_turn_cut_off_is_taken_up_again(self):
        self.client.say(7, "hi")
        self.client.post = mock.Mock(side_effect=RuntimeError("sim Gaia down"))
        self.launcher.replies.append("hello")
        with self.assertRaises(RuntimeError):
            self.worker.handle(("turn", 7))
        self.assertFalse(state.get("nestor", 7).get("answered_upto"))       # not counted as answered
        del self.client.post
        self.assertTrue(self.conv.has_unanswered(7))

    def test_stop_with_nothing_running_resets_the_state(self):
        self.client.ideas_[7]["agent_state"] = "stopping"
        self.worker.stop(7)
        self.assertEqual(self.client.ideas_[7]["agent_state"], "idle")

    def test_ideas_of_other_owners_are_skipped(self):
        self.client.ideas_[7]["owner"] = "stranger"
        self.client.say(7, "hi")
        self.worker.handle(("turn", 7))
        self.assertEqual(self.launcher.calls, [])

    def test_milestone_defaults_to_claude_v1_and_new_ones_are_marked(self):
        self.turn("go", block(issue("a"), issue("b", milestone="agents"), issue("c", milestone="Sprint 9")))
        body = self.client.plans[0]["body"]
        self.assertEqual([(i["milestone"], i["newMilestone"]) for i in body["issues"]],
                         [("Claude-v1", False), ("Agents", False), ("Sprint 9", True)])   # exact spelling kept
        self.assertEqual(len(self.launcher.calls), 1)                          # not an error: no correction run
        plan_id = self.client.plans[0]["id"]
        self.client.set_plan_status(plan_id, "approved")
        self.worker.handle(("approve", 7, plan_id))
        self.assertEqual(self.tracker.milestones, ["Claude-v1", "Agents", "Sprint 9"])   # created by gaia-mcp

    def test_screens_are_rendered_stored_and_attached(self):
        shot = ('```nestor-screen key="list" title="Grouped list"\n<section class="content">'
                '<div class="box box-primary" onclick="x()">Hi</div></section>\n```')
        self.turn("show me", "Here it is.\n" + shot + "\n" + block(issue("ui", "A Prometheus", screens=["list"]),
                                                                    issue("api")))
        self.assertEqual(self.renderer.rendered, ["list"])
        reply = self.replies()[-1]
        self.assertEqual((reply["body"], reply["screens"]), ("Here it is.", [900]))
        self.assertEqual(self.client.plans[0]["body"]["issues"][0]["screens"], ["list"])
        self.turn("tweak it", shot)                                              # same key: the next version
        self.assertEqual([x["version"] for x in self.client.screens], [1, 2])
        plan_id = self.client.plans[0]["id"]
        self.client.set_plan_status(plan_id, "approved")
        self.worker.handle(("approve", 7, plan_id))
        number = next(i["number"] for i in self.client.issues if i["key"] == "ui")
        self.assertEqual(self.tracker.attached, [(number, "list.png", b"PNG:list")])     # the latest version
        self.assertIn("<strong>Screens:</strong> list.png</p>", self.tracker.created[0][1])

    def test_an_attachment_that_fails_is_reported(self):
        shot = '```nestor-screen key="list" title="List"\n<p>x</p>\n```'
        self.turn("show me", "Here.\n" + shot + "\n" + block(issue("ui", screens=["list"])))
        self.tracker.attach_fails = True
        plan_id = self.client.plans[0]["id"]
        self.client.set_plan_status(plan_id, "approved")
        self.worker.handle(("approve", 7, plan_id))
        self.assertEqual(self.client.plans[0]["status"], "created")              # the issue itself is fine
        self.assertIn("could not be attached", self.client.messages[-1]["body"])
        self.assertNotIn("(attached)", self.tracker.created[0][1])

    def test_estimates_are_logged_once_on_the_created_issues(self):
        self.approve(issue("ui", "A Prometheus", ["api"], estimateHours=6.5), issue("api"))
        self.assertEqual(self.tracker.estimates, [(5001, 2, "Planned by Agent Nestor (idea #7)"),
                                                  (5002, 6.5, "Planned by Agent Nestor (idea #7)")])
        self.assertEqual(self.tracker.created[0][1], "<p>api</p><p><strong>Estimated files:</strong> 3</p>")

    def test_a_resumed_approval_logs_each_estimate_once(self):
        self.tracker.fail_on = "ui"
        plan_id = self.approve(issue("api", estimateHours=1), issue("ui", estimateHours=4))
        self.assertEqual(self.client.plans[0]["status"], "failed")
        self.assertEqual([n for n, _, _ in self.tracker.estimates], [5001])
        self.tracker.fail_on = None
        self.client.set_plan_status(plan_id, "approved")
        self.worker.handle(("approve", 7, plan_id))
        self.assertEqual([(n, h) for n, h, _ in self.tracker.estimates], [(5001, 1), (5002, 4)])

    def test_an_estimate_that_fails_is_reported(self):
        self.tracker.estimate_fails = True
        self.approve(issue("api", estimateHours=3))
        self.assertEqual(self.client.plans[0]["status"], "created")              # the issue itself is fine
        self.assertIn("Some estimates could not be logged (enter them by hand): 3h on agaia-5001 (timelog refused)",
                      self.client.messages[-1]["body"])

    def test_after_one_failed_estimate_gaia_is_not_asked_again(self):
        self.tracker.estimate_fails = True
        calls = []
        failing = self.tracker.log_estimate
        self.tracker.log_estimate = lambda *a: (calls.append(a[0]), failing(*a))
        self.approve(issue("api", estimateHours=3), issue("docs", estimateHours=1))
        self.assertEqual(calls, [5001])
        self.assertIn("3h on agaia-5001 (timelog refused); 1h on agaia-5002 (not tried after the first failure)",
                      self.client.messages[-1]["body"])

    def test_a_failed_estimate_is_reported_when_the_plan_then_stops(self):
        self.tracker.estimate_fails, self.tracker.fail_on = True, "ui"
        self.approve(issue("api", estimateHours=3), issue("ui"))
        self.assertEqual(self.client.plans[0]["status"], "failed")
        said = [m["body"] for m in self.client.messages if m["role"] == "system"]
        self.assertIn("Created 1 of 2", said[-2])
        self.assertIn("3h on agaia-5001 (timelog refused)", said[-1])

    def test_a_plan_from_before_estimates_still_approves(self):
        old = plan.parse(plan.extract(block(issue("api")))[1], PROJECTS)["issues"][0]
        del old["estimateHours"]                                                  # stored before this field existed
        self.client.add_plan(7, {"summary": "s", "issues": [old]})
        plan_id = self.client.plans[0]["id"]
        self.client.set_plan_status(plan_id, "approved")
        self.worker.handle(("approve", 7, plan_id))
        self.assertEqual(([s for s, _, _ in self.tracker.created], self.tracker.estimates), (["Do api"], []))
        self.assertIn("agaia-5001 (the plan has no estimate)", self.client.messages[-1]["body"])

    def test_a_failed_render_doesnt_cost_a_correction_round(self):
        self.conv.renderer = FakeRenderer(fail=True)
        shot = '```nestor-screen key="list" title="List"\n<p>x</p>\n```'
        self.turn("show me", "Here.\n" + shot + "\n" + block(issue("ui", screens=["list"])))
        self.assertEqual(len(self.launcher.calls), 1)                            # no correction run
        self.assertEqual(self.client.plans[0]["body"]["issues"][0]["screens"], [])
        self.assertIn("won't get list attached", self.replies()[-1]["body"])

    def test_unreadable_milestones_are_not_checked(self):
        def broken(project):
            raise RuntimeError("Gaia down")
        self.conv.milestones = broken
        self.turn("go", block(issue("a", milestone="Whatever")))
        self.assertEqual(self.client.plans[0]["body"]["issues"][0]["milestone"], "Whatever")

    def test_a_screen_that_cant_render_is_a_note_not_a_failure(self):
        self.conv.renderer = FakeRenderer(fail=True)
        self.turn("show me", 'Look.\n```nestor-screen key="x" title="X"\n<p>hi</p>\n```')
        reply = self.replies()[-1]
        self.assertIn("could not be rendered: no browser", reply["body"])
        self.assertEqual(reply["screens"], [])

    def test_a_plan_may_only_list_screens_the_idea_has(self):
        self.turn("go", block(issue("ui", screens=["nope"])), block(issue("ui", screens=["nope"])))
        self.assertIn("no screen with key 'nope'", self.launcher.calls[-1][0])

    def test_a_lost_session_replays_the_conversation(self):
        self.turn("first", "one")
        state.update("nestor", 7, session_id="")                                  # e.g. imported idea
        self.turn("second", "two")
        prompt = self.launcher.calls[-1][0]
        self.assertIn("Engineer: first", prompt)
        self.assertIn("You: one", prompt)
        self.assertTrue(prompt.rstrip().endswith("second"))

    def test_a_created_plan_closes_the_session_and_the_next_turn_starts_from_the_plans(self):
        self.turn("long talk", "an old answer")
        self.approve(issue("api"), issue("ui", "A Prometheus", ["api"]))
        self.assertEqual(state.get("nestor", 7)["session_id"], "")
        self.turn("now the reports", "ok")
        prompt, session = self.launcher.calls[-1]
        self.assertFalse(session)                                                 # a new session, not a resume
        self.assertIn("This is a fresh session on this idea", prompt)
        self.assertIn("- Plan v1: Build it Issues: agaia-5001 Do api; aprom-5002 Do ui", prompt)
        self.assertIn("from the request that led to plan v1", prompt)
        self.assertIn("Engineer: go", prompt)                                     # the exchange that made the plan
        self.assertNotIn("long talk", prompt)                                     # older talk stays in Gaia
        self.assertIn("gaia_get_idea", prompt)
        self.assertIn("agaia-5001 (api), aprom-5002 (ui)", prompt)                # the approval note still comes
        self.assertTrue(prompt.rstrip().endswith("now the reports"))
        self.turn("and more", "fine")
        self.assertEqual(self.launcher.calls[-1], ("and more", "sess-1"))         # then it resumes as usual

    def test_a_partly_created_plan_is_not_listed_as_created(self):
        self.tracker.fail_on = "ui"
        self.approve(issue("api"), issue("ui", depends=["api"]))                 # agaia-5001 made, then it stops
        state.update("nestor", 7, session_id="")                                  # session lost anyway
        self.turn("what now", "ok")
        prompt = self.launcher.calls[-1][0]
        self.assertNotIn("Plans created from this idea", prompt)
        self.assertNotIn("led to plan", prompt)
        self.assertIn("Engineer: go", prompt)

    def test_the_latest_of_several_created_plans_anchors_the_history(self):
        self.approve(issue("api"))
        self.turn("more", "chat")
        for n in range(HISTORY + 3):
            self.turn(f"talk {n}", "sure")
        self.turn("next plan", block(issue("ui", "A Prometheus"), summary="Then the UI"))
        second = self.client.plans[-1]["id"]
        self.client.set_plan_status(second, "approved")
        self.worker.handle(("approve", 7, second))
        self.turn("after", "ok")
        prompt = self.launcher.calls[-1][0]
        self.assertLess(prompt.index("- Plan v1: Build it Issues: agaia-5001 Do api"),
                        prompt.index("- Plan v2: Then the UI Issues: aprom-5002 Do ui"))
        self.assertIn("from the request that led to plan v2", prompt)
        self.assertIn("Engineer: next plan", prompt)
        self.assertNotIn("talk 0", prompt)
        self.assertIn("gaia_get_idea", prompt)

    def test_history_without_the_proposal_is_not_labelled_as_since_a_plan(self):
        before = [{"id": n, "role": "user" if n % 2 else "agent", "body": str(n)} for n in range(1, 31)]
        kept, anchored, cut = history_since(before, [{"id": 999, "version": 1}])
        self.assertEqual((len(kept), anchored, cut), (HISTORY, False, True))
        self.assertEqual(kept[-1]["body"], "30")

    def test_a_plan_line_shows_the_decisions(self):
        made = [{"key": "k", "number": 1, "project_code": "adt"}]
        body = {"summary": "S", "decisions": ["Use A.", "Not B: slower."], "issues": [{"key": "k", "subject": "Do k"}]}
        self.assertEqual(plan_line({"version": 2, "body": body, "issues": made}),
                         "- Plan v2: S Decisions: Use A.; Not B: slower. Issues: adt-1 Do k")
        body["decisions"] = "bad"
        self.assertNotIn("Decisions", plan_line({"version": 2, "body": body, "issues": made}))
        body["decisions"] = ["x" * 400, 5, " ", "ok"] + ["d"] * 9
        line = plan_line({"version": 2, "body": body, "issues": made})
        self.assertIn("Decisions: " + "x" * 300 + "; ok; d; d; d; d Issues:", line)

    def test_a_plan_line_survives_odd_shapes(self):
        self.assertEqual(plan_line({"version": 3, "body": None, "issues": [{"key": "x", "number": 9}]}),
                         "- Plan v3:  Issues: ?-9 x")
        self.assertEqual(plan_line({"version": 1, "body": {"summary": 5, "issues": "bad"},
                                    "issues": [{"key": "k", "number": 1, "project_code": "adt"}]}),
                         "- Plan v1:  Issues: adt-1 k")
        long = plan_line({"version": 1, "body": {"summary": "s", "issues": [{"key": "k", "subject": "y" * 500}]},
                          "issues": [{"key": "k", "number": 1, "project_code": "adt"}]})
        self.assertEqual(long, "- Plan v1: s Issues: adt-1 " + "y" * 120)

    def test_a_failed_approval_keeps_the_session(self):
        self.tracker.fail_on = "ui"
        self.approve(issue("api"), issue("ui", depends=["api"]))
        self.assertEqual(state.get("nestor", 7)["session_id"], "sess-1")


class KnowledgeMapTest(TempDb):
    """D-004: memory is only written from a real turn; a replay works on a copy of the knowledge map."""

    def setUp(self):
        super().setUp()
        self.agent = make_agent(extra={"knowledgeMap": "state/map.md"})
        self.live = self.tmp / "state" / "map.md"
        self.live.parent.mkdir()
        self.live.write_bytes(b"# Map\nnotes\n")
        patcher = mock.patch.object(setup, "WORKSPACE", self.tmp)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_normal_turn_gets_the_live_path(self):
        self.assertEqual(setup.knowledge_map(self.agent), self.live)

    def test_a_replay_gets_a_copy_and_the_live_map_is_untouched(self):
        copy = self.tmp / "out" / "map.md"
        before = self.live.stat().st_mtime_ns
        self.assertEqual(setup.knowledge_map(self.agent, replay_copy=copy), copy)
        copy.write_text("a note about a conversation that never happened", encoding="utf-8")
        self.assertEqual(self.live.read_bytes(), b"# Map\nnotes\n")
        self.assertEqual(self.live.stat().st_mtime_ns, before)

    def test_a_replay_without_a_live_map_creates_none(self):
        self.live.unlink()
        copy = self.tmp / "out" / "map.md"
        setup.knowledge_map(self.agent, replay_copy=copy)
        self.assertEqual(copy.read_text(encoding="utf-8"), setup.MAP_TEMPLATE)
        self.assertFalse(self.live.exists())

    def test_a_replay_agent_edits_only_the_copy_and_reads_gaia(self):
        agent = make_agent(extra={"knowledgeMap": "state/map.md"}, allowed_tools=[
            "Read", "Edit(state/map.md)", "mcp__gaia__gaia_get_idea", "mcp__gaia__gaia_create_issue"])
        copy = self.tmp / "out" / "map.md"
        self.assertEqual(replay.replay_agent(agent, copy).allowed_tools,
                         ["Read", "Edit(out/map.md)", "mcp__gaia__gaia_get_idea"])

    def test_the_replay_client_cuts_the_history_and_keeps_writes_to_itself(self):
        inner = FakeClient()
        inner.add_idea()
        for text in ("one", "two", "three"):
            inner.say(7, text)
        client = replay.ReplayClient(inner, upto=2)
        self.assertEqual([m["body"] for m in client.idea(7)["messages"]], ["one", "two"])
        client.post(7, "agent", "reply")
        client.add_plan(7, "{}")
        self.assertEqual(len(inner.messages), 3)
        self.assertEqual(inner.plans, [])
        self.assertEqual([w["write"] for w in client.writes], ["post", "plan"])
        with self.assertRaises(TalosError):
            client.set_state(7, "working")


class ReplayTurnTest(TempDb):
    def setUp(self):
        super().setUp()
        self.agent = make_agent()
        self.inner, self.launcher = FakeClient(), FakeLauncher()
        self.inner.add_idea()
        self.inner.say(7, "Issues that repeat weekly")
        self.client = replay.ReplayClient(self.inner)
        self.conv = replay.ReplayConversation(self.agent, self.client, FakeProgress(), self.launcher, FakeKb(), lambda: PROJECTS,
                                              Path("map.md"), milestones=MILESTONES.get, renderer=FakeRenderer())

    def test_a_replay_turn_leaves_the_idea_state_and_gaia_alone(self):
        state.update("nestor", 7, session_id="live", session_cost_usd=1.5, answered_upto=0)
        before = state.get("nestor", 7)
        self.launcher.replies.append("Questions first.")
        self.assertTrue(self.conv.replay_turn(7))
        self.assertEqual(state.get("nestor", 7), before)
        self.assertEqual(self.launcher.calls[0][1], None)                  # a fresh session, not the live one
        self.assertEqual(len(self.inner.messages), 1)                      # nothing posted to Gaia
        self.assertEqual([w["write"] for w in self.client.writes], ["post"])

    def test_a_last_message_that_is_not_the_engineers_is_not_replayed(self):
        self.inner.post(7, "agent", "hello")
        self.assertFalse(self.conv.replay_turn(7))
        self.assertEqual(self.launcher.calls, [])

    def test_a_replay_agent_without_the_live_map_rule_is_refused(self):
        agent = make_agent(extra={"knowledgeMap": "state/map.md"}, allowed_tools=["Read", "Edit(state/**)"])
        with self.assertRaises(TalosError):
            replay.replay_agent(agent, Path("out/map.md"))


class FakeDownloads:
    def __init__(self, files):
        self.files, self.calls = files, []

    def download(self, upload_id):
        self.calls.append(upload_id)
        if upload_id not in self.files:
            raise RuntimeError("404")
        return self.files[upload_id]


class ImagesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.client = FakeDownloads({"u1": b"PNG-bytes"})
        self.images = Images(self.client, Path(self.tmp.name))

    def test_a_reference_is_downloaded_and_replaced_by_its_path(self):
        out = self.images.resolve("i7", "See ![shot.png](upload:u1) please")
        path = Path(self.tmp.name, "i7", "images", "u1.png")
        self.assertEqual(out, f'See [image "shot.png": {path.resolve().as_posix()}] please')
        self.assertEqual(path.read_bytes(), b"PNG-bytes")

    def test_an_image_is_downloaded_once(self):
        self.images.resolve("i7", "![a.png](upload:u1)")
        self.images.resolve("i7", "![a.png](upload:u1) again")
        self.assertEqual(self.client.calls, ["u1"])

    def test_a_failed_download_does_not_fail(self):
        out = self.images.resolve("i7", "x ![gone.jpg](upload:nope) y")
        self.assertEqual(out, 'x [image "gone.jpg" could not be downloaded] y')

    def test_the_prompt_carries_the_image_paths_in_new_messages_and_history(self):
        client = FakeClient()
        client.add_idea()
        client.say(7, "old ![a.jpg](upload:u1)")
        client.messages.append({"id": 2, "idea_id": 7, "role": "agent", "body": "ok"})
        client.say(7, "new ![b.png](upload:u1)")
        client.download = self.client.download
        conv = Conversation(make_agent(), client, None, None, None, lambda: PROJECTS, Path("map.md"),
                            images=self.images)
        data = client.idea(7)
        prompt = conv._prompt(data["idea"], data["messages"], data["messages"][2:], {}, [])
        self.assertNotIn("upload:", prompt)
        self.assertEqual(prompt.count("[image "), 2)


STATE = {"status": "Plan agreed.", "decisions": ["Weekly only."], "rejected": [{"option": "Cron", "why": "no cron"}],
         "open": ["Which day?"]}


def memory_block(state=None, lessons=()):
    return "```agent-memory\n" + json.dumps({"state": STATE if state is None else state, "lessons": list(lessons)}) + "\n```"


class FakeMemoryTool:
    def __init__(self, version=None, conflicts=0):
        self.calls, self.version, self.conflicts = [], version, conflicts

    def __call__(self, name, args):
        self.calls.append((name, args))
        if name == "get_agent_state":
            return {"exists": self.version is not None, "version": self.version}
        if name == "put_agent_state" and self.conflicts:
            self.conflicts -= 1
            self.version += 1
            raise RuntimeError("Version conflict: the working state changed")
        return {}


class MemoryBlockTest(FlowFixture):
    def setUp(self):
        super().setUp()
        self.tool = FakeMemoryTool(version=3)
        self.conv.memory = agent_memory.MemoryStore(self.tool, "u-1", "nestor")

    def writes(self):
        """The calls that change Gaia (reads of the state and the lessons aside)."""
        return [c for c in self.tool.calls if c[0] not in ("get_agent_state", "list_agent_lessons")]

    def written(self, name):
        return [a for n, a in self.tool.calls if n == name]

    def test_the_block_is_stripped_and_stored_with_lessons_as_candidates(self):
        lesson = {"kind": "preference", "text": "One issue per problem."}
        self.turn("go", "Answer\n" + memory_block(lessons=[lesson]))
        self.assertEqual(self.replies()[-1]["body"], "Answer")
        (put,) = self.written("put_agent_state")
        self.assertEqual((put["version"], put["subject_type"], put["subject_id"], put["session_id"]),
                         (3, "idea", "7", "sess-1"))
        self.assertEqual(json.loads(put["state"]), STATE)
        (added,) = self.written("add_agent_lesson")
        self.assertEqual((added["kind"], added["text"], added["subject_id"]), ("preference", lesson["text"], "7"))

    def test_a_new_state_is_written_without_a_version_and_a_conflict_is_reread_once(self):
        self.tool.version = None
        self.turn("go", memory_block())
        self.assertNotIn("version", self.written("put_agent_state")[0])
        self.tool.calls.clear()
        self.tool.version, self.tool.conflicts = 1, 1
        self.turn("again", memory_block())
        self.assertEqual([a.get("version") for a in self.written("put_agent_state")], [1, 2])

    def test_an_invalid_block_gets_one_correction_round(self):
        self.turn("go", "Answer\n" + memory_block(state={"status": ""}), memory_block())
        self.assertIn("agent-memory block", self.launcher.calls[1][0])
        self.assertEqual(self.replies()[-1]["body"], "Answer")
        self.assertEqual(len(self.written("put_agent_state")), 1)

    def test_a_second_failure_posts_the_reply_and_keeps_the_state(self):
        self.turn("go", "Answer\n" + memory_block(state={"status": ""}), memory_block(state={"open": 1}))
        self.assertEqual(self.replies()[-1]["body"], "Answer")
        self.assertEqual(self.writes(), [])

    def test_a_reply_without_a_block_writes_nothing(self):
        self.turn("go", "Answer")
        self.assertEqual((len(self.launcher.calls), self.writes()), (1, []))

    def test_memory_off_still_strips_the_block(self):
        self.conv.memory = None
        self.turn("go", "Answer\n" + memory_block())
        self.assertEqual(self.replies()[-1]["body"], "Answer")
        self.assertEqual(self.writes(), [])

    def test_limits(self):
        bad = dict(STATE, decisions=["x"] * 16, rejected=[{"option": "a"}], status="s" * 501)
        self.assertEqual(agent_memory.check(memory_block(bad).split("\n")[1])[0], None)
        _, error = agent_memory.check(json.dumps({"state": bad, "lessons": [{"kind": "x", "text": "t"}] * 4}))
        for part in ("status", "decisions", "rejected", "lessons"):
            self.assertIn(part, error)

    def test_a_failed_state_write_still_posts_the_reply_and_adds_the_lessons(self):
        self.tool.conflicts = 2
        lesson = {"kind": "practice", "text": "Ask early."}
        self.turn("go", "Answer\n" + memory_block(lessons=[lesson]))
        self.assertEqual(self.replies()[-1]["body"], "Answer")
        self.assertEqual(len(self.written("add_agent_lesson")), 1)


class FreshSessionTest(FlowFixture):
    """Contract sections 4 and 6: what a fresh session is given, and when a session is not resumed."""

    def setUp(self):
        super().setUp()
        self.calls = []

        def tool(name, args):
            self.calls.append(name)
            if name == "get_agent_state":
                return {"exists": True, "version": 1, "state": STATE}
            if name == "list_agent_lessons":
                return {"lessons": [{"text": "One issue per problem."}, {"text": "x" * 11990}, {"text": "late"}]}
            return {}
        self.conv.memory = agent_memory.MemoryStore(tool, "u-1", "nestor")

    def test_a_fresh_session_gets_the_lessons_and_the_working_state(self):
        self.turn("first", "one")
        state.update("nestor", 7, session_id="")
        self.turn("second", "two")
        prompt = self.launcher.calls[-1][0]
        self.assertIn("Status: Plan agreed.", prompt)
        self.assertIn("Decision: Weekly only.", prompt)
        self.assertIn("Rejected: Cron (no cron)", prompt)
        self.assertIn("Open: Which day?", prompt)
        self.assertLess(prompt.index("Status: Plan agreed."), prompt.index("Engineer: first"))

    def test_lessons_go_in_the_system_prompt_within_the_limit(self):
        text = self.conv.system_prompt()
        self.assertIn("- One issue per problem.", text)
        self.assertNotIn("x" * 11990, text)                                      # past 12,000 characters
        self.assertIn("- late", text)                                            # a shorter one is not dropped with it
        self.assertLessEqual(len(self.conv.memory.lessons()), agent_memory.LESSONS_CHARS)

    def test_the_latest_proposed_plan_is_listed_after_the_created_ones(self):
        plans = [{"id": "a", "version": 1, "status": "created", "body": {"summary": "Old"}, "issues": []},
                 {"id": "b", "version": 2, "status": "proposed",
                  "body": {"summary": "New", "issues": [{"key": "k", "subject": "Do it"}]}, "issues": []}]
        text = fresh_context([], plans, lambda b: b, None)
        self.assertIn("- Plan v2: New Issues: Do it", text)
        self.assertLess(text.index("Plan v1"), text.index("Plan v2"))
        old = [dict(plans[1], version=0)]
        self.assertNotIn("not yet created", fresh_context([], plans[:1] + old, lambda b: b, None))

    def test_a_resumed_session_does_not_reread_the_lessons(self):
        self.assertNotIn("One issue per problem.", self.conv.system_prompt(fresh=False))

    def test_a_malformed_end_time_does_not_block_the_resume(self):
        self.turn("first", "one")
        state.update("nestor", 7, last_ended_at="garbage")
        self.turn("second", "two")
        self.assertTrue(self.launcher.calls[-1][1])

    def test_a_session_idle_too_long_is_not_resumed(self):
        self.turn("first", "one")
        state.update("nestor", 7, last_ended_at=(datetime.now().astimezone() - timedelta(minutes=56)).isoformat())
        self.turn("second", "two")
        prompt, session = self.launcher.calls[-1]
        self.assertFalse(session)
        self.assertIn("This is a fresh session", prompt)

    def test_a_recent_session_is_resumed(self):
        self.turn("first", "one")
        state.update("nestor", 7, last_ended_at=(datetime.now().astimezone() - timedelta(minutes=10)).isoformat())
        self.turn("second", "two")
        self.assertEqual(self.launcher.calls[-1], ("second", "sess-1"))

    def test_a_session_that_peaked_too_high_is_not_resumed(self):
        self.turn("first", "one")
        with mock.patch("lib.runs.peak_context", return_value=150001):
            self.turn("second", "two")
        self.assertFalse(self.launcher.calls[-1][1])

    def test_settings_change_the_triggers(self):
        self.conv.agent.session = agent_spec.session_settings({"idleMinutes": 5, "resetOnCreatedPlan": False})
        self.turn("first", "one")
        state.update("nestor", 7, last_ended_at=(datetime.now().astimezone() - timedelta(minutes=6)).isoformat())
        self.turn("second", "two")
        self.assertFalse(self.launcher.calls[-1][1])
        self.turn("third", "three")
        self.conv.close_session(7)
        self.assertTrue(state.get("nestor", 7)["session_id"])                    # resetOnCreatedPlan: false

    def test_session_settings_defaults_and_bad_values(self):
        self.assertEqual(agent_spec.session_settings(None), agent_spec.SESSION_DEFAULTS)
        got = agent_spec.session_settings({"idleMinutes": "9", "maxContextTokens": -1, "resetOnCreatedPlan": 0})
        self.assertEqual(got, agent_spec.SESSION_DEFAULTS)


class FakeLessons:
    """gaia-mcp's lesson tools over a dict of rows, as list/add/update behave."""

    def __init__(self, rows):
        self.rows = {r["id"]: dict({"weight": 0, "mergedInto": None, "kind": "practice"}, **r) for r in rows}
        self.writes, self.next = [], 1

    def __call__(self, name, args):
        if name == "list_agent_lessons":
            return {"lessons": [dict(r) for r in self.rows.values() if r["status"] == args["status"]]}
        self.writes.append((name, args))
        if name == "add_agent_lesson":
            ref = {"type": args["subject_type"], "id": args["subject_id"]}
            same = next((r for r in self.rows.values() if r["status"] != "retired"
                         and r["text"].lower() == args["text"].lower()), None)
            if same:
                same["evidence"] = same["evidence"] + ([] if ref in same["evidence"] else [ref])
                return {"id": same["id"], "created": False}
            lesson_id, self.next = f"new{self.next}", self.next + 1
            self.rows[lesson_id] = {"id": lesson_id, "kind": args["kind"], "text": args["text"], "status": "candidate",
                                    "weight": 0, "mergedInto": None, "evidence": [ref]}
            return {"id": lesson_id, "created": True}
        if name == "update_agent_lesson":
            row = self.rows[args["lesson"]]
            row.update({k: v for k, v in args.items() if k in ("status", "weight")})
            if "merged_into" in args:
                row["mergedInto"] = args["merged_into"]
            return {}
        return {}


def lesson_rows(candidates, active=0):
    ev = lambda *ids: [{"type": "idea", "id": i} for i in ids]  # noqa: E731
    return ([{"id": f"c{n}", "text": f"Candidate {n}.", "status": "candidate", "evidence": ev(str(n))}
             for n in range(candidates)]
            + [{"id": f"a{n}", "text": f"Active {n}.", "status": "active", "weight": 2, "evidence": ev("a", "b")}
               for n in range(active)])


def lesson_set(*items):
    return "Done.\n```lesson-set\n" + json.dumps({"lessons": list(items)}) + "\n```"


class ConsolidationTest(FlowFixture):
    """Contract section 5: consolidating an agent's lessons when candidates pile up."""

    def setUp(self):
        super().setUp()
        self.lessons = FakeLessons(lesson_rows(10, active=2))
        self.consolidator = consolidation.Consolidator(self.lessons, "u-1", self.agent, self.launcher)

    def consolidate(self, reply):
        self.launcher.replies.append(reply)
        return self.consolidator.after_write()

    def status(self, lesson_id):
        row = self.lessons.rows[lesson_id]
        return row["status"], row["weight"], row["mergedInto"]

    def test_the_trigger(self):
        rows = lesson_rows(9, active=3)
        self.assertFalse(consolidation.due(rows))
        self.assertTrue(consolidation.due(lesson_rows(10)))
        self.assertTrue(consolidation.due(rows + [{"status": "active", "text": "x" * 16000}]))
        self.assertFalse(consolidation.due([{"status": "active", "text": "x" * 17000}]))   # nothing to consolidate
        self.consolidator.tool = FakeLessons(rows)
        self.assertFalse(self.consolidator.after_write())
        self.assertEqual(self.launcher.calls, [])

    def test_a_run_has_no_subject_and_no_tools_and_sees_every_lesson(self):
        self.consolidate(lesson_set({"keep": "a0"}))
        (text, session), = self.launcher.calls
        self.assertTrue(self.launcher.bare)
        self.assertIsNone(session)
        self.assertIn('"id": "c9"', text)
        self.assertIn('"id": "a1", "kind": "practice", "status": "active", "weight": 2, "evidence": 2', text)

    def test_kept_merged_and_untaken_lessons(self):
        merged = {"kind": "mistake", "text": "Never bundle fixes.", "merges": ["c0", "c1", "a1"]}
        self.assertTrue(self.consolidate(lesson_set({"keep": "a0"}, {"keep": "c2"}, merged)))
        self.assertEqual(self.status("a0"), ("active", 3, None))
        self.assertEqual(self.status("c2"), ("active", 1, None))
        new = self.lessons.rows["new1"]
        self.assertEqual((new["status"], new["weight"], new["kind"]), ("active", 3, "mistake"))
        self.assertEqual([e["id"] for e in new["evidence"]], ["0", "1", "a", "b"])
        for lesson_id in ("c0", "c1", "a1"):
            self.assertEqual(self.status(lesson_id), ("retired", lesson_id == "a1" and 2 or 0, "new1"))
        self.assertEqual(self.status("c5"), ("retired", 0, None))
        self.assertEqual(sorted(r["id"] for r in self.lessons.rows.values() if r["status"] == "active"),
                         ["a0", "c2", "new1"])

    def test_a_merge_that_keeps_one_text_is_not_retired(self):
        self.consolidate(lesson_set({"kind": "practice", "text": "candidate 0.", "merges": ["c0", "c1"]}))
        self.assertEqual(self.status("c0"), ("active", 1, None))
        self.assertEqual(self.status("c1"), ("retired", 0, "c0"))

    def test_an_invalid_or_failed_run_changes_nothing(self):
        for reply in ("No block.", lesson_set(), lesson_set({"keep": "zz"}), lesson_set({"keep": "c0"}, {"keep": "c0"}),
                      lesson_set({"kind": "practice", "text": "Invented.", "merges": []}),
                      lesson_set({"kind": "other", "text": "t", "merges": ["c0"]}),
                      lesson_set({"keep": ["c0"]}), "```lesson-set\n{nope\n```"):
            self.consolidator.retry_at = 0
            self.assertFalse(self.consolidate(reply), reply)
        self.consolidator.retry_at = 0
        self.launcher.replies.append("x")
        with mock.patch.object(self.launcher, "start", side_effect=RuntimeError("claude missing")):
            self.assertFalse(self.consolidator.after_write())
        self.assertEqual(self.lessons.writes, [])

    def test_a_failure_waits_for_more_candidates_before_the_next_run(self):
        self.assertFalse(self.consolidate("No block."))
        self.assertFalse(self.consolidate(lesson_set({"keep": "a0"})))
        self.assertEqual(len(self.launcher.calls), 1)
        self.lessons.rows.update({r["id"]: dict(r, weight=0, mergedInto=None, kind="practice")
                                  for r in lesson_rows(15) if r["id"] not in self.lessons.rows})
        self.assertTrue(self.consolidator.after_write())
        self.assertEqual(self.status("a0"), ("active", 3, None))

    def test_lessons_changed_during_the_run_are_not_overwritten(self):
        def start(*args, **kwargs):
            self.lessons.rows["a0"]["status"] = "retired"          # the engineer retires it meanwhile
            return original(*args, **kwargs)
        original = self.launcher.start
        with mock.patch.object(self.launcher, "start", side_effect=start):
            self.assertFalse(self.consolidate(lesson_set({"keep": "a0"})))
        self.assertEqual(self.lessons.writes, [])

    def test_a_merge_may_not_repeat_a_lesson_it_does_not_merge(self):
        rows = lesson_rows(3)
        for item in ({"kind": "practice", "text": "CANDIDATE  2.", "merges": ["c0", "c1"]},):
            with self.assertRaisesRegex(ValueError, "repeats c2"):
                consolidation.parse(lesson_set(item), rows)
        twice = [{"kind": "practice", "text": "Same.", "merges": [i]} for i in ("c0", "c1")]
        with self.assertRaisesRegex(ValueError, "another new lesson"):
            consolidation.parse(lesson_set(*twice), rows)

    def test_evidence_add_agent_lesson_cannot_take_is_dropped(self):
        rows = [{"id": "c0", "text": "t", "status": "candidate", "evidence": [{"type": "doc", "id": "1"}]}]
        with self.assertRaisesRegex(ValueError, "no evidence"):
            consolidation.parse(lesson_set({"kind": "practice", "text": "t2", "merges": ["c0"]}), rows)

    def test_the_new_set_is_limited_to_the_lessons_a_session_loads(self):
        rows = [{"id": f"c{n}", "text": "x" * 300, "status": "candidate", "evidence": [{"type": "idea", "id": "1"}]}
                for n in range(41)]
        reply = lesson_set(*[{"keep": r["id"]} for r in rows])
        with self.assertRaisesRegex(ValueError, "at most 12000"):
            consolidation.parse(reply, rows)

    def test_merged_lessons_without_evidence_are_refused(self):
        rows = [{"id": "c0", "text": "t", "status": "candidate", "evidence": []}]
        with self.assertRaisesRegex(ValueError, "no evidence"):
            consolidation.parse(lesson_set({"kind": "practice", "text": "t2", "merges": ["c0"]}), rows)

    def test_a_turn_with_new_lessons_consolidates_after_the_reply(self):
        tool = FakeMemoryTool(version=1)

        def both(name, args):
            return self.lessons(name, args) if "lesson" in name else tool(name, args)
        self.conv.memory = agent_memory.MemoryStore(both, "u-1", "nestor")
        self.conv.consolidator = consolidation.Consolidator(both, "u-1", self.agent, self.launcher)
        lesson = {"kind": "practice", "text": "Ask early."}
        self.turn("go", "Answer\n" + memory_block(lessons=[lesson]), lesson_set({"keep": "a0"}))
        self.assertEqual(self.replies()[-1]["body"], "Answer")
        self.assertEqual(len(self.launcher.calls), 2)
        self.assertEqual(self.status("a0"), ("active", 3, None))
        consolidated = next(r for r in run_log.recent() if r["summary"] == "Lesson consolidation")
        self.assertEqual(consolidated["session_id"], "sess-1")    # the session the launcher reported
        self.turn("again", "Answer\n" + memory_block())                 # no new candidates: not checked
        self.assertEqual(len(self.launcher.calls), 3)

    def test_the_bare_command_has_no_tools_and_no_mcp(self):
        cmd = stream.build_command("claude", self.agent, "m", "sys", mcp=Path("mcp.json"), new_session_id="s",
                                   bare=True)
        self.assertEqual(cmd[cmd.index("--tools") + 1], "")
        self.assertNotIn("--mcp-config", cmd)
        self.assertNotIn("--allowedTools", cmd)
        self.assertEqual(cmd[cmd.index("--max-turns") + 1], "1")


if __name__ == "__main__":
    unittest.main()
