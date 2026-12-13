"""A page in headless Chrome driven over the DevTools protocol, through a minimal standard-library WebSocket client:
open a URL, wait until the page has loaded and the network has been quiet, take a PNG.

`--screenshot` can't do this for an app: its virtual time runs ahead of real requests, so a page that loads its
data over the network is caught on its loading spinner."""

import base64
import json
import os
import socket
import struct
import subprocess
import time
import urllib.parse
import urllib.request
from pathlib import Path

QUIET = 1.5             # s without a network event before the page counts as settled
SETTLE_LIMIT = 45       # s a page gets in all; then it is shot as it is
START_LIMIT = 30        # s for the browser to open its DevTools port
STEP_ROUNDS = 3         # times a step's expression is redone while the page keeps changing under it
NETWORK_EVENTS = ("Network.requestWillBeSent", "Network.responseReceived", "Network.loadingFinished",
                  "Network.loadingFailed")
# Requests that never go quiet and don't change what is drawn: Socket.IO long-polling (Hermes) polls on and on, and
# keeps reconnecting when the page's origin isn't one it allows.
UNWATCHED = ("/socket.io/",)
DOM_SIGNATURE = ("document.getElementsByTagName('*').length + ':' + "
                 "(document.body ? document.body.innerText.length : 0)")


class CdpError(Exception):
    pass


# --- WebSocket frames (RFC 6455) ---------------------------------------------------------------------------------

def encode_frame(payload, opcode=1, mask=None):
    """One final client frame: clients must mask what they send."""
    mask = mask if mask is not None else os.urandom(4)
    size = len(payload)
    if size < 126:
        head = struct.pack("!BB", 0x80 | opcode, 0x80 | size)
    elif size < 1 << 16:
        head = struct.pack("!BBH", 0x80 | opcode, 0x80 | 126, size)
    else:
        head = struct.pack("!BBQ", 0x80 | opcode, 0x80 | 127, size)
    return head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload))


def decode_frame(read):
    """(final, opcode, payload) of the next frame; `read(n)` returns exactly n bytes."""
    b1, b2 = read(2)
    size = b2 & 0x7F
    if size == 126:
        size = struct.unpack("!H", read(2))[0]
    elif size == 127:
        size = struct.unpack("!Q", read(8))[0]
    mask = read(4) if b2 & 0x80 else None
    payload = read(size)
    if mask:
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return bool(b1 & 0x80), b1 & 0x0F, payload


class WebSocket:
    """A text WebSocket on loopback (the DevTools endpoint): no TLS, no extensions."""

    def __init__(self, url, timeout=30):
        parts = urllib.parse.urlsplit(url)
        self.sock = socket.create_connection((parts.hostname, parts.port or 80), timeout=timeout)
        self.buffer = b""
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET {parts.path or '/'} HTTP/1.1\r\nHost: {parts.netloc}\r\nUpgrade: websocket\r\n"
                           f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
                          .encode())
        while b"\r\n\r\n" not in self.buffer:
            self._fill()
        head, self.buffer = self.buffer.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise CdpError(f"DevTools refused the WebSocket: {head.splitlines()[0].decode(errors='replace')}")

    def _fill(self):
        chunk = self.sock.recv(1 << 16)
        if not chunk:
            raise CdpError("the browser closed the DevTools connection")
        self.buffer += chunk

    def _read(self, n):
        while len(self.buffer) < n:
            self._fill()
        data, self.buffer = self.buffer[:n], self.buffer[n:]
        return data

    def send(self, text):
        self.sock.sendall(encode_frame(text.encode("utf-8")))

    def recv(self, timeout):
        """The next text message, or None when none arrives within `timeout` seconds."""
        self.sock.settimeout(timeout)
        try:
            if not self.buffer:
                self._fill()
        except (socket.timeout, TimeoutError):
            return None
        self.sock.settimeout(30)       # a started frame is read to its end
        parts = []
        while True:
            final, opcode, payload = decode_frame(self._read)
            if opcode == 9:
                self.sock.sendall(encode_frame(payload, opcode=10))
                continue
            if opcode == 8:
                raise CdpError("the browser closed the DevTools connection")
            if opcode in (0, 1, 2):
                parts.append(payload)
            if final and opcode != 10:
                return b"".join(parts).decode("utf-8", "replace")

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


# --- the page ----------------------------------------------------------------------------------------------------

def settled(loaded, inflight, last_event, last_change, now, quiet=QUIET):
    """Whether a page is ready to shoot: its load event fired, no watched request is in flight, and for `quiet`
    seconds there was no network event and the page's DOM did not change (an app that boots slowly on a busy host
    shows an empty page for a while before its first request)."""
    return loaded and not inflight and now - last_event >= quiet and now - last_change >= quiet


