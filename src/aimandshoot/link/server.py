"""
server.py — the per-session Unix socket server.

One listening socket per session, one reader thread and one writer thread per
connected client. Outbound frames go through a bounded queue, so a slow or
stuck client can never stall the agent: when its queue fills, it is dropped
(it can reconnect and replay from the last seq it saw).

Every connection is checked twice before it can do anything: the kernel's
peer uid must be ours, and the first request must be `hello` carrying the
session token from the 0600 registry entry.
"""

from __future__ import annotations

import hmac
import itertools
import os
import queue
import socket
import sys
import threading
from pathlib import Path
from typing import Optional

from ..log import get_logger
from .hub import DECISIONS, Hub
from .peercred import peer_uid
from .protocol import (
    E_BAD_REQUEST,
    E_INTERNAL,
    E_UNAUTHORIZED,
    E_UNKNOWN_METHOD,
    E_UNSUPPORTED_VERSION,
    MIN_PROTOCOL_VERSION,
    PROTOCOL_VERSION,
    LineReader,
    ProtocolError,
    encode,
    err,
    ok,
)

log = get_logger(__name__)

OUTBOUND_QUEUE = 2000
MAX_CLIENTS = 32
HELLO_TIMEOUT = 10.0

_CLOSE = object()


class Connection:
    def __init__(self, server: "LinkServer", sock: socket.socket, conn_id: int) -> None:
        self.server = server
        self.sock = sock
        self.conn_id = conn_id
        self.client = "unknown"
        self.authed = False
        self._out: queue.Queue = queue.Queue(maxsize=OUTBOUND_QUEUE)
        self._sub_id: Optional[int] = None
        self._subscribe_after: Optional[int] = None
        self._closed = threading.Event()
        self._draining = threading.Event()

    # -- output ------------------------------------------------------------

    def send(self, frame: dict) -> None:
        if self._closed.is_set() or self._draining.is_set():
            return
        try:
            self._out.put_nowait(frame)
        except queue.Full:
            log.warning("link: client %s fell behind, dropping it", self.client)
            self.close()

    def _writer(self) -> None:
        while True:
            frame = self._out.get()
            if frame is _CLOSE:
                break
            try:
                self.sock.sendall(encode(frame))
            except OSError:
                break
        self.close()

    # -- input ---------------------------------------------------------------

    def _reader(self) -> None:
        reader = LineReader(self.sock)
        try:
            self.sock.settimeout(HELLO_TIMEOUT)
            while not self._closed.is_set() and not self._draining.is_set():
                try:
                    frame = reader.read()
                except socket.timeout:
                    if not self.authed:
                        break
                    continue
                if frame is None:
                    break
                if not self.authed:
                    self.sock.settimeout(None)
                self._handle(frame)
        except ProtocolError as e:
            self.send(err(None, e.code, e.message))
            self.close_after_flush()
            return
        except OSError:
            pass
        if self._draining.is_set():
            return  # the writer closes once the last frame is out
        self.close()

    def _handle(self, frame: dict) -> None:
        req_id = frame.get("id")
        method = frame.get("method")
        params = frame.get("params") or {}
        if frame.get("type") != "request" or not isinstance(method, str) or not isinstance(params, dict):
            self.send(err(req_id, E_BAD_REQUEST, "expected a request object"))
            return
        if not self.authed and method != "hello":
            self.send(err(req_id, E_UNAUTHORIZED, "send hello first"))
            self.close_after_flush()
            return
        try:
            result = self.server.dispatch(self, method, params)
            self.send(ok(req_id, result))
            if self._subscribe_after is not None:
                # After the hello reply, so the reply is the first frame.
                since, self._subscribe_after = self._subscribe_after, None
                self.subscribe(since)
        except ProtocolError as e:
            self.send(err(req_id, e.code, e.message))
            if e.code in (E_UNAUTHORIZED, E_UNSUPPORTED_VERSION):
                self.close_after_flush()
        except Exception as e:  # never let one bad request kill the session
            log.exception("link: %s failed", method)
            self.send(err(req_id, E_INTERNAL, str(e)))

    # -- lifecycle ---------------------------------------------------------------

    def start(self) -> None:
        threading.Thread(target=self._writer, name=f"link-w{self.conn_id}", daemon=True).start()
        threading.Thread(target=self._reader, name=f"link-r{self.conn_id}", daemon=True).start()

    def subscribe(self, since: Optional[int]) -> None:
        if self._sub_id is None:
            self._sub_id = self.server.hub.subscribe(self.send, since=since)

    def close_after_flush(self) -> None:
        """Send what is queued (e.g. an error reply), then close."""
        if self._draining.is_set() or self._closed.is_set():
            return
        self._draining.set()
        try:
            self._out.put_nowait(_CLOSE)
        except queue.Full:
            self.close()

    def close(self) -> None:
        if self._closed.is_set():
            return
        self._closed.set()
        if self._sub_id is not None:
            self.server.hub.unsubscribe(self._sub_id)
        try:
            self._out.put_nowait(_CLOSE)
        except queue.Full:
            pass
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass
        self.server._forget(self)


