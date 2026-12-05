"""Forwards one JSON-RPC message from the MCP client to Mnemosyne and turns the HTTP reply into the message to write
back: Mnemosyne's own response, or a JSON-RPC error that says what went wrong (never an exception, never a token).
A 401 is retried once with a new token."""

import json

from .token_source import TokenError
from .transport import Unreachable, is_response

SERVER_ERROR = -32000       # JSON-RPC's implementation-defined server error range


class Bridge:
    def __init__(self, transport, tokens, log=lambda msg: None):
        self.transport = transport
        self.tokens = tokens
        self.log = log

    def forward(self, message):
        """The reply to write for a request, or None for a notification (or a client's response)."""
        is_request = "method" in message and "id" in message
        try:
            reply = self._post(message)
            problem = _problem(reply, is_request)
        except (TokenError, Unreachable) as e:
            problem = str(e)
        if not is_request:
            if problem:
                self.log(f"{message.get('method') or 'message'} not delivered: {problem}")
            return None
        if problem:
            return {"jsonrpc": "2.0", "id": message["id"], "error": {"code": SERVER_ERROR, "message": problem}}
        if message.get("method") == "initialize":
            self.transport.negotiated(reply.message)
        return reply.message

    def _post(self, message):
        reply = self.transport.post(message, self.tokens.token())
        if reply.status == 401:
            reply = self.transport.post(message, self.tokens.renew())
        return reply


def _problem(reply, is_request):
    """What went wrong with this reply, or None when it is fine: a request answered with a JSON-RPC response (also
    Mnemosyne's own error), a notification accepted."""
    if reply.status == 401:
        return f"Mnemosyne refused the Gaia token (401), also after a retry with a new one: {_detail(reply)}"
    if reply.status == 403:
        return f"Mnemosyne denied access (403): {_detail(reply)}"
    if is_request and is_response(reply.message):
        return None
    if reply.status >= 500:
        return f"Mnemosyne failed ({reply.status}): {_detail(reply)}"
    if reply.status >= 400:
        return f"Mnemosyne rejected the request ({reply.status}): {_detail(reply)}"
    if is_request:
        return f"Mnemosyne sent no JSON-RPC response ({reply.status}): {_detail(reply)}"
    return None


def _detail(reply):
    message = reply.message
    if isinstance(message, dict):
        error = message.get("error")
        if isinstance(error, dict) and error.get("message"):
            return str(error["message"])
        for key in ("detail", "message", "error"):
            if isinstance(message.get(key), str) and message[key]:
                return message[key]
        return json.dumps(message)[:300]
    return reply.text.strip()[:300] or "empty reply"
