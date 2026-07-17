"""
conftest.py — Shared fixtures for the entire test suite.

Key fixtures:
    tmp_project   — a disposable project root with plans/ and .aimandshoot/ dirs
    plan_store    — a PlanStore pointing at tmp_project
    tool_config   — a ToolConfig for testing tool safety guards
    seeded_store  — a PlanStore with master plan, subplan, session pre-populated
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from aimandshoot.state.plan_store import PlanStore
from aimandshoot.tools.base import ToolConfig


# ---------------------------------------------------------------------------
# Disposable project directory
# ---------------------------------------------------------------------------

@pytest.fixture
def tmp_project(tmp_path: Path) -> Path:
    """Return a temporary directory that looks like an aimandshoot project."""
    return tmp_path


@pytest.fixture
def plan_store(tmp_project: Path) -> PlanStore:
    """Return an initialised PlanStore backed by a temp directory."""
    store = PlanStore(tmp_project)
    store.initialise()
    return store


@pytest.fixture
def tool_config(tmp_project: Path) -> ToolConfig:
    """Return a ToolConfig rooted at the temp project with safe defaults."""
    return ToolConfig(
        root=tmp_project,
        whitelist=[],
        blacklist=[],
        max_file_bytes=1_000_000,
        sandbox=False,
        snapshot_fn=None,
    )


@pytest.fixture
def sandbox_config(tmp_project: Path) -> ToolConfig:
    """ToolConfig with sandbox=True for testing sandbox mode."""
    return ToolConfig(
        root=tmp_project,
        whitelist=[],
        blacklist=[],
        max_file_bytes=1_000_000,
        sandbox=True,
        snapshot_fn=None,
    )


# ---------------------------------------------------------------------------
# Pre-seeded store (for assembler / audit / orchestrator tests)
# ---------------------------------------------------------------------------

SAMPLE_MASTER_PLAN = """\
# Build a FastAPI Todo App

## Goal
Build a full-featured REST API for managing todo items using FastAPI and SQLite.

## Phases
1. Project scaffolding and database setup
2. CRUD endpoints implementation
3. Testing and documentation

## Constraints
- Use SQLite for storage
- Follow REST best practices
"""

SAMPLE_SUBPLAN = """\
# Phase 1: Scaffolding

- [x] Create project structure
- [>] Set up database models
- [ ] Configure SQLite connection
- [ ] Add health check endpoint
"""

SAMPLE_CURRENT_TASK = """\
# Set up database models

Create SQLAlchemy models for TodoItem with fields:
- id (int, primary key)
- title (str, max 200)
- completed (bool, default False)
- created_at (datetime, auto)
"""


@pytest.fixture
def seeded_store(plan_store: PlanStore) -> PlanStore:
    """PlanStore pre-populated with a realistic plan state."""
    plan_store.write_master_plan(SAMPLE_MASTER_PLAN)
    plan_store.write_subplan(1, SAMPLE_SUBPLAN)
    plan_store.write_current_task(SAMPLE_CURRENT_TASK)
    plan_store.update_session(
        turn=3,
        status="running",
        active_phase=1,
        stack="Python/FastAPI/pytest",
        opus_call_count=1,
    )
    return plan_store
