"""Unit tests for `ai look` (lib/look.py, lib/lookserve.py, lib/cdp.py) without a browser or Docker.
Run: python -m unittest discover -s tests"""

import json
import socket
import struct
import sys
import tempfile
import unittest
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import apitester, cdp, look, lookscroll, lookserve  # noqa: E402
from lib.common import AiError  # noqa: E402

CONFIG = {"modulePrefix": "prometheus", "api": {"host": "https://api.local", "clientId": "app", "clientSecret": "s3"}}
INDEX = ('<!DOCTYPE html><html><head><meta charset="utf-8">'
         f'<meta name="prometheus/config/environment" content="{urllib.parse.quote(json.dumps(CONFIG))}">'
         '<script>/* theme boot */</script></head><body></body></html>')


class ArgumentsTest(unittest.TestCase):
    def test_the_command_takes_routes_and_signed_out(self):
        import ai
        args = ai.build_parser().parse_args(["look", "prometheus", "/app/x", "app/y", "--signed-out"])
        self.assertEqual((args.repo, args.routes, args.signed_out), ("prometheus", ["/app/x", "app/y"], True))
        self.assertIs(args.func, look.cmd_look)

    def test_scroll_positions_and_container_are_optional(self):
        import ai
        args = ai.build_parser().parse_args(["look", "prometheus", "/app/x"])
        self.assertEqual((args.scroll, args.scroll_container), (None, None))
        args = ai.build_parser().parse_args(["look", "prometheus", "/app/x", "--scroll", "top,bottom",
                                             "--scroll-container", ".feed"])
        self.assertEqual((args.scroll, args.scroll_container), ("top,bottom", ".feed"))

    def test_only_prometheus_and_at_least_one_route(self):
        import ai
        for argv in (["look", "gaia", "/x"], ["look", "prometheus"]):
            with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
                ai.build_parser().parse_args(argv)

    def test_routes_get_a_leading_slash_and_lose_duplicates(self):
        self.assertEqual(look.parse_routes([" app/x ", "/app/x", "/"]), ["/app/x", "/"])

    def test_a_url_or_an_empty_route_is_refused(self):
        for bad in ("https://app.local-projects4.me/app", "  "):
            with self.assertRaises(AiError):
                look.parse_routes([bad])


class PathsTest(unittest.TestCase):
    def test_slugs(self):
        self.assertEqual(look.slug("/"), "home")
        self.assertEqual(look.slug("/app/project/adt/issue/5593?tab=a"), "app-project-adt-issue-5593-tab-a")

    def test_every_route_gets_each_width_and_theme_with_before_after_and_pair(self):
        base = Path(tempfile.gettempdir()) / "look"
        found = look.shots(["/app/x"], base)
        self.assertEqual([(s["width"], s["theme"]) for s in found],
                         [(w, t) for w, _ in look.SIZES for t in look.THEMES])
        first = found[0]
        self.assertEqual((first["width"], first["height"]), (390, 844))
        self.assertEqual(first["before"], base / "app-x" / "390-light-before.png")
        self.assertEqual(first["after"], base / "app-x" / "390-light-after.png")
        self.assertEqual(first["pair"], base / "app-x" / "390-light-pair.png")

    def test_scroll_positions_get_one_shot_each_named_by_position(self):
        base = Path("out")
        found = look.shots(["/app/x"], base, ("top", "bottom"))
        self.assertEqual(len(found), len(look.SIZES) * len(look.THEMES) * 2)
        self.assertEqual([(s["width"], s["theme"], s["position"]) for s in found[:2]],
                         [(390, "light", "top"), (390, "light", "bottom")])
        self.assertEqual(found[1]["after"], base / "app-x" / "390-light-bottom-after.png")
        self.assertEqual(found[1]["pair"], base / "app-x" / "390-light-bottom-pair.png")
        self.assertIsNone(look.shots(["/app/x"], base)[0]["position"])

    def test_every_position_of_a_route_width_and_theme_shares_one_page_load(self):
        found = look.shots(["/a", "/b"], Path("out"), ("top", "middle", "bottom"))
        loads = look.page_loads(found)
        self.assertEqual(len(loads), 2 * len(look.SIZES) * len(look.THEMES))
        self.assertEqual([s["position"] for s in loads[0]], ["top", "middle", "bottom"])
        self.assertEqual({(s["route"], s["width"], s["theme"]) for s in loads[0]}, {("/a", 390, "light")})

    def test_routes_with_the_same_slug_get_their_own_folder(self):
        found = look.shots(["/a/b", "/a-b"], Path("out"))
        self.assertEqual({s["pair"].parent.name for s in found}, {"a-b", "a-b-2"})

    def test_out_dir_is_per_run_workspace(self):
        with mock.patch.object(look, "run_workspace", return_value=Path("/w/.runs/issue-7")):
            self.assertEqual(look.out_dir(), look.STATE_DIR / "look" / "issue-7")
        with mock.patch.object(look, "run_workspace", return_value=None):
            self.assertEqual(look.out_dir(), look.STATE_DIR / "look" / "workspace")


