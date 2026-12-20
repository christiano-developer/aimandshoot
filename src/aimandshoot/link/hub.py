"""
hub.py — the session side of the link: event fan-out, approvals, steering.

One Hub per running session. The orchestrator's dashboard calls are mirrored
into it as events (`attach.py` wires that up); every connected client receives
every event, and a ring buffer lets a client that attaches late — or drops and
reconnects — catch up from any sequence number.

Approvals are the one place where several parties can race: the person at the
terminal and any number of attached windows. Each pending approval has an id;
the first valid answer wins, later ones get `already_resolved`, and everyone
is told who decided. A Frontend adapts the local side: the Textual TUI, or
nothing at all for `start --headless`.
"""

from __future__ import annotations

import collections
import itertools
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Callable, Optional

from ..log import get_logger
from .protocol import (
    E_ALREADY_RESOLVED,
    E_BAD_REQUEST,
    E_INVALID_DECISION,
    E_NO_PENDING_APPROVAL,
    ProtocolError,
    event as make_event,
)

log = get_logger(__name__)

EVENT_HISTORY = 1000
SNAPSHOT_LOG_LINES = 200
MAX_DIFF_CHARS = 200_000
MAX_TEST_OUTPUT_CHARS = 64_000
MAX_STEER_CHARS = 8_000

DECISIONS = ("approve", "reject", "replan", "pause")

_ACTIVE: Optional["Hub"] = None


def active_hub() -> Optional["Hub"]:
    """The hub for this process, if the link is running. Used by the approval
    gate, which has no other way to reach it."""
    return _ACTIVE


def set_active_hub(hub: Optional["Hub"]) -> None:
    global _ACTIVE
    _ACTIVE = hub


# ---------------------------------------------------------------------------
# Approvals
# ---------------------------------------------------------------------------


@dataclass
class Approval:
    approval_id: str
    payload: dict
    raw: Optional[str] = None
    by: Optional[str] = None
    claimed: bool = False
    resolved: bool = False
    event: threading.Event = field(default_factory=threading.Event)


def decision_to_raw(decision: str, note: Optional[str]) -> str:
    """Map a protocol decision onto the strings the approval gate parses."""
    note = (note or "").strip()
    if decision == "approve":
        return f"approve:{note}"
    if decision == "reject":
        if not note:
            # Same rule as the TUI: a rejection with no reason spends a retry
            # and tells the builder nothing.
            raise ProtocolError(E_INVALID_DECISION, "reject needs a note saying why")
        return f"reject:{note}"
    if decision == "replan":
        if not note:
            raise ProtocolError(E_INVALID_DECISION, "replan needs a reason")
        return f"replan:{note}"
    if decision == "pause":
        return "p"
    raise ProtocolError(E_INVALID_DECISION, f"unknown decision {decision!r}")


def raw_to_decision(raw: str) -> str:
    if raw.startswith("approve:") or raw == "a":
        return "approve"
    if raw.startswith("reject:"):
        return "reject"
    if raw.startswith("replan:") or raw == "o":
        return "replan"
    if raw == "e":
        return "edit"
    if raw == "rollback_confirmed":
        return "rollback"
    return "pause"


def summary_payload(summary, approval_id: str, auto: bool = False) -> dict:
    """Serialise a TurnSummary, with unified diffs, for remote review."""
    from ..ui.approvals import unified_diff_text

    files = []
    for d in summary.file_diffs or []:
        try:
            diff = unified_diff_text(d)
        except Exception:
            diff = ""
        truncated = len(diff) > MAX_DIFF_CHARS
        files.append(
            {
                "path": d.path,
                "change": "added" if d.is_new else "deleted" if d.is_deleted else "modified",
                "diff": diff[:MAX_DIFF_CHARS],
                "truncated": truncated,
            }
        )
    test_out = summary.test_result
    return {
        "approval_id": approval_id,
        "turn": summary.turn,
        "kind": "plan_update" if summary.is_opus_update else "turn",
        "what_was_done": (summary.what_was_done or "").strip(),
        "next_task": (summary.next_task or "").strip() or None,
        "files": files,
        "tests_passed": summary.tests_passed,
        "test_output": test_out[:MAX_TEST_OUTPUT_CHARS] if test_out else None,
        "plan_diff": summary.plan_diff_text or "",
        "retry_count": summary.retry_count,
        "auto": auto,
    }


# ---------------------------------------------------------------------------
# Frontends — the local side of a decision
# ---------------------------------------------------------------------------


class HeadlessFrontend:
    """No local UI: decisions come only from attached clients."""

    name = "headless"

    def __init__(self) -> None:
        self.ended = False
        self.restart = threading.Event()
        self.shutting_down = False

    def wait(self, appr: Approval) -> str:
        appr.event.wait()
        return appr.raw or "p"

    def decide(self, appr: Approval, raw: str, by: str) -> bool:
        if appr.raw is not None:
            return False
        appr.by = by
        appr.raw = raw
        appr.event.set()
        return True

    def is_ended(self) -> bool:
        return self.ended

    def request_restart(self) -> None:
        self.restart.set()

    def notify(self, text: str) -> None:
        log.info("link: %s", text)


