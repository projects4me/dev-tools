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

from lib import apitester, cdp, look, lookserve  # noqa: E402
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


class CommandTest(unittest.TestCase):
    def test_no_browser_fails_with_a_clear_message_before_building(self):
        browser_mod = mock.Mock()
        config = mock.Mock(TalosError=RuntimeError, settings=lambda: {})
        browser_mod.find.side_effect = RuntimeError("no Chromium-based browser found")
        modules = {"ideas.browser": browser_mod, "config": config}
        args = mock.Mock(routes=["/"], signed_out=False)
        with mock.patch.object(look.screen, "talos_module", side_effect=modules.get), \
                mock.patch.object(look, "build") as build, \
                self.assertRaisesRegex(AiError, "no Chromium-based browser"):
            look.cmd_look(args)
        build.assert_not_called()

    def test_a_failed_build_names_the_checkout(self):
        with mock.patch.object(look, "run", side_effect=AiError("exit 1")), \
                self.assertRaisesRegex(AiError, "build of /src failed"):
            look.build("/src", "/dist")


if __name__ == "__main__":
    unittest.main()