class SessionTest(unittest.TestCase):
    def test_session_is_the_oauth2_shape_without_the_refresh_token(self):
        data = look.session({"access_token": "a", "refresh_token": "r", "expires_in": 3600}, now=100)
        self.assertEqual(data, {"authenticated": {"authenticator": "authenticator:oauth2", "access_token": "a",
                                                  "expires_in": 3600, "expires_at": 3700000}})

    def test_sign_in_uses_the_builds_api_host_and_client_and_reads_the_timezone(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "index.html").write_text(INDEX, encoding="utf-8")
            with mock.patch.object(apitester, "login", return_value=("https://api.local", {"access_token": "t"})) \
                    as login, mock.patch.object(apitester, "get_json",
                                                return_value={"data": {"attributes": {"timezone": "Asia/Karachi"}}}):
                data, timezone = look.sign_in(Path(tmp))
        login.assert_called_once_with("dev", client=("app", "s3"), base="https://api.local")
        self.assertEqual(data["authenticated"]["access_token"], "t")
        self.assertEqual(timezone, "Asia/Karachi")

    def test_sign_in_without_a_timezone_still_signs_in(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "index.html").write_text(INDEX, encoding="utf-8")
            with mock.patch.object(apitester, "login", return_value=("b", {"access_token": "t"})), \
                    mock.patch.object(apitester, "get_json", side_effect=AiError("404")):
                self.assertIsNone(look.sign_in(Path(tmp))[1])

    def test_a_build_without_an_index_fails_with_a_message(self):
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(AiError):
            look.sign_in(Path(tmp))


class LoginTest(unittest.TestCase):
    def login(self, form, **kwargs):
        with mock.patch.object(apitester, "_credentials", return_value=("https://shared/", dict(form))), \
                mock.patch.object(apitester, "_post_form", return_value=(200, '{"access_token": "t"}')) as post:
            base, grant = apitester.login("dev", **kwargs)
        return base, grant, post.call_args[0]

    def test_another_client_and_gaia_replace_the_configured_ones(self):
        base, grant, (url, form) = self.login({"grant_type": "password", "client_id": "mcp", "client_secret": "x"},
                                              client=("app", "s3"), base="https://api.local/")
        self.assertEqual((base, url), ("https://api.local", "https://api.local/api/v1/token"))
        self.assertEqual((form["client_id"], form["client_secret"]), ("app", "s3"))
        self.assertEqual(grant, {"access_token": "t"})

    def test_another_client_needs_a_password_grant(self):
        with self.assertRaises(AiError):
            self.login({"grant_type": "client_credentials"}, client=("app", "s3"))

    def test_missing_credentials_and_an_unreachable_gaia_fail_with_a_message(self):
        with mock.patch.object(apitester, "_credentials", side_effect=FileNotFoundError("gaia-mcp.env")), \
                self.assertRaises(AiError):
            apitester.login("dev")
        with mock.patch.object(apitester, "_credentials", return_value=("https://x", {"grant_type": "password"})), \
                mock.patch.object(apitester, "_post_form", side_effect=OSError("refused")), \
                self.assertRaisesRegex(AiError, "can't reach Gaia"):
            apitester.login("dev")


