"""
test_link.py — the session link: registry, socket server, protocol, approvals.

Everything runs over real Unix sockets in a temp runtime dir, with the mock
provider for the end-to-end turn. No network, no API keys.
"""

from __future__ import annotations

import json
import os
import socket
import stat
import threading
import time
from pathlib import Path

import pytest

from aimandshoot.link import registry
from aimandshoot.link.client import LinkClient, LinkError
from aimandshoot.link.hub import (
    HeadlessFrontend,
    Hub,
    TuiFrontend,
    active_hub,
    decision_to_raw,
)
from aimandshoot.link.paths import ensure_private_dir, UnsafeRuntimeDir
from aimandshoot.link.protocol import PROTOCOL_VERSION, LineReader, ProtocolError, encode
from aimandshoot.link.server import LinkServer
from aimandshoot.ui.approvals import Decision, TurnSummary, make_file_diff, request_approval

pytestmark = pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="needs Unix sockets")


@pytest.fixture
def runtime(tmp_path: Path) -> Path:
    return tmp_path / "rt"


def _summary(turn: int = 1) -> TurnSummary:
    return TurnSummary(
        turn=turn,
        what_was_done="added the Todo model",
        next_task="implement storage",
        file_diffs=[make_file_diff("src/models.py", "", "class Todo:\n    pass\n")],
        test_result="1 passed",
        tests_passed=True,
        plan_diff_text="",
    )


class _Session:
    """A hub + server + registry entry, without an orchestrator."""

    def __init__(self, store, runtime: Path, frontend=None) -> None:
        self.entry = registry.new_entry(store.root, headless=True, runtime=runtime)
        self.frontend = frontend or HeadlessFrontend()
        self.hub = Hub(store, self.entry.public(), self.frontend)
        self.server = LinkServer(self.hub, self.entry.socket, self.entry.token)
        self.server.start()
        registry.write_entry(self.entry, runtime)
        self.runtime = runtime

    def client(self, name: str = "test", **kw) -> LinkClient:
        c = LinkClient(self.entry, client_name=name, timeout=5.0, **kw)
        c.connect()
        return c

    def close(self) -> None:
        self.server.stop()
        registry.remove_entry(self.entry, self.runtime)


@pytest.fixture
def session(plan_store, runtime):
    s = _Session(plan_store, runtime)
    yield s
    s.close()


# ======================================================================
# Paths and registry
# ======================================================================


class TestRegistry:
    def test_dir_and_files_are_owner_only(self, session, runtime):
        sdir = runtime / "sessions"
        assert stat.S_IMODE(os.stat(runtime).st_mode) == 0o700
        assert stat.S_IMODE(os.stat(sdir).st_mode) == 0o700
        entry_file = sdir / f"{session.entry.session_id}.json"
        assert stat.S_IMODE(os.stat(entry_file).st_mode) == 0o600
        assert stat.S_IMODE(os.stat(session.entry.socket).st_mode) == 0o600

    def test_lists_live_session(self, session, runtime):
        found = registry.list_sessions(runtime)
        assert [e.session_id for e in found] == [session.entry.session_id]
        assert found[0].project_name == session.entry.project_name

    def test_public_view_has_no_token(self, session):
        assert "token" not in session.entry.public()

    def test_stale_entry_is_cleaned_up(self, plan_store, runtime):
        entry = registry.new_entry(plan_store.root, runtime=runtime)
        entry.pid = 2**22 + 12345  # no such process
        path = registry.write_entry(entry, runtime)
        assert registry.list_sessions(runtime) == []
        assert not path.exists()

    def test_world_readable_entry_is_ignored(self, session, runtime):
        path = runtime / "sessions" / f"{session.entry.session_id}.json"
        os.chmod(path, 0o644)
        assert registry.read_entry(path) is None

    def test_find_by_prefix_and_name(self, session, runtime):
        e = session.entry
        assert registry.find_session(e.session_id[:6], runtime).session_id == e.session_id
        assert registry.find_session(e.project_name, runtime).session_id == e.session_id

    def test_symlinked_runtime_dir_is_refused(self, tmp_path):
        real = tmp_path / "real"
        real.mkdir()
        link = tmp_path / "link"
        link.symlink_to(real)
        with pytest.raises(UnsafeRuntimeDir):
            ensure_private_dir(link)

    def test_loose_dir_permissions_are_tightened(self, tmp_path):
        d = tmp_path / "loose"
        d.mkdir(mode=0o755)
        os.chmod(d, 0o755)
        ensure_private_dir(d)
        assert stat.S_IMODE(os.stat(d).st_mode) == 0o700


# ======================================================================
# Protocol and auth
# ======================================================================


def _raw(entry):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(5)
    s.connect(entry.socket)
    return s, LineReader(s)


