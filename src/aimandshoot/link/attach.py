"""
attach.py — wire the link into a running session.

`start_link()` is called once per interactive session (TUI or headless). It
registers the session, starts the socket server, mirrors the orchestrator's
dashboard into the hub as events, and makes the hub the approval gate's
second source of answers. Failure to start the link never stops the session:
the agent runs exactly as before, just without remote control.
"""

from __future__ import annotations

import atexit
import signal
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from ..log import get_logger
from .hub import (
    HeadlessFrontend,
    Hub,
    TuiFrontend,
    plan_from_dashboard_state,
    set_active_hub,
    status_from_dashboard_state,
)
from .registry import SessionEntry, new_entry, remove_entry, write_entry
from .server import LinkServer

log = get_logger(__name__)


@dataclass
class LinkHandle:
    entry: SessionEntry
    hub: Hub
    server: LinkServer
    frontend: object
    runtime: Optional[Path] = None
    _closed: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def write_state(self, state: str) -> None:
        # Serialised with close(): a state write racing shutdown must not
        # re-create an entry that close() just removed.
        with self._lock:
            if self._closed:
                return
            self.entry.state = state
            write_entry(self.entry, self.runtime)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            set_active_hub(None)
            self.server.stop()
            remove_entry(self.entry, self.runtime)


def _mirror_dashboard(dashboard, hub: Hub) -> None:
    """Publish every dashboard update as a link event.

    Wraps the methods on this one instance rather than changing the
    Dashboard class, so the TUI path is untouched when the link is off.
    """
    orig_status = dashboard.update_status
    orig_plan = dashboard.update_plan
    orig_print = dashboard.print
    orig_ended = dashboard.session_ended

    def update_status(*args, **kwargs):
        orig_status(*args, **kwargs)
        if hub._state == "ended" and kwargs.get("operation"):
            hub.set_state("running")  # work after an end means a new run began
        hub.on_status(status_from_dashboard_state(dashboard.state))

    def update_plan(*args, **kwargs):
        orig_plan(*args, **kwargs)
        hub.on_plan(plan_from_dashboard_state(dashboard.state))

    def print_(message: str):
        import re

        from ..ui.dashboard import _SEVERITY_RE

        plain = re.sub(r"\[/?[^\]]+\]", "", message).strip()
        m = _SEVERITY_RE.search(message)
        severity = m.group(0).strip("[]").replace("bold ", "") if m else "info"
        hub.on_log(plain, severity)
        orig_print(message)

    def session_ended(message: str):
        orig_ended(message)
        hub.on_session_ended(message)

    dashboard.update_status = update_status
    dashboard.update_plan = update_plan
    dashboard.print = print_
    dashboard.session_ended = session_ended


def start_link(orch, app=None, headless: bool = False,
               runtime: Optional[Path] = None) -> Optional[LinkHandle]:
    """Start the link for `orch`. Returns None (and logs why) on failure."""
    try:
        entry = new_entry(Path(orch.config.root), headless=headless, runtime=runtime)
        frontend = HeadlessFrontend() if app is None else TuiFrontend(app)

        box: dict = {}

        def on_state(state: str) -> None:
            if "handle" in box:
                box["handle"].write_state(state)

        hub = Hub(orch.store, entry.public(), frontend, on_state=on_state)
        server = LinkServer(hub, entry.socket, entry.token)
        server.start()
        entry.state = "running"
        write_entry(entry, runtime)
        hub.info = entry.public()
        _mirror_dashboard(orch.dashboard, hub)
        set_active_hub(hub)
        handle = LinkHandle(entry, hub, server, frontend, runtime)
        box["handle"] = handle
        atexit.register(handle.close)
        log.info("link: session %s listening on %s", entry.session_id, entry.socket)
        return handle
    except Exception:
        log.exception("link: could not start; continuing without remote control")
        return None


def run_headless(orch, runtime: Optional[Path] = None, out=print) -> int:
    """Run a session with no TUI: approvals and steering come only from
    attached clients (the Mac app or `aimandshoot attach`). Ctrl+C stops."""
    handle = start_link(orch, app=None, headless=True, runtime=runtime)
    if handle is None:
        out("Could not start the session link — see the log for why.")
        return 1
    frontend: HeadlessFrontend = handle.frontend  # type: ignore[assignment]
    stop = threading.Event()

    def _runner() -> None:
        while not stop.is_set():
            handle.hub.set_state("running")
            try:
                orch.run()
                handle.hub.on_session_ended("Session ended")
            except Exception as e:  # report, then wait for more work
                log.exception("orchestrator failed")
                handle.hub.on_session_ended(f"Stopped: {e}")
            frontend.ended = True
            while not stop.is_set() and not frontend.restart.wait(0.5):
                pass
            frontend.restart.clear()
            frontend.ended = False
            if not stop.is_set():
                orch.store.update_session(status="idle")

    out(
        f"aimandshoot session {handle.entry.session_id[:8]} for "
        f"'{handle.entry.project_name}' is running headless.\n"
        f"Attach with the Mac app or `aimandshoot attach {handle.entry.session_id[:8]}`. "
        "Ctrl+C stops it."
    )
    def _on_term(*_):
        raise KeyboardInterrupt  # handlers run on the main thread: unwinds the join below

    prev_term = signal.signal(signal.SIGTERM, _on_term)
    t = threading.Thread(target=_runner, name="aimandshoot-headless", daemon=True)
    t.start()
    try:
        while t.is_alive():
            t.join(0.5)
    except KeyboardInterrupt:
        out("\nStopping…")
    finally:
        stop.set()
        # Release a pending approval so the loop can unwind as paused.
        pending = handle.hub._pending
        if pending is not None:
            frontend.decide(pending, "p", "shutdown")
        signal.signal(signal.SIGTERM, prev_term)
        handle.close()
    return 0
