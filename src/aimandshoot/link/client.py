"""
client.py — a synchronous Python client for the session link.

Used by `aimandshoot attach` and by the tests. The macOS app has its own
Swift client speaking the same protocol (macos/Sources/AimandshootLink).
"""

from __future__ import annotations

import itertools
import queue
import socket
import threading
from typing import Callable, Optional

from .protocol import PROTOCOL_VERSION, LineReader, ProtocolError, encode, request
from .registry import SessionEntry


class LinkError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class LinkClient:
    def __init__(self, entry: SessionEntry, client_name: str = "aimandshoot-cli",
                 on_event: Optional[Callable[[dict], None]] = None,
                 timeout: float = 10.0) -> None:
        self.entry = entry
        self.client_name = client_name
        self.on_event = on_event
        self.timeout = timeout
        self._sock: Optional[socket.socket] = None
        self._ids = itertools.count(1)
        self._pending: dict[int, queue.Queue] = {}
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self.events: queue.Queue = queue.Queue()
        self.closed = threading.Event()
        self.hello: dict = {}

    def connect(self, subscribe: bool = True) -> dict:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        s.connect(self.entry.socket)
        s.settimeout(None)
        self._sock = s
        threading.Thread(target=self._read_loop, daemon=True).start()
        self.hello = self.call(
            "hello",
            {
                "protocol": PROTOCOL_VERSION,
                "client": self.client_name,
                "token": self.entry.token,
                "subscribe": subscribe,
            },
        )
        return self.hello

    def _read_loop(self) -> None:
        assert self._sock is not None
        reader = LineReader(self._sock)
        try:
            while True:
                frame = reader.read()
                if frame is None:
                    break
                kind = frame.get("type")
                if kind == "response":
                    with self._lock:
                        q = self._pending.pop(frame.get("id"), None)
                    if q is not None:
                        q.put(frame)
                elif kind == "event":
                    if self.on_event:
                        self.on_event(frame)
                    else:
                        self.events.put(frame)
        except (OSError, ProtocolError):
            pass
        finally:
            self.closed.set()
            with self._lock:
                waiting = list(self._pending.values())
                self._pending.clear()
            for q in waiting:
                q.put(None)

    def call(self, method: str, params: Optional[dict] = None) -> dict:
        if self._sock is None:
            raise LinkError("not_connected", "call connect() first")
        req_id = next(self._ids)
        q: queue.Queue = queue.Queue(maxsize=1)
        with self._lock:
            self._pending[req_id] = q
        with self._write_lock:
            self._sock.sendall(encode(request(req_id, method, params)))
        try:
            frame = q.get(timeout=self.timeout)
        except queue.Empty:
            with self._lock:
                self._pending.pop(req_id, None)
            raise LinkError("timeout", f"{method} timed out")
        if frame is None:
            raise LinkError("closed", "connection closed")
        if not frame.get("ok"):
            e = frame.get("error") or {}
            raise LinkError(e.get("code", "error"), e.get("message", ""))
        return frame.get("result") or {}

    def wait_event(self, name: str, timeout: float = 10.0,
                   predicate: Optional[Callable[[dict], bool]] = None) -> dict:
        """Test helper: next event called `name` (others are discarded)."""
        import time

        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise LinkError("timeout", f"no {name} event")
            try:
                ev = self.events.get(timeout=left)
            except queue.Empty:
                raise LinkError("timeout", f"no {name} event")
            if ev.get("event") == name and (predicate is None or predicate(ev)):
                return ev

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self._sock.close()
            self._sock = None