class TestAuth:
    def test_bad_token_is_refused_and_closed(self, session):
        s, r = _raw(session.entry)
        s.sendall(encode({"id": 1, "type": "request", "method": "hello",
                          "params": {"protocol": PROTOCOL_VERSION, "token": "nope"}}))
        resp = r.read()
        assert resp["ok"] is False and resp["error"]["code"] == "unauthorized"
        assert r.read() is None  # server hung up

    def test_request_before_hello_is_refused(self, session):
        s, r = _raw(session.entry)
        s.sendall(encode({"id": 1, "type": "request", "method": "session.snapshot"}))
        resp = r.read()
        assert resp["error"]["code"] == "unauthorized"

    def test_unsupported_protocol_version(self, session):
        s, r = _raw(session.entry)
        s.sendall(encode({"id": 1, "type": "request", "method": "hello",
                          "params": {"protocol": 99, "token": session.entry.token}}))
        assert r.read()["error"]["code"] == "unsupported_version"

    def test_hello_returns_snapshot_and_version(self, session):
        c = session.client()
        assert c.hello["protocol"] == PROTOCOL_VERSION
        snap = c.hello["snapshot"]
        assert snap["session"]["session_id"] == session.entry.session_id
        assert "token" not in snap["session"]
        c.close()

    def test_unknown_method(self, session):
        c = session.client()
        with pytest.raises(LinkError) as e:
            c.call("does.not.exist")
        assert e.value.code == "unknown_method"
        c.close()

    def test_oversized_frame_closes_connection(self, session):
        s, r = _raw(session.entry)
        from aimandshoot.link import protocol

        try:
            s.sendall(b"x" * (protocol.MAX_LINE_BYTES + 70000))
            resp = r.read()
            # Usually the error frame arrives; a reset (unread bytes at close)
            # is the other acceptable outcome. Either way the link is closed.
            assert resp is None or resp["ok"] is False
            assert r.read() is None
        except (ConnectionResetError, BrokenPipeError):
            pass
        assert session.server.client_count() == 0

    def test_line_reader_rejects_non_object(self):
        a, b = socket.socketpair()
        a.sendall(b"[1,2]\n")
        with pytest.raises(ProtocolError):
            LineReader(b).read()


# ======================================================================
# Events
# ======================================================================


class TestEvents:
    def test_every_client_gets_every_event_in_order(self, session):
        c1, c2 = session.client("one"), session.client("two")
        for i in range(20):
            session.hub.on_log(f"line {i}", "info")
        for c in (c1, c2):
            got = [c.wait_event("log", predicate=lambda e, i=i: e["data"]["text"] == f"line {i}")
                   for i in range(20)]
            seqs = [e["seq"] for e in got]
            assert seqs == sorted(seqs)
        c1.close(); c2.close()

    def test_late_client_gets_recent_logs_in_snapshot_and_replay(self, session):
        session.hub.on_log("before attach", "info")
        c = session.client()
        logs = [e["data"]["text"] for e in c.hello["snapshot"]["recent_logs"]]
        assert "before attach" in logs
        replay = c.call("events.replay", {"since": 0})["events"]
        assert any(e["event"] == "log" for e in replay)
        c.close()

    def test_clients_see_each_other_attach(self, session):
        c1 = session.client("one")
        c2 = session.client("two")
        ev = c1.wait_event("client.attached", predicate=lambda e: e["data"]["client"] == "two")
        assert ev["data"]["clients"] == 2
        c2.close()
        c1.wait_event("client.detached")
        c1.close()

    def test_slow_client_is_dropped_not_waited_for(self, session, monkeypatch):
        from aimandshoot.link import server as srv

        monkeypatch.setattr(srv, "OUTBOUND_QUEUE", 5)
        s, _r = _raw(session.entry)  # never reads
        s.sendall(encode({"id": 1, "type": "request", "method": "hello",
                          "params": {"protocol": PROTOCOL_VERSION, "token": session.entry.token}}))
        time.sleep(0.2)
        t0 = time.monotonic()
        for i in range(5000):
            session.hub.on_log("x" * 2000 + str(i), "info")
        assert time.monotonic() - t0 < 5  # publishing never blocked
        deadline = time.time() + 5
        while session.server.client_count() and time.time() < deadline:
            time.sleep(0.05)
        assert session.server.client_count() == 0


# ======================================================================
# Approvals
# ======================================================================


def _wait_in_thread(hub, summary):
    box = {}
    t = threading.Thread(target=lambda: box.setdefault("raw", hub.wait_for_decision(summary)))
    t.start()
    return t, box