class PairTest(unittest.TestCase):
    def test_the_pair_page_shows_before_then_after_under_their_captions(self):
        shot = {"width": 390, "height": 844, "before": Path("/t/b.png"), "after": Path("/t/a.png")}
        page = look.pair_page(shot, {"before": "before: origin/dev 1234", "after": "after: <branch>"})
        self.assertLess(page.index("b.png"), page.index("a.png"))
        self.assertIn("after: &lt;branch&gt;", page)
        self.assertEqual(look.pair_size(shot), (2 * 390 + look.GAP, 844 + look.CAPTION))

    def test_a_scrolled_pair_names_its_position_in_both_captions(self):
        shot = {"width": 390, "height": 844, "position": "bottom", "before": Path("/t/b.png"),
                "after": Path("/t/a.png")}
        page = look.pair_page(shot, {"before": "before: dev", "after": "after: x"})
        self.assertIn("before: dev, scrolled to the bottom", page)
        self.assertIn("after: x, scrolled to the bottom", page)


class ScrollTest(unittest.TestCase):
    def test_positions_keep_their_order_without_duplicates(self):
        self.assertEqual(lookscroll.parse_positions(" Bottom, top,bottom,"), ("bottom", "top"))
        self.assertEqual(lookscroll.parse_positions(None), ())

    def test_an_unknown_or_empty_position_is_refused(self):
        for bad in ("top,left", " , "):
            with self.assertRaises(AiError):
                lookscroll.parse_positions(bad)

    def test_the_script_carries_the_position_and_selector_as_json(self):
        js = lookscroll.script("middle", '.feed[data-x="1"]')
        self.assertIn('position = "middle"', js)
        self.assertIn(json.dumps('.feed[data-x="1"]'), js)
        self.assertIn("selector = null", lookscroll.script("top"))
        with self.assertRaises(ValueError):
            lookscroll.script("left")

    def test_check_keeps_the_container_flags_and_fails_on_an_invalid_selector(self):
        self.assertEqual(lookscroll.check({"container": "div.a", "scrollTop": 5, "scrollable": True}, None),
                         {"container": "div.a", "scrollable": True, "fallback": False})
        with self.assertRaisesRegex(AiError, r"'x\[' is not a valid CSS selector"):
            lookscroll.check({"error": "is not a valid CSS selector"}, "x[")


class StableTest(unittest.TestCase):
    def page(self, values, waits):
        page = mock.Mock()
        page.evaluate.side_effect = list(values)
        page.wait.side_effect = list(waits)
        return page

    def test_a_step_is_redone_while_its_result_changes(self):
        page = self.page([{"top": 100}, {"top": 300}, {"top": 300}], [True, True])
        self.assertEqual(cdp.run_until_stable(page, "js", True), (True, {"top": 300}))
        self.assertEqual(page.evaluate.call_count, 3)

    def test_rounds_are_capped(self):
        page = self.page([{"top": n} for n in range(10)], [True] * 10)
        self.assertEqual(cdp.run_until_stable(page, "js", True, rounds=2), (True, {"top": 2}))

    def test_an_unsettled_page_is_not_waited_for_again(self):
        page = self.page([{"top": 1}], [])
        self.assertEqual(cdp.run_until_stable(page, "js", False), (False, {"top": 1}))
        page.wait.assert_not_called()

    def test_a_step_that_never_settles_is_reported(self):
        page = self.page([{"top": 1}], [False])
        self.assertEqual(cdp.run_until_stable(page, "js", True), (False, {"top": 1}))


