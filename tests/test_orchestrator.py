"""
test_orchestrator.py — Tests for orchestrator run-loop behaviour that doesn't
need a live model: truncation detection, the output-cap boost, the init-prompt
subplan contract, and dashboard plan parsing.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from aimandshoot.engine.orchestrator import Orchestrator, OrchestratorConfig
from aimandshoot.ui.dashboard import parse_plan_for_dashboard


@pytest.fixture
def orch(tmp_path: Path) -> Orchestrator:
    cfg = OrchestratorConfig(
        root=tmp_path, api_key="test-key", dashboard_enabled=False
    )
    return Orchestrator(cfg)


# ======================================================================
# Truncation detection + output-cap boost
# ======================================================================


class TestTruncationDetection:
    @pytest.mark.parametrize("stop_reason", ["MAX_TOKENS", "max_tokens", "LENGTH"])
    def test_truncated_stop_reasons(self, stop_reason):
        resp = SimpleNamespace(stop_reason=stop_reason)
        assert Orchestrator._is_truncated(resp)

    @pytest.mark.parametrize("stop_reason", ["end_turn", "STOP", "unknown", None, ""])
    def test_normal_stop_reasons(self, stop_reason):
        resp = SimpleNamespace(stop_reason=stop_reason)
        assert not Orchestrator._is_truncated(resp)


class TestOutputBoost:
    def test_no_boost_uses_effort_preset(self, orch: Orchestrator):
        assert orch._router_config().max_tokens == 8192  # medium preset

    def test_boost_doubles_cap(self, orch: Orchestrator):
        orch._output_token_boost = 1
        assert orch._router_config().max_tokens == 16384
        orch._output_token_boost = 2
        assert orch._router_config().max_tokens == 32768

    def test_boost_respects_ceiling(self, orch: Orchestrator):
        orch.config.effort = "high"  # base cap 16384
        orch._output_token_boost = 2
        assert orch._router_config().max_tokens == Orchestrator._OUTPUT_CAP_CEILING

    def test_boost_applies_over_explicit_override(self, orch: Orchestrator):
        orch.config.max_output_tokens = 2000
        orch._output_token_boost = 1
        assert orch._router_config().max_tokens == 4000


# ======================================================================
# File-op extraction feedback
# ======================================================================


class TestApplyFileChanges:
    @staticmethod
    def _parsed(raw: str):
        return SimpleNamespace(task_result=SimpleNamespace(raw=raw))

    def test_documented_write_file_syntax_is_extracted(self, orch: Orchestrator):
        orch.store.initialise()  # audit log lives under .aimandshoot/
        raw = (
            "Creating the page.\n"
            '<write_file path="index.html">\n<h1>hello</h1>\n</write_file>'
        )
        diffs = orch._apply_file_changes(1, self._parsed(raw))
        assert len(diffs) == 1
        assert (orch.config.root / "index.html").read_text() == "\n<h1>hello</h1>\n"

    def test_blocked_write_is_reported_not_silent(self, orch: Orchestrator, caplog):
        raw = '<write_file path="plans/master_plan.md">overwrite</write_file>'
        with caplog.at_level("WARNING", logger="aimandshoot.engine.orchestrator"):
            diffs = orch._apply_file_changes(1, self._parsed(raw))
        assert diffs == []
        assert not (orch.config.root / "plans" / "master_plan.md").exists()
        assert any("rejected" in r.getMessage() for r in caplog.records)


# ======================================================================
# Dashboard plan parsing
# ======================================================================


class TestPhaseTitleParsing:
    def test_phase_prefix_stripped_from_heading(self):
        phases = parse_plan_for_dashboard(
            "# Master",
            {1: "# Phase 1: Structure & Style Foundation\n\n- [ ] task one\n"},
        )
        assert phases[0]["title"] == "Structure & Style Foundation"

    def test_plain_heading_kept(self):
        phases = parse_plan_for_dashboard(
            "# Master", {2: "# Core Functionality\n\n- [x] done task\n"}
        )
        assert phases[0]["title"] == "Core Functionality"

    def test_checkbox_tasks_counted(self):
        phases = parse_plan_for_dashboard(
            "# Master",
            {1: "# Phase 1: X\n\n- [x] a\n- [ ] b\n- [>] c\n"},
        )
        statuses = [t["status"] for t in phases[0]["tasks"]]
        assert statuses == ["complete", "pending", "active"]

    def test_numbered_lists_yield_no_tasks(self):
        # Documented limitation the init prompt now guards against: only
        # "- [ ]" checkboxes count as tasks.
        phases = parse_plan_for_dashboard(
            "# Master", {1: "# Phase 1: X\n\n1. **Create index.html**\n2. do more\n"}
        )
        assert phases[0]["tasks"] == []