class TestApprovals:
    def test_remote_approve_resolves_headless_wait(self, session):
        c = session.client("mac")
        t, box = _wait_in_thread(session.hub, _summary())
        req = c.wait_event("approval.requested")
        d = req["data"]
        assert d["files"][0]["path"] == "src/models.py"
        assert d["files"][0]["change"] == "added"
        assert "+class Todo:" in d["files"][0]["diff"]
        c.call("approval.respond", {"approval_id": d["approval_id"],
                                    "decision": "approve", "note": "use dataclasses"})
        t.join(5)
        assert box["raw"] == "approve:use dataclasses"
        res = c.wait_event("approval.resolved")
        assert res["data"]["by"] == "mac" and res["data"]["decision"] == "approve"
        c.close()

    def test_first_answer_wins_second_is_told(self, session):
        c1, c2 = session.client("window-1"), session.client("window-2")
        t, box = _wait_in_thread(session.hub, _summary())
        aid = c1.wait_event("approval.requested")["data"]["approval_id"]
        c1.call("approval.respond", {"approval_id": aid, "decision": "approve"})
        with pytest.raises(LinkError) as e:
            c2.call("approval.respond", {"approval_id": aid, "decision": "reject", "note": "no"})
        assert e.value.code in ("already_resolved", "no_pending_approval")
        t.join(5)
        assert box["raw"] == "approve:"
        c1.close(); c2.close()

    def test_concurrent_answers_exactly_one_wins(self, session):
        clients = [session.client(f"w{i}") for i in range(6)]
        t, box = _wait_in_thread(session.hub, _summary())
        aid = clients[0].wait_event("approval.requested")["data"]["approval_id"]
        results = []
        barrier = threading.Barrier(len(clients))

        def answer(c):
            barrier.wait()
            try:
                c.call("approval.respond", {"approval_id": aid, "decision": "approve"})
                results.append("ok")
            except LinkError as e:
                results.append(e.code)

        ths = [threading.Thread(target=answer, args=(c,)) for c in clients]
        [x.start() for x in ths]; [x.join(5) for x in ths]
        t.join(5)
        assert results.count("ok") == 1
        for c in clients:
            c.close()

    def test_reject_needs_a_note(self, session):
        with pytest.raises(ProtocolError):
            decision_to_raw("reject", "  ")
        c = session.client()
        t, box = _wait_in_thread(session.hub, _summary())
        aid = c.wait_event("approval.requested")["data"]["approval_id"]
        with pytest.raises(LinkError) as e:
            c.call("approval.respond", {"approval_id": aid, "decision": "reject"})
        assert e.value.code == "invalid_decision"
        c.call("approval.respond", {"approval_id": aid, "decision": "reject", "note": "tests"})
        t.join(5)
        assert box["raw"] == "reject:tests"
        c.close()

    def test_answer_with_no_pending_approval(self, session):
        c = session.client()
        with pytest.raises(LinkError) as e:
            c.call("approval.respond", {"approval_id": "x", "decision": "approve"})
        assert e.value.code == "no_pending_approval"
        c.close()

    def test_pending_approval_is_in_snapshot_for_late_window(self, session):
        t, box = _wait_in_thread(session.hub, _summary())
        time.sleep(0.1)
        c = session.client("late")
        pending = c.hello["snapshot"]["pending_approval"]
        assert pending and pending["turn"] == 1
        c.call("approval.respond", {"approval_id": pending["approval_id"], "decision": "pause"})
        t.join(5)
        assert box["raw"] == "p"
        c.close()

    def test_pause_mid_turn_applies_at_next_decision(self, session):
        c = session.client("mac")
        assert c.call("run.pause")["applied"] == "next_decision"
        assert session.hub.wait_for_decision(_summary()) == "p"
        res = c.wait_event("approval.resolved")
        assert res["data"]["decision"] == "pause" and res["data"]["by"] == "mac"
        c.close()

    def test_auto_mode_honours_remote_pause(self, session):
        assert session.hub.auto_decision(_summary()) is None
        session.hub.request_pause("mac")
        assert session.hub.auto_decision(_summary()) == "p"


class _FakeTui:
    """Just enough of AimandshootApp for TuiFrontend."""

    def __init__(self):
        self._waiting = False
        self._decision = None
        self._event = threading.Event()
        self._ended = False
        self.lines = []

    def wait_for_decision(self):
        self._event.clear()
        self._decision = None
        self._waiting = True
        self._event.wait()
        return self._decision

    def _decide(self, raw):
        self._waiting = False
        self._decision = raw
        self._event.set()

    def call_from_thread(self, fn, *a):
        return fn(*a)

    def transcript(self, markup):
        self.lines.append(markup)

    def request_restart(self):
        self.restarted = True


