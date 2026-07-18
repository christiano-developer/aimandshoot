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
# Checkbox-driven plan advancement
# ======================================================================

PHASE_TWO_TASKS = "# Phase 1: Setup\n\n- [ ] Create `index.html`:\n  - header\n  - footer\n- [ ] Create `style.css`.\n"


class TestPlanAdvancement:
    def test_mark_first_open_task_done(self, orch: Orchestrator):
        orch.store.initialise()
        orch.store.write_subplan(1, "# P1\n\n- [x] done\n- [>] active\n- [ ] later\n")
        orch._mark_first_open_task_done(1)
        text = orch.store.read_subplan(1)
        assert "- [x] active" in text
        assert "- [ ] later" in text  # only the first open box flips

    def test_next_open_task_includes_detail_lines(self, orch: Orchestrator):
        orch.store.initialise()
        orch.store.write_subplan(1, PHASE_TWO_TASKS)
        phase, block = orch._next_open_task()
        assert phase == 1
        assert block.startswith("- [ ] Create `index.html`:")
        assert "header" in block
        assert "style.css" not in block  # stops at the next checkbox

    def test_next_open_task_advances_past_checked_phase(self, orch: Orchestrator):
        orch.store.initialise()
        orch.store.write_subplan(1, "# P1\n\n- [x] a\n- [x] b\n")
        orch.store.write_subplan(2, "# P2\n\n- [ ] first of phase two\n")
        phase, block = orch._next_open_task()
        assert phase == 2
        assert "first of phase two" in block

    def test_next_open_task_none_when_all_checked(self, orch: Orchestrator):
        orch.store.initialise()
        orch.store.write_subplan(1, "# P1\n\n- [x] a\n")
        assert orch._next_open_task() is None

    def test_finalise_without_plan_diff_keeps_session_alive(self, orch: Orchestrator):
        """A model that omits subplan_update/next_task must not end the
        project: the executed task gets checked off and the next open subplan
        task becomes the current task."""
        orch.store.initialise()
        orch.store.write_subplan(1, PHASE_TWO_TASKS)
        orch.store.update_session(active_phase=1)
        orch.store.write_current_task("Create index.html")
        parsed = SimpleNamespace(
            plan_diff=SimpleNamespace(
                subplan_update=None,
                master_plan_changed=False,
                master_plan_update=None,
                next_task=None,
                raw="",
            ),
            outcome_summary=SimpleNamespace(
                what_was_done="built the page",
                files_changed=["index.html"],
                decisions_locked=None,
                flag="",
            ),
            has_flag=False,
        )
        orch._finalise_turn(1, "Create index.html", parsed)
        assert "- [x] Create `index.html`:" in orch.store.read_subplan(1)
        current = orch.store.read_current_task()
        assert "style.css" in current  # derived next open task
        assert current.strip()  # session must NOT look complete


class TestInitTestCommandSanitised:
    def test_comment_test_command_treated_as_empty(self, orch: Orchestrator):
        orch.store.initialise()
        response = (
            "<task_result><stack>html</stack>"
            "<test_command># No automated tests required.</test_command>"
            "<master_plan># Plan</master_plan>"
            "<subplans><phase number=\"1\"># P1\n- [ ] t</phase></subplans>"
            "</task_result>"
            "<plan_diff><master_plan_changed>true</master_plan_changed>"
            "<next_task>t</next_task></plan_diff>"
            "<outcome_summary><what_was_done>init</what_was_done>"
            "<files_changed></files_changed></outcome_summary>"
        )
        orch._apply_init_plan(response)
        assert orch.config.test_command == ""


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