class TakeTest(unittest.TestCase):
    def take(self, found, results, container=None):
        calls = []

        def shoot(browser_mod, browser, url, steps, width, height, timezone=None):
            calls.append((url, steps, width))
            return results(url, steps)

        bases = {(side, theme): f"http://{side}-{theme}" for side in look.SIDES for theme in look.THEMES}
        with mock.patch.object(look, "shoot_route", side_effect=shoot), mock.patch.object(look, "join_pair"):
            out = look.take(found, bases, {}, None, None, container=container)
        return out, calls

    def test_each_load_shoots_its_positions_with_their_scripts_and_reports_the_container(self):
        found = look.shots(["/a"], Path("out"), ("top", "bottom"))
        (slow, scrolled), calls = self.take(found, lambda url, steps: [
            (True, {"container": "div.feed", "scrollTop": 0, "scrollable": True}) for _ in steps])
        self.assertEqual(len(calls), len(look.SIZES) * len(look.THEMES) * len(look.SIDES))
        url, steps, width = calls[0]
        self.assertEqual((url, width), ("http://before-light/a", 390))
        self.assertEqual([png.name for png, _ in steps], ["390-light-top-before.png", "390-light-bottom-before.png"])
        self.assertIn('position = "bottom"', steps[1][1])
        self.assertEqual(slow, [])
        self.assertEqual(scrolled[0], {"route": "/a", "width": 390, "side": "before", "container": "div.feed",
                                       "scrollable": True, "fallback": False})

    def test_unscrolled_shots_run_no_script_and_report_no_container(self):
        found = look.shots(["/a"], Path("out"))
        (slow, scrolled), calls = self.take(found, lambda url, steps: [(url.startswith("http://after"), None)])
        self.assertEqual({step[1] for _, steps, _ in calls for step in steps}, {None})
        self.assertEqual(scrolled, [])
        self.assertEqual(len(slow), len(found))          # every 'before' shot was still loading
        self.assertTrue(all(png.name.endswith("-before.png") for png in slow))

    def test_an_invalid_selector_fails_the_run(self):
        found = look.shots(["/a", "/b"], Path("out"), ("top",))
        with self.assertRaisesRegex(AiError, r"--scroll-container 'div\[' is not a valid CSS selector"):
            self.take(found, lambda url, steps: [(True, {"error": "is not a valid CSS selector"})], container="div[")

    def test_a_selector_missing_on_one_side_falls_back_and_is_reported(self):
        found = look.shots(["/a"], Path("out"), ("top",))
        (_, scrolled), _ = self.take(found, lambda url, steps: [
            (True, {"container": "document" if "before" in url else "div.new", "scrollable": True,
                    "fallback": "before" in url}) for _ in steps], container=".new")
        report = look.containers_report(scrolled)
        self.assertIn("WARNING: --scroll-container matched nothing on /a 390px before; scrolled document instead",
                      report)
        self.assertFalse(any("after" in line and "WARNING" in line for line in report))

    def test_the_report_groups_widths_per_route_side_and_container(self):
        scrolled = [{"route": "/a", "width": w, "side": "after", "container": c}
                    for w, c in ((390, "div.feed"), (390, "div.feed"), (768, "document"), (1280, "document"))]
        self.assertEqual(look.containers_report(scrolled), ["/a after: div.feed (390px); document (768, 1280px)"])

    def test_a_container_that_does_not_scroll_is_warned_about_once_per_width(self):
        scrolled = [{"route": "/a", "width": 390, "side": "after", "container": "document", "scrollable": False}] * 3
        self.assertEqual(look.containers_report(scrolled), [
            "/a after: document (390px)",
            "WARNING: document does not scroll on /a 390px after: its positions look the same"])


