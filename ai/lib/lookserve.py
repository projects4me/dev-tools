"""The loopback HTTP server `ai look` opens a Prometheus build through: the build's files, and index.html for any
other path (the app routes in the browser), with a script first in its <head> that stores the session and the
theme in localStorage before the app boots. The browser then loads the route itself: `--screenshot` waits for the
page it was given, not for one it navigates to."""

import json
import os
import re
import threading
import urllib.parse
from contextlib import contextmanager
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SESSION_KEY = "ember_simple_auth-session"     # prometheus app/session-stores/local-storage.js
THEME_KEY = "p4m-theme"                       # prometheus app/services/theme.js THEME_STORAGE_KEY


def _script_json(value):
    """JSON safe inside a <script> element."""
    return json.dumps(value).replace("</", "<\\/")


def seed_script(session, theme):
    """Stores the session (None: signed out, any stored one removed) and the theme."""
    store = (f"localStorage.setItem({_script_json(SESSION_KEY)}, {_script_json(json.dumps(session))});"
             if session else f"localStorage.removeItem({_script_json(SESSION_KEY)});")
    return f"<script>{store}localStorage.setItem({_script_json(THEME_KEY)}, {_script_json(theme)});</script>"


def seeded_index(text, session, theme):
    """index.html with the seed script first in <head> (before the app's own theme boot script)."""
    m = re.search(r"<head[^>]*>", text, re.I)
    if not m:
        raise ValueError("index.html has no <head>")
    return text[:m.end()] + seed_script(session, theme) + text[m.end():]


def app_config(text):
    """The app's config/environment, from the meta tag ember-cli writes into index.html."""
    m = re.search(r'<meta name="[^"]*/config/environment" content="([^"]*)"', text)
    if not m:
        raise ValueError("index.html has no config/environment meta tag")
    return json.loads(urllib.parse.unquote(m.group(1)))


def api_settings(root):
    """(API host, OAuth client id, client secret) the build talks to and signs in with."""
    api = app_config((Path(root) / "index.html").read_text(encoding="utf-8")).get("api") or {}
    if not (api.get("host") and api.get("clientId") and api.get("clientSecret")):
        raise ValueError("the build's config lacks api.host, api.clientId or api.clientSecret")
    return api["host"], api["clientId"], api["clientSecret"]


def is_route(root, url_path):
    """True when a request path is an app route (no file of that name in the build), so index.html answers."""
    rel = urllib.parse.unquote(urllib.parse.urlsplit(url_path).path).lstrip("/")
    return not rel or not (Path(root) / rel).is_file()


class _Handler(SimpleHTTPRequestHandler):
    index = b""

    def do_GET(self):
        if not is_route(self.directory, self.path):
            super().do_GET()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(self.index)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(self.index)

    def log_message(self, format, *args):
        pass


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    # on Windows SO_REUSEADDR lets a second process bind a port in use
    allow_reuse_address = os.name != "nt"


@contextmanager
def serving(root, session, theme):
    """Serve the build in `root` on a free loopback port for the block, signed in with `session` (None: signed out)
    and in `theme`; yields its base URL."""
    text = (Path(root) / "index.html").read_text(encoding="utf-8")
    index = seeded_index(text, session, theme).encode("utf-8")
    handler = partial(type("LookHandler", (_Handler,), {"index": index}), directory=str(root))
    server = _Server(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
