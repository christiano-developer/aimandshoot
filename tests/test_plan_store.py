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


# ---------------------------------------------------------------------------
# Target-project development logs (AGENTS.md / AI_LOG.md)
# ---------------------------------------------------------------------------


class TestTargetDevLogs:
    def test_ai_log_seeded_with_header_on_first_write(self, plan_store: PlanStore):
        plan_store.append_ai_log("## Turn 0001 — setup\n**Outcome:** did setup")
        text = (plan_store.root / "AI_LOG.md").read_text()
        assert text.startswith("# AI_LOG.md")
        assert "Turn 0001" in text

    def test_ai_log_newest_first(self, plan_store: PlanStore):
        plan_store.append_ai_log("## Turn 0001 — first")
        plan_store.append_ai_log("## Turn 0002 — second")
        text = (plan_store.root / "AI_LOG.md").read_text()
        assert text.index("Turn 0002") < text.index("Turn 0001")
        # header written exactly once
        assert text.count("# AI_LOG.md") == 1

    def test_agents_milestones_newest_first(self, plan_store: PlanStore):
        plan_store.append_agents_milestone("- **2026-07-18 — Phase 1 complete.**")
        plan_store.append_agents_milestone("- **2026-07-19 — Phase 2 complete.**")
        text = (plan_store.root / "AGENTS.md").read_text()
        assert text.startswith("# AGENTS.md")
        assert text.index("Phase 2") < text.index("Phase 1")

    def test_logs_are_independent_files(self, plan_store: PlanStore):
        plan_store.append_ai_log("## Turn 0001 — x")
        assert not (plan_store.root / "AGENTS.md").exists()


class TestFinaliseTurnDevLogs:
    def _orchestrator(self, tmp_path):
        from aimandshoot.engine.orchestrator import Orchestrator, OrchestratorConfig

        cfg = OrchestratorConfig(root=tmp_path, dashboard_enabled=False)
        orch = Orchestrator(cfg)
        orch.store.initialise()
        return orch

    def _parsed(self, subplan_update=""):
        from types import SimpleNamespace

        return SimpleNamespace(
            plan_diff=SimpleNamespace(
                subplan_update=subplan_update,
                master_plan_changed=False,
                master_plan_update="",
                next_task="next thing",
                raw="",
            ),
            outcome_summary=SimpleNamespace(
                what_was_done="implemented the widget",
                files_changed=["widget.py"],
                decisions_locked="use dataclasses",
                flag="",
            ),
            has_flag=False,
        )

    def test_finalise_writes_ai_log_block(self, tmp_path):
        orch = self._orchestrator(tmp_path)
        # three tasks: auto-check marks 'b', 'c' keeps the phase incomplete
        orch.store.write_subplan(1, "# Phase 1: Core\n- [x] a\n- [ ] b\n- [ ] c\n")
        orch.store.update_session(active_phase=1)
        orch._finalise_turn(
            3, "build widget", self._parsed(), tests_passed=True, decision="approve"
        )
        text = (tmp_path / "AI_LOG.md").read_text()
        assert "Turn 0003" in text and "build widget" in text
        assert "implemented the widget" in text
        assert "tests passed" in text
        assert "approve" in text
        # phase not complete → no milestone yet
        assert not (tmp_path / "AGENTS.md").exists()

    def test_phase_completion_adds_agents_milestone(self, tmp_path):
        orch = self._orchestrator(tmp_path)
        orch.store.write_subplan(1, "# Phase 1: Core\n- [x] a\n- [>] b\n")
        orch.store.update_session(active_phase=1)
        # this turn's plan diff marks the last task complete
        parsed = self._parsed(subplan_update="# Phase 1: Core\n- [x] a\n- [x] b\n")
        orch._finalise_turn(4, "task b", parsed, tests_passed=True)
        agents = (tmp_path / "AGENTS.md").read_text()
        assert "Phase 1: Core complete." in agents
        assert "turn 4" in agents

    def test_already_complete_phase_adds_no_duplicate_milestone(self, tmp_path):
        orch = self._orchestrator(tmp_path)
        orch.store.write_subplan(1, "# Phase 1: Core\n- [x] a\n- [x] b\n")
        orch.store.update_session(active_phase=1)
        orch._finalise_turn(5, "extra", self._parsed(), tests_passed=None)
        assert not (tmp_path / "AGENTS.md").exists()