class ServerTest(unittest.TestCase):
    def test_seed_script_goes_first_in_head(self):
        text = lookserve.seeded_index(INDEX, {"authenticated": {"access_token": "</script>"}}, "dark")
        head = text[text.index("<head>") + 6:]
        self.assertTrue(head.startswith("<script>localStorage.setItem(\"ember_simple_auth-session\""))
        self.assertNotIn("</script>\"", head.split("</script>", 1)[0])        # the token can't close the script
        self.assertIn('localStorage.setItem("p4m-theme", "dark")', text)

    def test_signed_out_removes_any_session(self):
        self.assertIn('localStorage.removeItem("ember_simple_auth-session")', lookserve.seed_script(None, "light"))

    def test_api_settings_come_from_the_config_meta_tag(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "index.html").write_text(INDEX, encoding="utf-8")
            self.assertEqual(lookserve.api_settings(Path(tmp)), ("https://api.local", "app", "s3"))
            Path(tmp, "index.html").write_text("<html><head></head></html>", encoding="utf-8")
            with self.assertRaises(ValueError):
                lookserve.api_settings(Path(tmp))

    def test_serves_files_and_the_seeded_index_for_app_routes(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "index.html").write_text(INDEX, encoding="utf-8")
            Path(tmp, "assets").mkdir()
            Path(tmp, "assets", "app.js").write_text("js", encoding="utf-8")
            with lookserve.serving(Path(tmp), None, "dark") as base:
                self.assertTrue(base.startswith("http://127.0.0.1:"))
                with urllib.request.urlopen(base + "/app/project/adt/issue/1?tab=x", timeout=10) as r:
                    page = r.read().decode()
                with urllib.request.urlopen(base + "/assets/app.js", timeout=10) as r:
                    asset = r.read().decode()
        self.assertIn('"p4m-theme", "dark"', page)
        self.assertEqual(asset, "js")


class FramesTest(unittest.TestCase):
    def reader(self, data):
        buf = [data]

        def read(n):
            chunk, buf[0] = buf[0][:n], buf[0][n:]
            return chunk
        return read

    def test_client_frames_are_masked_and_decode_back(self):
        for size in (5, 300, 70000):
            payload = b"x" * size
            frame = cdp.encode_frame(payload, mask=b"\x01\x02\x03\x04")
            self.assertTrue(frame[1] & 0x80)
            self.assertEqual(cdp.decode_frame(self.reader(frame)), (True, 1, payload))

    def test_server_frames_are_unmasked(self):
        frame = struct.pack("!BB", 0x81, 2) + b"hi"
        self.assertEqual(cdp.decode_frame(self.reader(frame)), (True, 1, b"hi"))

    def test_websocket_handshake_and_messages_against_a_local_server(self):
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]

        import threading

        def serve():
            conn, _ = server.accept()
            conn.recv(4096)
            conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n\r\n"
                         + struct.pack("!BB", 0x89, 0)                   # a ping first
                         + struct.pack("!BB", 0x01, 3) + b"abc"          # then a message in two fragments
                         + struct.pack("!BB", 0x80, 3) + b"def")
            conn.recv(4096)                                              # the pong
            conn.close()
        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        ws = cdp.WebSocket(f"ws://127.0.0.1:{port}/devtools/page/1", timeout=5)
        try:
            self.assertEqual(ws.recv(5), "abcdef")
        finally:
            ws.close()
            thread.join(5)
            server.close()