class TestTuiRace:
    def test_remote_answer_reaches_tui(self, plan_store, runtime):
        app = _FakeTui()
        s = _Session(plan_store, runtime, frontend=TuiFrontend(app))
        try:
            c = s.client("mac")
            t, box = _wait_in_thread(s.hub, _summary())
            aid = c.wait_event("approval.requested")["data"]["approval_id"]
            c.call("approval.respond", {"approval_id": aid, "decision": "approve"})
            t.join(5)
            assert box["raw"] == "approve:"
            assert c.wait_event("approval.resolved")["data"]["by"] == "mac"
            assert any("mac attached" in l for l in app.lines)
            c.close()
        finally:
            s.close()

    def test_key_press_first_means_remote_is_refused(self, plan_store, runtime):
        app = _FakeTui()
        s = _Session(plan_store, runtime, frontend=TuiFrontend(app))
        try:
            c = s.client("mac")
            t, box = _wait_in_thread(s.hub, _summary())
            aid = c.wait_event("approval.requested")["data"]["approval_id"]
            while not app._waiting:
                time.sleep(0.01)
            app._decide("a")  # the person at the terminal pressed a
            t.join(5)
            assert c.wait_event("approval.resolved")["data"]["by"] == "terminal"
            with pytest.raises(LinkError):
                c.call("approval.respond", {"approval_id": aid, "decision": "reject", "note": "x"})
            assert box["raw"] == "a"
            c.close()
        finally:
            s.close()


# ======================================================================
# Steering
# ======================================================================


class TestSteering:
    def test_note_task_constraint_land_in_plan_store(self, session, plan_store):
        c = session.client("mac")
        c.call("steer.note", {"text": "prefer pathlib"})
        c.call("steer.task", {"text": "add a README"})
        c.call("steer.constraint", {"text": "no new dependencies"})
        assert plan_store.read_human_note().strip() == "prefer pathlib"
        assert plan_store.read_human_task().strip() == "add a README"
        assert "no new dependencies" in plan_store.read_constraints()
        audit = (plan_store.root / ".aimandshoot" / "audit.jsonl").read_text()
        assert '"source": "link"' in audit or '"source":"link"' in audit
        c.close()

    def test_task_after_end_restarts_the_run(self, session):
        session.frontend.ended = True
        c = session.client()
        assert c.call("steer.task", {"text": "one more thing"}).get("restarted") is True
        assert session.frontend.restart.is_set()
        c.close()

    def test_empty_text_is_refused(self, session):
        c = session.client()
        with pytest.raises(LinkError) as e:
            c.call("steer.note", {"text": "   "})
        assert e.value.code == "bad_request"
        c.close()


# ======================================================================
# End to end: a real mock-provider turn approved from a remote client
# ======================================================================


@pytest.fixture
def manual_mock_orch(tmp_path: Path, monkeypatch):
    from aimandshoot.engine.orchestrator import Orchestrator, OrchestratorConfig

    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setenv("PROVIDER", "mock")
    monkeypatch.setenv("MOCK_MODE", "realistic")
    monkeypatch.setenv("MOCK_PROJECT_ROOT", str(tmp_path))
    cfg = OrchestratorConfig(root=tmp_path, api_key="test-key",
                             approval_mode="manual", dashboard_enabled=False)
    orch = Orchestrator(cfg)
    orch.store.initialise()
    orch.store.write_master_plan("# Todo app")
    orch.store.write_subplan(1, "# Phase 1\n\n- [ ] create Todo model\n- [ ] implement storage\n")
    orch.store.update_session(active_phase=1, status="idle")
    orch.store.write_current_task("create Todo model")
    return orch


class TestEndToEnd:
    def test_mock_turn_approved_from_remote_client(self, manual_mock_orch, runtime):
        from aimandshoot.link.attach import start_link

        orch = manual_mock_orch
        handle = start_link(orch, app=None, headless=True, runtime=runtime)
        assert handle is not None and active_hub() is handle.hub
        try:
            assert [e.session_id for e in registry.list_sessions(runtime)] == [handle.entry.session_id]
            c = LinkClient(handle.entry, client_name="mac", timeout=10)
            c.connect()
            box = {}
            t = threading.Thread(target=lambda: box.setdefault("ok", orch._execute_turn()))
            t.start()
            req = c.wait_event("approval.requested", timeout=30)["data"]
            assert any(f["path"] == "src/models.py" for f in req["files"])
            c.call("approval.respond", {"approval_id": req["approval_id"],
                                        "decision": "approve", "note": "looks good"})
            t.join(30)
            assert box["ok"] is True
            assert (orch.config.root / "src" / "models.py").exists()
            # Dashboard output was mirrored as events.
            c.wait_event("status", timeout=5)
            # The approve note became the next turn's steering note.
            assert orch.store.read_human_note().strip() == "looks good"
            c.close()
        finally:
            handle.close()
        assert active_hub() is None
        assert registry.list_sessions(runtime) == []
