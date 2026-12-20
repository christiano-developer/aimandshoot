"""
protocol.py — wire format for the session link (protocol v1).

Newline-delimited JSON over a stream socket: one UTF-8 JSON object per line.

    request   {"id": 7, "type": "request", "method": "ping", "params": {}}
    response  {"id": 7, "type": "response", "ok": true, "result": {...}}
              {"id": 7, "type": "response", "ok": false,
               "error": {"code": "unknown_method", "message": "..."}}
    event     {"type": "event", "seq": 42, "event": "log", "ts": 1.0, "data": {...}}

Compatibility rules: unknown fields are ignored by both sides, unknown events
are ignored by clients, unknown methods get `unknown_method`. Adding a field,
method or event is not a version bump; changing the meaning of an existing one
is (v2), and `hello` lets each side refuse a version it does not speak.
"""

from __future__ import annotations

import json
import socket
from typing import Any, Optional

PROTOCOL_VERSION = 1
MIN_PROTOCOL_VERSION = 1

# A turn summary carries diffs, so lines can be large — but a line with no end
# is a client trying to make us buffer forever. Larger lines close the link.
MAX_LINE_BYTES = 4 * 1024 * 1024

# Error codes — stable strings clients can branch on.
E_BAD_REQUEST = "bad_request"
E_UNKNOWN_METHOD = "unknown_method"
E_UNAUTHORIZED = "unauthorized"
E_UNSUPPORTED_VERSION = "unsupported_version"
E_NO_PENDING_APPROVAL = "no_pending_approval"
E_ALREADY_RESOLVED = "already_resolved"
E_INVALID_DECISION = "invalid_decision"
E_INTERNAL = "internal_error"


class ProtocolError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def encode(obj: dict) -> bytes:
    """One frame: compact JSON plus the newline terminator."""
    return (json.dumps(obj, separators=(",", ":"), ensure_ascii=False) + "\n").encode(
        "utf-8"
    )


def request(req_id: int, method: str, params: Optional[dict] = None) -> dict:
    return {"id": req_id, "type": "request", "method": method, "params": params or {}}


def ok(req_id: Any, result: Optional[dict] = None) -> dict:
    return {"id": req_id, "type": "response", "ok": True, "result": result or {}}


def err(req_id: Any, code: str, message: str) -> dict:
    return {
        "id": req_id,
        "type": "response",
        "ok": False,
        "error": {"code": code, "message": message},
    }


def event(seq: int, name: str, ts: float, data: dict) -> dict:
    return {"type": "event", "seq": seq, "event": name, "ts": ts, "data": data}


class LineReader:
    """Read newline-terminated JSON frames from a socket.

    Returns None at EOF. Raises ProtocolError on an over-long line or bad JSON
    — the caller closes the connection, because a stream that has lost frame
    sync cannot be trusted to regain it.
    """

    def __init__(self, sock: socket.socket, max_line: int = MAX_LINE_BYTES) -> None:
        self._sock = sock
        self._buf = bytearray()
        self._max = max_line

    def read(self) -> Optional[dict]:
        while True:
            nl = self._buf.find(b"\n")
            if nl >= 0:
                line = bytes(self._buf[:nl])
                del self._buf[: nl + 1]
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as e:
                    raise ProtocolError(E_BAD_REQUEST, f"invalid JSON frame: {e}")
                if not isinstance(obj, dict):
                    raise ProtocolError(E_BAD_REQUEST, "frame must be a JSON object")
                return obj
            if len(self._buf) > self._max:
                raise ProtocolError(E_BAD_REQUEST, "frame exceeds size limit")
            chunk = self._sock.recv(65536)
            if not chunk:
                return None
            self._buf.extend(chunk)