class SettleTest(unittest.TestCase):
    def test_settled_needs_load_no_requests_and_a_quiet_network_and_dom(self):
        self.assertTrue(cdp.settled(True, set(), 0, 0, 2.0, quiet=1.5))
        self.assertFalse(cdp.settled(False, set(), 0, 0, 2.0, quiet=1.5))
        self.assertFalse(cdp.settled(True, {"1"}, 0, 0, 2.0, quiet=1.5))
        self.assertFalse(cdp.settled(True, set(), 1.0, 0, 2.0, quiet=1.5))
        self.assertFalse(cdp.settled(True, set(), 0, 1.0, 2.0, quiet=1.5))

    def test_requests_are_tracked_but_socket_io_polling_is_not(self):
        page = cdp.Page(ws=None)
        page.last_event = 0
        page._note({"method": "Network.requestWillBeSent",
                    "params": {"requestId": "1", "request": {"url": "https://api/x"}}})
        self.assertEqual(page.inflight, {"1"})
        page._note({"method": "Network.loadingFinished", "params": {"requestId": "1"}})
        self.assertEqual(page.inflight, set())
        page.last_event = 0
        page._note({"method": "Network.requestWillBeSent",
                    "params": {"requestId": "2", "request": {"url": "https://hermes/socket.io/?EIO=4"}}})
        page._note({"method": "Network.responseReceived", "params": {"requestId": "2"}})
        self.assertEqual((page.inflight, page.last_event), (set(), 0))
        page._note({"method": "Page.loadEventFired", "params": {}})
        self.assertTrue(page.loaded)


class ShootStepsTest(unittest.TestCase):
    def test_each_step_runs_its_script_settles_again_then_shoots(self):
        events = []

        class FakePage:
            def __init__(self, ws):
                self.waits = iter([True, True])

            def open(self, url, timezone=None):
                events.append(("open", url))

            def wait(self):
                events.append(("wait",))
                return next(self.waits)

            def evaluate(self, expression):
                events.append(("evaluate", expression))
                return {"container": "document"}

            def png(self):
                events.append(("png",))
                return b"png"

        browser_mod = mock.Mock(headless=lambda browser, w, h, profile: ["chrome"])
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(cdp.subprocess, "Popen"), \
                mock.patch.object(cdp, "devtools_port", return_value=1), \
                mock.patch.object(cdp, "page_socket", return_value="ws://x"), \
                mock.patch.object(cdp, "WebSocket"), mock.patch.object(cdp, "Page", FakePage):
            pngs = [Path(tmp) / "a.png", Path(tmp) / "b.png"]
            out = cdp.shoot_steps(browser_mod, "chrome", "http://x/", [(pngs[0], None), (pngs[1], "scroll()")],
                                  390, 844, tmp)
            self.assertEqual([p.read_bytes() for p in pngs], [b"png", b"png"])
        self.assertEqual(out, [(True, None), (True, {"container": "document"})])
        self.assertEqual(events, [("open", "http://x/"), ("wait",), ("png",), ("evaluate", "scroll()"), ("wait",),
                                  ("evaluate", "scroll()"), ("png",)])
        browser_mod.kill_tree.assert_called_once()


class CommandTest(unittest.TestCase):
    def test_no_browser_fails_with_a_clear_message_before_building(self):
        browser_mod = mock.Mock()
        config = mock.Mock(TalosError=RuntimeError, settings=lambda: {})
        browser_mod.find.side_effect = RuntimeError("no Chromium-based browser found")
        modules = {"ideas.browser": browser_mod, "config": config}
        args = mock.Mock(routes=["/"], signed_out=False, scroll=None, scroll_container=None)
        with mock.patch.object(look.screen, "talos_module", side_effect=modules.get), \
                mock.patch.object(look, "build") as build, \
                self.assertRaisesRegex(AiError, "no Chromium-based browser"):
            look.cmd_look(args)
        build.assert_not_called()

    def test_a_scroll_container_without_positions_is_refused_before_anything_runs(self):
        args = mock.Mock(routes=["/"], signed_out=False, scroll=None, scroll_container=".feed")
        with mock.patch.object(look.screen, "talos_module") as talos_module, \
                self.assertRaisesRegex(AiError, "--scroll-container needs --scroll"):
            look.cmd_look(args)
        talos_module.assert_not_called()

    def test_a_failed_build_names_the_checkout(self):
        with mock.patch.object(look, "run", side_effect=AiError("exit 1")), \
                self.assertRaisesRegex(AiError, "build of /src failed"):
            look.build("/src", "/dist")


if __name__ == "__main__":
    unittest.main()
