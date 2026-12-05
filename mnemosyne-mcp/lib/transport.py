"""One JSON-RPC message POSTed to Mnemosyne's streamable-HTTP MCP endpoint. The reply is JSON, or an SSE stream read
up to its single JSON-RPC response (Mnemosyne is stateless and sends no other messages)."""

import json
import ssl
import urllib.error
import urllib.request

ACCEPT = "application/json, text/event-stream"


class Unreachable(Exception):
    """No HTTP reply at all: Mnemosyne is down, the name doesn't resolve, TLS failed or the request timed out."""


class Reply:
    def __init__(self, status, message=None, text=""):
        self.status = status
        self.message = message      # the JSON-RPC message in the body, or None (empty body, not JSON)
        self.text = text            # the raw body, for an error message


class McpHttp:
    def __init__(self, url, ca_file=None, timeout=60.0):
        self.url = url.rstrip("/") + "/mcp"
        self.timeout = timeout
        # On Windows the default context also loads the system root store, where `p4m trust` puts its CA.
        self.ssl = ssl.create_default_context(cafile=ca_file or None)
        self.protocol_version = None    # the version agreed at initialize, sent on every later request

    def negotiated(self, initialize_response):
        """Record the protocol version the server agreed to in its initialize response."""
        self.protocol_version = (initialize_response.get("result") or {}).get("protocolVersion")

    def post(self, message, token):
        headers = {"Content-Type": "application/json", "Accept": ACCEPT, "Authorization": f"Bearer {token}"}
        if self.protocol_version:
            headers["MCP-Protocol-Version"] = self.protocol_version
        req = urllib.request.Request(self.url, data=json.dumps(message).encode("utf-8"), method="POST",
                                     headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=self.ssl) as resp:
                return self._reply(resp.status, resp.headers.get("Content-Type", ""), resp)
        except urllib.error.HTTPError as e:
            with e:
                return self._reply(e.code, e.headers.get("Content-Type", "") if e.headers else "", e)
        except (urllib.error.URLError, OSError) as e:
            raise Unreachable(f"Cannot reach Mnemosyne at {self.url}: {getattr(e, 'reason', None) or e}")

    @staticmethod
    def _reply(status, content_type, body):
        if content_type.split(";")[0].strip().lower() == "text/event-stream":
            return Reply(status, first_sse_message(body))
        text = body.read().decode("utf-8", "replace")
        try:
            message = json.loads(text) if text.strip() else None
        except ValueError:
            message = None
        return Reply(status, message, text)


def first_sse_message(stream):
    """The first SSE event whose data is a JSON-RPC response (has an id and a result or error), or None. Reads the
    stream line by line and stops there, so an open stream doesn't hang the bridge."""
    data = []
    for raw in stream:
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if line.startswith("data:"):
            data.append(line[5:].removeprefix(" "))
            continue
        if line or not data:
            continue    # event:, id:, retry:, comments; or a blank line with no data before it
        message, data = _response("\n".join(data)), []
        if message:
            return message
    return _response("\n".join(data)) if data else None     # a last event the stream closed without a blank line


def _response(data):
    try:
        message = json.loads(data)
    except ValueError:
        return None
    return message if is_response(message) else None


def is_response(message):
    """A JSON-RPC response: an object with an id and a result or an error."""
    return isinstance(message, dict) and "id" in message and ("result" in message or "error" in message)