class Page:
    """One page target of the browser, through its DevTools WebSocket."""

    def __init__(self, ws):
        self.ws, self.next_id = ws, 0
        self.loaded, self.last_event = False, time.monotonic()
        self.unwatched = set()      # request ids of UNWATCHED requests
        self.inflight = set()       # request ids of watched requests not finished yet

    def _note(self, message):
        method, params = message.get("method", ""), message.get("params") or {}
        if method == "Page.loadEventFired":
            self.loaded = True
            self.last_event = time.monotonic()
        if method not in NETWORK_EVENTS:
            return
        rid = params.get("requestId")
        if method == "Network.requestWillBeSent" and any(
                part in (params.get("request") or {}).get("url", "") for part in UNWATCHED):
            self.unwatched.add(rid)
        if rid in self.unwatched:
            return
        self.last_event = time.monotonic()
        if method == "Network.requestWillBeSent":
            self.inflight.add(rid)
        elif method in ("Network.loadingFinished", "Network.loadingFailed"):
            self.inflight.discard(rid)

    def dom_signature(self):
        """A cheap fingerprint of what the page shows: element count and text length."""
        result = self.call("Runtime.evaluate", expression=DOM_SIGNATURE, returnByValue=True)
        return (result.get("result") or {}).get("value")

    def call(self, method, timeout=60, **params):
        self.next_id += 1
        mine = self.next_id
        self.ws.send(json.dumps({"id": mine, "method": method, "params": params}))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            text = self.ws.recv(max(0.1, deadline - time.monotonic()))
            if text is None:
                continue
            message = json.loads(text)
            if message.get("id") == mine:
                if "error" in message:
                    raise CdpError(f"{method}: {message['error'].get('message', message['error'])}")
                return message.get("result", {})
            self._note(message)
        raise CdpError(f"{method}: no answer within {timeout}s")

    def wait(self, quiet=QUIET, limit=SETTLE_LIMIT, poll=0.5):
        """Read events, and fingerprint the DOM every `poll` seconds, until the page has settled; returns False when
        `limit` ran out first."""
        deadline = time.monotonic() + limit
        signature, last_change, next_poll = None, time.monotonic(), 0.0
        while time.monotonic() < deadline:
            now = time.monotonic()
            if self.loaded and now >= next_poll:
                next_poll = now + poll
                current = self.dom_signature()
                if current != signature:
                    signature, last_change = current, now
            if settled(self.loaded, self.inflight, self.last_event, last_change, time.monotonic(), quiet):
                return True
            text = self.ws.recv(0.2)
            if text is not None:
                self._note(json.loads(text))
        return False

    def open(self, url, timezone=None):
        self.call("Page.enable")
        self.call("Network.enable")
        if timezone:
            self.call("Emulation.setTimezoneOverride", timezoneId=timezone)
        self.loaded, self.last_event = False, time.monotonic()
        self.unwatched.clear()
        self.inflight.clear()
        self.call("Page.navigate", url=url)

    def evaluate(self, expression):
        """The value of a JavaScript expression in the page (JSON-serialisable values only)."""
        result = self.call("Runtime.evaluate", expression=expression, returnByValue=True)
        if result.get("exceptionDetails"):
            raise CdpError(f"script failed: {result['exceptionDetails'].get('text', 'exception')}")
        return (result.get("result") or {}).get("value")

    def png(self):
        return base64.b64decode(self.call("Page.captureScreenshot", format="png")["data"])


def run_until_stable(page, expression, loaded, rounds=STEP_ROUNDS):
    """Run `expression`, let the page settle, and run it again until it returns the same value (at most `rounds`
    times): a step that makes the page load more (a scroll to the bottom of a list that loads on scroll) is redone
    on the grown page. A page that never settled (`loaded` False) is not waited for again. Returns (settled, value)."""
    value = page.evaluate(expression)
    if not loaded:
        return False, value
    for _ in range(rounds):
        if not page.wait():
            return False, value
        again = page.evaluate(expression)
        if again == value:
            break
        value = again
    return True, value


def devtools_port(profile, proc, limit=START_LIMIT):
    """The port the browser wrote to <profile>/DevToolsActivePort."""
    path = Path(profile) / "DevToolsActivePort"
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise CdpError(f"the browser exited at start (exit {proc.returncode})")
        try:
            first = path.read_text(encoding="utf-8").splitlines()[0].strip()
            if first.isdigit():
                return int(first)
        except (OSError, IndexError):
            pass
        time.sleep(0.1)
    raise CdpError(f"the browser opened no DevTools port within {limit}s")


def page_socket(port):
    """The WebSocket URL of the browser's first page target."""
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=10) as resp:
        targets = json.loads(resp.read().decode("utf-8"))
    for target in targets:
        if target.get("type") == "page" and target.get("webSocketDebuggerUrl"):
            return target["webSocketDebuggerUrl"]
    raise CdpError("the browser has no page to drive")


def shoot(browser_mod, browser, url, png_path, width, height, workdir, extra=(), timezone=None):
    """Open `url` in a fresh headless browser at width x height (in `timezone`, an IANA name, when given), wait
    until it settles and write the PNG. Returns
    False when it was shot before it settled (still loading after SETTLE_LIMIT). The whole browser process tree is
    ended afterwards."""
    return shoot_steps(browser_mod, browser, url, [(png_path, None)], width, height, workdir, extra, timezone)[0][0]


def shoot_steps(browser_mod, browser, url, steps, width, height, workdir, extra=(), timezone=None):
    """Like `shoot`, but several shots of one page load: `steps` is [(png_path, expression or None)]. Before each
    shot its expression, if any, runs in the page (e.g. a scroll) and the page settles again. Returns
    [(settled, value)] per step: settled is False when that shot was taken before the page settled, value the
    expression's result (None without one)."""
    profile = Path(workdir) / "profile"
    cmd = [*browser_mod.headless(browser, width, height, profile), "--remote-debugging-port=0", *extra,
           "about:blank"]
    with open(Path(workdir) / "browser.log", "wb") as log:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                start_new_session=os.name != "nt")
        ws = None
        try:
            ws = WebSocket(page_socket(devtools_port(profile, proc)))
            page = Page(ws)
            page.open(url, timezone)
            loaded = page.wait()
            results = []
            for png_path, expression in steps:
                value, done = None, loaded
                if expression:
                    done, value = run_until_stable(page, expression, loaded)
                Path(png_path).write_bytes(page.png())
                results.append((done, value))
            return results
        except (OSError, ValueError) as e:
            raise CdpError(f"DevTools: {e}")
        finally:
            if ws:
                ws.close()
            browser_mod.kill_tree(proc)