class TestArchivePlans:
    """A new goal in an existing project retires the old plan. Overwriting it
    in place left orphan subplans that the engine later picked up as work."""

    def _seeded(self, tmp_path):
        store = PlanStore(tmp_path)
        store.initialise()
        store.write_master_plan("# Old goal")
        for phase in (1, 2, 3):
            store.write_subplan(phase, f"# Phase {phase}\n\n- [ ] old {phase}\n")
        store.write_current_task("old task")
        store.append_completed("Turn 1: did a thing")
        store.update_session(turn=9, active_phase=3, retry_counts={"t": {"count": 2}})
        return store

    def test_plan_files_move_into_the_archive(self, tmp_path):
        store = self._seeded(tmp_path)
        dest = store.archive_plans()
        moved = {p.name for p in dest.rglob("*") if p.is_file()}
        assert {"master_plan.md", "current_task.md", "completed.md"} <= moved
        assert {"phase1.md", "phase2.md", "phase3.md"} <= moved

    def test_no_orphan_subplans_remain(self, tmp_path):
        store = self._seeded(tmp_path)
        store.archive_plans()
        assert store.list_subplans() == []
        assert store.read_master_plan().strip() == ""
        assert store.read_current_task().strip() == ""

    def test_turn_counter_and_cost_survive(self, tmp_path):
        """outcomes/ and snapshots/ are keyed by turn — restarting the counter
        would overwrite the previous plan's records and corrupt rollback."""
        store = self._seeded(tmp_path)
        store.archive_plans()
        assert store.read_session()["turn"] == 9

    def test_phase_pointer_and_retries_reset(self, tmp_path):
        store = self._seeded(tmp_path)
        store.archive_plans()
        session = store.read_session()
        assert session["active_phase"] == 1
        assert session["retry_counts"] == {}

    def test_returns_none_when_there_is_no_plan(self, tmp_path):
        store = PlanStore(tmp_path)
        store.initialise()
        assert store.archive_plans() is None

    def test_two_archives_do_not_collide(self, tmp_path):
        store = self._seeded(tmp_path)
        first = store.archive_plans()
        store.write_master_plan("# Second goal")
        store.write_subplan(1, "# Phase 1\n\n- [ ] new\n")
        second = store.archive_plans()
        assert first != second
        assert first.exists() and second.exists()

    def test_store_is_usable_immediately_after(self, tmp_path):
        store = self._seeded(tmp_path)
        store.archive_plans()
        store.write_master_plan("# New goal")
        store.write_subplan(1, "# Phase 1\n\n- [ ] fresh\n")
        assert store.list_subplans() == [1]
        assert "New goal" in store.read_master_plan()


class TestDurableConstraints:
    """A steering note applies to one turn; a constraint has to hold for every
    turn or the run drifts straight back — one live run installed the
    dependencies it had been told not to use, one turn later."""

    def test_add_and_read(self, plan_store: PlanStore):
        plan_store.initialise()
        plan_store.add_constraint("no external dependencies")
        plan_store.add_constraint("plain HTML/CSS/JS")
        text = plan_store.read_constraints()
        assert "- no external dependencies" in text
        assert "- plain HTML/CSS/JS" in text

    def test_duplicates_are_ignored(self, plan_store: PlanStore):
        plan_store.initialise()
        plan_store.add_constraint("no external deps")
        plan_store.add_constraint("no  external   deps")  # same rule, sloppy spacing
        assert plan_store.read_constraints().count("no external deps") == 1

    def test_blank_is_not_stored(self, plan_store: PlanStore):
        plan_store.initialise()
        plan_store.add_constraint("   ")
        assert plan_store.read_constraints() == ""

    def test_clear(self, plan_store: PlanStore):
        plan_store.initialise()
        plan_store.add_constraint("no external deps")
        plan_store.clear_constraints()
        assert plan_store.read_constraints() == ""

    def test_constraints_survive_archiving(self, plan_store: PlanStore):
        """A constraint describes the project, not the plan — a new goal in
        the same codebase inherits it."""
        plan_store.initialise()
        plan_store.write_master_plan("# Old goal")
        plan_store.write_subplan(1, "# P1\n\n- [ ] a\n")
        plan_store.add_constraint("no external dependencies")

        plan_store.archive_plans()

        assert "no external dependencies" in plan_store.read_constraints()
        assert plan_store.read_master_plan().strip() == ""


class TestPendingHumanTask:
    """A task queued with `/do` lives in its own file. Sharing
    `current_task.md` with the engine meant `_finalise_turn` overwrote a task
    typed mid-turn, and the run announced itself complete with the human's
    instruction already gone."""

    def test_round_trip(self, plan_store: PlanStore):
        plan_store.initialise()
        assert plan_store.read_human_task() == ""
        plan_store.write_human_task("  use a softer colour scheme  ")
        assert plan_store.read_human_task() == "use a softer colour scheme"
        plan_store.clear_human_task()
        assert plan_store.read_human_task() == ""

    def test_queued_task_is_independent_of_the_current_task(
        self, plan_store: PlanStore
    ):
        plan_store.initialise()
        plan_store.write_current_task("the plan's task")
        plan_store.write_human_task("the human's task")
        plan_store.clear_current_task()  # what _finalise_turn does at the end
        assert plan_store.read_human_task() == "the human's task"

    def test_a_pending_task_is_retired_with_the_plan(self, plan_store: PlanStore):
        """A new goal archives the old plan; a task queued against that plan
        must not survive into the new one."""
        plan_store.initialise()
        plan_store.write_master_plan("# Old goal")
        plan_store.write_human_task("finish the old header")

        plan_store.archive_plans()

        assert plan_store.read_human_task() == ""