class TuiFrontend:
    """The Textual TUI is up: a remote answer is delivered as if a key had
    been pressed, so the TUI's menu, transcript and state stay consistent."""

    name = "terminal"

    def __init__(self, app) -> None:
        self.app = app

    def wait(self, appr: Approval) -> str:
        return self.app.wait_for_decision()

    def decide(self, appr: Approval, raw: str, by: str) -> bool:
        app = self.app

        def _apply() -> bool:
            # Runs on the UI thread, serialised with key presses: if a key
            # already resolved this approval, `_waiting` is False and the
            # remote answer must not leak into the *next* decision.
            if not getattr(app, "_waiting", False):
                return False
            appr.by = by
            app._decide(raw)
            return True

        try:
            return bool(app.call_from_thread(_apply))
        except Exception:
            log.exception("link: could not deliver decision to the TUI")
            return False

    def is_ended(self) -> bool:
        return bool(getattr(self.app, "_ended", False))

    def request_restart(self) -> None:
        try:
            self.app.call_from_thread(self.app.request_restart)
        except Exception:
            log.exception("link: could not restart the run")

    def notify(self, text: str) -> None:
        from rich.markup import escape

        try:
            self.app.transcript(f"  [magenta]⇄ {escape(text)}[/magenta]")
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Hub
# ---------------------------------------------------------------------------

Subscriber = Callable[[dict], None]


