"""
test_simulated_session.py — a whole session against the simulated model API.

dev/simulated_api.py plays both models: the architect's planning call returns
a two-phase plan, and each builder turn makes native tool calls before the
final XML. This drives init → run with the real orchestrator, tools, test
runner and plan store, with a scripted reviewer standing in for the human:
it approves passing turns and rejects the one turn the scenario gets wrong.

This is the same scenario `python dev/simulated_api.py init/start` runs
through the CLI and TUI (see README, "Try it without an API key"). Keeping it
in the suite stops the demo from rotting.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "dev"))

import simulated_api  # noqa: E402

from aimandshoot.engine import orchestrator as orch_mod  # noqa: E402
from aimandshoot.engine.orchestrator import Orchestrator, OrchestratorConfig  # noqa: E402
from aimandshoot.providers import router  # noqa: E402
from aimandshoot.ui.approvals import ApprovalResult, Decision  # noqa: E402


@pytest.fixture
def sim_orch(tmp_path: Path, monkeypatch) -> Orchestrator:
    monkeypatch.setenv("PROVIDER", "mock")
    for key in ("ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "VERTEX_PROJECT_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(router, "_build_client", lambda *a, **k: simulated_api.SimulatedClient())
    monkeypatch.setattr(simulated_api, "_attempts", {})
    cfg = OrchestratorConfig(
        root=tmp_path,
        approval_mode="manual",
        dashboard_enabled=False,
        test_command=simulated_api.TEST_COMMAND,
    )
    return Orchestrator(cfg)


def test_full_session_plans_builds_retries_and_completes(sim_orch, monkeypatch):
    reviews: list[tuple[int, bool | None]] = []

    def reviewer(summary, approval_mode):
        reviews.append((summary.turn, summary.tests_passed))
        if summary.tests_passed is False:
            return ApprovalResult(decision=Decision.REJECT, reject_note="Tests fail.")
        return ApprovalResult(decision=Decision.APPROVE)

    monkeypatch.setattr(orch_mod, "request_approval", reviewer)

    sim_orch.init_project("Build a temperature conversion module")
    store = sim_orch.store
    assert "Master plan" in store.read_master_plan()
    assert store.read_current_task().strip() == simulated_api.TASK_CREATE

    sim_orch.run()

    root = sim_orch.config.root
    # Every task ticked across both phases.
    plans = "".join(p.read_text() for p in sorted((root / "plans" / "subplans").glob("*.md")))
    for task in simulated_api.TASKS:
        assert f"- [x] {task}" in plans
    assert "- [ ]" not in plans

    # Turn 3's first attempt fails its tests and is rejected; the retry passes.
    assert (3, False) in reviews
    assert reviews[-1] == (4, True)
    assert "273.15" in (root / "tempconv.py").read_text()
    assert (root / "README.md").exists()

    # The project the agent built passes its own tests.
    result = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-t", "."],
        cwd=root, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "Ran 6 tests" in result.stderr

    session = store.read_session()
    assert session["turn"] == 4
    assert session["status"] == "complete"