class LinkServer:
    def __init__(self, hub: Hub, socket_path: str, token: str) -> None:
        self.hub = hub
        self.socket_path = socket_path
        self._token = token
        self._sock: Optional[socket.socket] = None
        self._conns: dict[int, Connection] = {}
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self._stopping = threading.Event()

    # -- lifecycle ---------------------------------------------------------------

    def start(self) -> None:
        path = Path(self.socket_path)
        path.unlink(missing_ok=True)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        # umask makes the socket 0600 from the moment it exists — a chmod
        # after bind would leave a window where it is group/world-connectable.
        old = os.umask(0o177)
        try:
            sock.bind(str(path))
        finally:
            os.umask(old)
        os.chmod(path, 0o600)
        sock.listen(16)
        self._sock = sock
        threading.Thread(target=self._accept_loop, name="link-accept", daemon=True).start()

    def stop(self) -> None:
        self._stopping.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        with self._lock:
            conns = list(self._conns.values())
        for c in conns:
            c.close()
        Path(self.socket_path).unlink(missing_ok=True)

    def _accept_loop(self) -> None:
        assert self._sock is not None
        while not self._stopping.is_set():
            try:
                csock, _ = self._sock.accept()
            except OSError:
                break
            uid = peer_uid(csock)
            if sys.platform == "darwin" or sys.platform.startswith("linux"):
                # Unknown uid counts as a mismatch: fail closed.
                if uid != os.getuid():
                    log.warning("link: refused connection from uid %s", uid)
                    csock.close()
                    continue
            with self._lock:
                if len(self._conns) >= MAX_CLIENTS:
                    csock.close()
                    continue
                conn = Connection(self, csock, next(self._ids))
                self._conns[conn.conn_id] = conn
            conn.start()

    def _forget(self, conn: Connection) -> None:
        with self._lock:
            known = self._conns.pop(conn.conn_id, None)
        if known is not None and conn.authed:
            self.hub.client_detached(conn.conn_id)

    def client_count(self) -> int:
        with self._lock:
            return sum(1 for c in self._conns.values() if c.authed)

    # -- methods -----------------------------------------------------------------

    def dispatch(self, conn: Connection, method: str, params: dict) -> dict:
        hub = self.hub
        if method == "hello":
            return self._hello(conn, params)
        if method == "ping":
            return {"pong": True}
        if method == "session.info":
            return hub.info
        if method == "session.snapshot":
            return hub.snapshot()
        if method == "events.subscribe":
            since = params.get("since")
            conn.subscribe(int(since) if since is not None else None)
            return {"subscribed": True}
        if method == "events.replay":
            return {"events": hub.replay(int(params.get("since", 0)))}
        if method == "approval.respond":
            decision = params.get("decision")
            if decision not in DECISIONS:
                raise ProtocolError(E_BAD_REQUEST, f"decision must be one of {DECISIONS}")
            return hub.respond(
                str(params.get("approval_id", "")), decision, params.get("note"), conn.client
            )
        if method == "run.pause":
            return hub.request_pause(conn.client)
        if method in ("steer.note", "steer.task", "steer.constraint"):
            return hub.steer(method.split(".", 1)[1], str(params.get("text", "")), conn.client)
        if method == "detach":
            conn.close()
            return {}
        raise ProtocolError(E_UNKNOWN_METHOD, f"unknown method {method!r}")

    def _hello(self, conn: Connection, params: dict) -> dict:
        if conn.authed:
            raise ProtocolError(E_BAD_REQUEST, "already said hello")
        try:
            version = int(params.get("protocol", 0))
        except (TypeError, ValueError):
            version = 0
        if not (MIN_PROTOCOL_VERSION <= version <= PROTOCOL_VERSION):
            raise ProtocolError(
                E_UNSUPPORTED_VERSION,
                f"server speaks protocol {MIN_PROTOCOL_VERSION}..{PROTOCOL_VERSION}",
            )
        token = str(params.get("token", ""))
        if not hmac.compare_digest(token.encode(), self._token.encode()):
            raise ProtocolError(E_UNAUTHORIZED, "bad session token")
        client = str(params.get("client", "client"))[:64] or "client"
        conn.client = client
        conn.authed = True
        # Snapshot then subscribe from its seq: the client gets a consistent
        # picture plus every later event, with nothing lost in between.
        snap = self.hub.snapshot()
        if params.get("subscribe", True):
            conn._subscribe_after = snap["seq"]
        self.hub.client_attached(conn.conn_id, client)
        return {
            "protocol": PROTOCOL_VERSION,
            "min_protocol": MIN_PROTOCOL_VERSION,
            "server": f"aimandshoot/{self.hub.info.get('version', '?')}",
            "snapshot": snap,
        }