class Hub:
    def __init__(self, store, info: dict, frontend,
                 on_state: Optional[Callable[[str], None]] = None) -> None:
        self.store = store
        self.info = info  # public session info (registry entry, no token)
        self.frontend = frontend
        self._on_state = on_state
        self._lock = threading.RLock()
        self._seq = itertools.count(1)
        self._last_seq = 0
        self._history: collections.deque = collections.deque(maxlen=EVENT_HISTORY)
        self._subscribers: dict[int, Subscriber] = {}
        self._sub_ids = itertools.count(1)
        self._status: dict = {}
        self._plan: dict = {}
        self._state = "running"
        self._pending: Optional[Approval] = None
        self._pause_requested_by: Optional[str] = None
        self._clients: dict[int, str] = {}

    # -- events -----------------------------------------------------------

    def publish(self, name: str, data: dict) -> dict:
        with self._lock:
            seq = next(self._seq)
            self._last_seq = seq
            ev = make_event(seq, name, time.time(), data)
            self._history.append(ev)
            # Delivered under the lock so every client sees events in seq
            # order. Subscribers only enqueue (never block), so this is cheap.
            for fn in list(self._subscribers.values()):
                try:
                    fn(ev)
                except Exception:
                    log.exception("link: subscriber failed")
        return ev

    def subscribe(self, fn: Subscriber, since: Optional[int] = None) -> int:
        """Register a subscriber; replay history after `since` atomically so
        no event falls between the replay and the live stream."""
        with self._lock:
            sid = next(self._sub_ids)
            if since is not None:
                for ev in self._history:
                    if ev["seq"] > since:
                        fn(ev)
            self._subscribers[sid] = fn
        return sid

    def unsubscribe(self, sid: int) -> None:
        with self._lock:
            self._subscribers.pop(sid, None)

    def replay(self, since: int) -> list[dict]:
        with self._lock:
            return [ev for ev in self._history if ev["seq"] > since]

    # -- clients ------------------------------------------------------------

    def client_attached(self, conn_id: int, client: str) -> None:
        with self._lock:
            self._clients[conn_id] = client
        self.publish("client.attached", {"client": client, "clients": self.client_count()})
        self.frontend.notify(f"{client} attached")

    def client_detached(self, conn_id: int) -> None:
        with self._lock:
            client = self._clients.pop(conn_id, None)
        if client:
            self.publish("client.detached", {"client": client, "clients": self.client_count()})

    def client_count(self) -> int:
        with self._lock:
            return len(self._clients)

    # -- mirrored dashboard state -------------------------------------------

    def set_state(self, state: str) -> None:
        with self._lock:
            if state == self._state:
                return
            self._state = state
        self.publish("state", {"state": state})
        if self._on_state:
            try:
                self._on_state(state)
            except Exception:
                log.exception("link: state callback failed")

    def on_status(self, status: dict) -> None:
        with self._lock:
            if status == self._status:
                return
            self._status = dict(status)
        self.publish("status", status)

    def on_plan(self, plan: dict) -> None:
        with self._lock:
            self._plan = dict(plan)
        self.publish("plan", plan)

    def on_log(self, text: str, severity: str) -> None:
        if text:
            self.publish("log", {"text": text, "severity": severity})

    def on_session_ended(self, message: str) -> None:
        self.set_state("ended")
        self.publish("session.ended", {"message": message})

    def snapshot(self) -> dict:
        with self._lock:
            logs = [ev for ev in self._history if ev["event"] == "log"][-SNAPSHOT_LOG_LINES:]
            pending = self._pending
            return {
                "session": self.info,
                "state": self._state,
                "status": self._status,
                "plan": self._plan,
                "pending_approval": pending.payload if pending and not pending.resolved else None,
                "pause_requested": self._pause_requested_by is not None,
                "recent_logs": logs,
                "clients": len(self._clients),
                "seq": self._last_seq,
            }

    # -- approvals -----------------------------------------------------------

    def _open(self, summary, auto: bool = False) -> Approval:
        aid = uuid.uuid4().hex[:12]
        appr = Approval(aid, summary_payload(summary, aid, auto=auto))
        with self._lock:
            self._pending = appr
        self.set_state("waiting_approval")
        self.publish("approval.requested", appr.payload)
        return appr

    def _close(self, appr: Approval, raw: str, by: str) -> None:
        with self._lock:
            appr.resolved = True
            if self._pending is appr:
                self._pending = None
        note = raw.split(":", 1)[1].strip() if ":" in raw else ""
        self.publish(
            "approval.resolved",
            {
                "approval_id": appr.approval_id,
                "decision": raw_to_decision(raw),
                "note": note or None,
                "by": by,
            },
        )
        self.set_state("running")

    def _take_pause_request(self) -> Optional[str]:
        with self._lock:
            by, self._pause_requested_by = self._pause_requested_by, None
            return by

    def wait_for_decision(self, summary) -> str:
        """Called on the orchestrator thread by the approval gate. Blocks until
        the terminal or any attached client answers; returns the raw decision."""
        appr = self._open(summary)
        pause_by = self._take_pause_request()
        if pause_by:
            self._close(appr, "p", pause_by)
            return "p"
        raw = self.frontend.wait(appr)
        self._close(appr, raw, appr.by or self.frontend.name)
        return raw

    def auto_decision(self, summary) -> Optional[str]:
        """Auto-approve mode: report the turn, and honour a pending remote
        pause (returns "p") instead of approving straight past it."""
        appr = self._open(summary, auto=True)
        pause_by = self._take_pause_request()
        if pause_by:
            self._close(appr, "p", pause_by)
            return "p"
        self._close(appr, "approve:", "auto")
        return None

    def respond(self, approval_id: str, decision: str, note: Optional[str],
                client: str) -> dict:
        raw = decision_to_raw(decision, note)
        with self._lock:
            appr = self._pending
            if appr is None:
                raise ProtocolError(E_NO_PENDING_APPROVAL, "no approval is pending")
            if appr.approval_id != approval_id:
                raise ProtocolError(
                    E_ALREADY_RESOLVED, "that approval was already resolved"
                )
            if appr.claimed or appr.resolved:
                raise ProtocolError(E_ALREADY_RESOLVED, "someone else answered first")
            appr.claimed = True
        if not self.frontend.decide(appr, raw, client):
            raise ProtocolError(E_ALREADY_RESOLVED, "the terminal answered first")
        self.frontend.notify(f"{client}: {decision}" + (f" — {note.strip()}" if note and note.strip() else ""))
        return {"approval_id": approval_id, "decision": decision}

    def request_pause(self, client: str) -> dict:
        with self._lock:
            appr = self._pending
        if appr is not None and not appr.resolved:
            try:
                self.respond(appr.approval_id, "pause", None, client)
                return {"applied": "now"}
            except ProtocolError:
                pass
        with self._lock:
            self._pause_requested_by = client
        self.publish("pause.requested", {"by": client})
        self.frontend.notify(f"{client} asked to pause — applies at the next decision")
        return {"applied": "next_decision"}

    # -- steering --------------------------------------------------------

    def steer(self, kind: str, text: str, client: str) -> dict:
        text = (text or "").strip()
        if not text:
            raise ProtocolError(E_BAD_REQUEST, "text is required")
        if len(text) > MAX_STEER_CHARS:
            raise ProtocolError(E_BAD_REQUEST, "text is too long")
        result: dict = {"kind": kind}
        if kind == "note":
            # One turn only — the same channel as plain text in the TUI box.
            self.store.write_human_note(text)
            command = "note"
        elif kind == "task":
            # Queued, never written to current_task.md directly: only the
            # loop writes that (see CLAUDE.md, "Only the loop writes …").
            self.store.write_human_task(text)
            command = "/do"
            if self.frontend.is_ended():
                self.frontend.request_restart()
                result["restarted"] = True
        elif kind == "constraint":
            self.store.add_constraint(text)
            command = "/constraint"
        else:
            raise ProtocolError(E_BAD_REQUEST, f"unknown steer kind {kind!r}")
        self.store.append_audit(
            "human_command",
            {"command": command, "args": text, "source": "link", "client": client},
        )
        self.publish("steer", {"kind": kind, "text": text, "by": client})
        self.frontend.notify(f"{client} {command}: {text[:80]}")
        return result


def status_from_dashboard_state(state) -> dict:
    d = asdict(state)
    d.pop("phases", None)
    d.pop("active_phase", None)
    d.pop("active_task", None)
    return d


def plan_from_dashboard_state(state) -> dict:
    return {
        "phases": state.phases,
        "active_phase": state.active_phase,
        "active_task": state.active_task,
    }
