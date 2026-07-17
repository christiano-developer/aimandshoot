"""
test_plan_store.py — Tests for PlanStore filesystem operations,
file locking, atomic writes, and thread safety.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pytest

from aimandshoot.state.plan_store import PlanStore


# ──────────────────────────────────────────────────────────────────────
# Initialisation
# ──────────────────────────────────────────────────────────────────────


class TestInitialisation:
    def test_initialise_creates_all_directories(self, plan_store: PlanStore):
        assert (plan_store.root / "plans").is_dir()
        assert (plan_store.root / "plans" / "subplans").is_dir()
        assert (plan_store.root / "outcomes").is_dir()
        assert (plan_store.root / "outcomes" / "snapshots").is_dir()
        assert (plan_store.root / ".aimandshoot").is_dir()

    def test_initialise_creates_seed_files(self, plan_store: PlanStore):
        assert (plan_store.root / "plans" / "completed.md").exists()
        assert (plan_store.root / ".aimandshoot" / "audit.jsonl").exists()
        assert (plan_store.root / ".aimandshoot" / "session.json").exists()

    def test_initialise_idempotent(self, plan_store: PlanStore):
        """Calling initialise twice should not corrupt existing data."""
        plan_store.write_master_plan("test plan")
        plan_store.initialise()  # second call
        assert plan_store.read_master_plan() == "test plan"

    def test_is_initialised_true(self, plan_store: PlanStore):
        assert plan_store.is_initialised()

    def test_is_initialised_false(self, tmp_path: Path):
        store = PlanStore(tmp_path)
        assert not store.is_initialised()


# ──────────────────────────────────────────────────────────────────────
# Session state (read/write)
# ──────────────────────────────────────────────────────────────────────


class TestSession:
    def test_blank_session_defaults(self, plan_store: PlanStore):
        session = plan_store.read_session()
        assert session["turn"] == 0
        assert session["status"] == "idle"
        assert "token_usage" in session

    def test_update_session_returns_merged(self, plan_store: PlanStore):
        result = plan_store.update_session(turn=5, status="running")
        assert result["turn"] == 5
        assert result["status"] == "running"

    def test_increment_turn(self, plan_store: PlanStore):
        assert plan_store.increment_turn() == 1
        assert plan_store.increment_turn() == 2
        assert plan_store.increment_turn() == 3

    def test_write_and_read_session(self, plan_store: PlanStore):
        plan_store.write_session({"turn": 42, "status": "paused"})
        session = plan_store.read_session()
        assert session["turn"] == 42
        assert session["status"] == "paused"


# ──────────────────────────────────────────────────────────────────────
# Atomic writes
# ──────────────────────────────────────────────────────────────────────


class TestAtomicWrites:
    def test_no_tmp_file_left_behind(self, plan_store: PlanStore):
        """After a successful write, no .json.tmp file should exist."""
        plan_store.update_session(turn=1)
        session_dir = plan_store.root / ".aimandshoot"
        tmp_files = list(session_dir.glob("*.tmp"))
        assert tmp_files == [], f"Orphan tmp files found: {tmp_files}"

    def test_session_json_is_valid_json(self, plan_store: PlanStore):
        """session.json must always be valid JSON (atomic write guarantee)."""
        for i in range(20):
            plan_store.update_session(turn=i)
        raw = (plan_store.root / ".aimandshoot" / "session.json").read_text()
        data = json.loads(raw)
        assert data["turn"] == 19


# ──────────────────────────────────────────────────────────────────────
# Thread safety
# ──────────────────────────────────────────────────────────────────────


class TestThreadSafety:
    def test_concurrent_increment_turn(self, plan_store: PlanStore):
        """50 concurrent increment_turn() calls should produce turn=50."""
        errors = []

        def incrementer():
            try:
                for _ in range(10):
                    plan_store.increment_turn()
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=incrementer) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors, f"Thread errors: {errors}"
        assert plan_store.read_session()["turn"] == 50

    def test_concurrent_add_token_usage(self, plan_store: PlanStore):
        """Concurrent token tracking should not lose any data."""
        N = 20

        def add_usage(model_name: str):
            for _ in range(N):
                plan_store.add_token_usage(
                    model=model_name,
                    input_tokens=100,
                    output_tokens=50,
                    cost=0.01,
                    cache_write_tokens=10,
                    cache_read_tokens=5,
                )

        t1 = threading.Thread(target=add_usage, args=("sonnet",))
        t2 = threading.Thread(target=add_usage, args=("opus",))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        session = plan_store.read_session()
        usage = session["token_usage"]
        # Each thread writes N times, 100 input each → total 2*N*100
        assert usage["total_input_tokens"] == 2 * N * 100
        assert usage["total_output_tokens"] == 2 * N * 50
        assert abs(usage["total_cost"] - 2 * N * 0.01) < 1e-6

    def test_concurrent_audit_append(self, plan_store: PlanStore):
        """Concurrent audit appends must not interleave JSONL lines."""
        N = 30

        def append_events(prefix: str):
            for i in range(N):
                plan_store.append_audit("test_event", {"id": f"{prefix}_{i}"})

        t1 = threading.Thread(target=append_events, args=("A",))
        t2 = threading.Thread(target=append_events, args=("B",))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        events = plan_store.read_audit()
        assert len(events) == 2 * N
        # Each line must be valid JSON (no interleaving)
        raw_lines = (plan_store.root / ".aimandshoot" / "audit.jsonl").read_text().strip().splitlines()
        for line in raw_lines:
            json.loads(line)  # raises if malformed


# ──────────────────────────────────────────────────────────────────────
# Plan files
# ──────────────────────────────────────────────────────────────────────


class TestPlanFiles:
    def test_write_and_read_master_plan(self, plan_store: PlanStore):
        plan_store.write_master_plan("# My Plan\n\nBuild a thing.")
        assert "My Plan" in plan_store.read_master_plan()

    def test_subplan_read_write(self, plan_store: PlanStore):
        plan_store.write_subplan(1, "- [ ] task 1\n- [ ] task 2")
        content = plan_store.read_subplan(1)
        assert "task 1" in content
        assert "task 2" in content

    def test_list_subplans(self, plan_store: PlanStore):
        plan_store.write_subplan(1, "phase 1")
        plan_store.write_subplan(2, "phase 2")
        plan_store.write_subplan(3, "phase 3")
        phases = plan_store.list_subplans()
        assert phases == [1, 2, 3]

    def test_current_task_read_write_clear(self, plan_store: PlanStore):
        plan_store.write_current_task("Do the thing")
        assert plan_store.read_current_task() == "Do the thing"
        plan_store.clear_current_task()
        assert plan_store.read_current_task() == ""

    def test_human_note_read_write_clear(self, plan_store: PlanStore):
        plan_store.write_human_note("Use redis instead")
        assert plan_store.read_human_note() == "Use redis instead"
        plan_store.clear_human_note()
        assert plan_store.read_human_note() == ""

    def test_append_completed(self, plan_store: PlanStore):
        plan_store.append_completed("Turn 1: did stuff")
        plan_store.append_completed("Turn 2: more stuff")
        completed = plan_store.read_completed()
        assert "Turn 1" in completed
        assert "Turn 2" in completed


# ──────────────────────────────────────────────────────────────────────
# Snapshot management
# ──────────────────────────────────────────────────────────────────────


class TestSnapshots:
    def test_snapshot_file_creates_backup(self, plan_store: PlanStore):
        # Create a file in the project
        test_file = plan_store.root / "src" / "app.py"
        test_file.parent.mkdir()
        test_file.write_text("original content")

        plan_store.update_session(turn=1)
        plan_store.snapshot_file(1, "src/app.py")

        snapshot_path = plan_store.root / "outcomes" / "snapshots" / "turn_0001" / "src" / "app.py"
        assert snapshot_path.exists()
        assert snapshot_path.read_text() == "original content"

    def test_snapshot_new_file_returns_none(self, plan_store: PlanStore):
        """Snapshotting a path that doesn't exist should return None."""
        plan_store.update_session(turn=1)
        result = plan_store.snapshot_file(1, "brand_new_file.py")
        assert result is None


# ──────────────────────────────────────────────────────────────────────
# Audit log
# ──────────────────────────────────────────────────────────────────────


class TestAuditLog:
    def test_append_and_read(self, plan_store: PlanStore):
        plan_store.append_audit("test", {"key": "val"})
        events = plan_store.read_audit()
        assert len(events) == 1
        assert events[0]["event"] == "test"
        assert events[0]["key"] == "val"

    def test_read_audit_with_filter(self, plan_store: PlanStore):
        plan_store.append_audit("alpha", {"x": 1})
        plan_store.append_audit("beta", {"x": 2})
        plan_store.append_audit("alpha", {"x": 3})

        alphas = plan_store.read_audit(event_type="alpha")
        assert len(alphas) == 2
        betas = plan_store.read_audit(event_type="beta")
        assert len(betas) == 1

    def test_audit_events_have_timestamp(self, plan_store: PlanStore):
        plan_store.append_audit("evt", {})
        event = plan_store.read_audit()[0]
        assert "ts" in event
        assert event["ts"].endswith("+00:00") or "T" in event["ts"]
