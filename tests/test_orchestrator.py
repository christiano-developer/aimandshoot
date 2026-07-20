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
# Builder tool loop
# ======================================================================

_NO_OP_XML = (
    "<task_result>Verified everything already works.</task_result>"
    "<plan_diff></plan_diff>"
    "<outcome_summary><what_was_done>confirmed phase complete</what_was_done>"
    "</outcome_summary>"
)


_FINAL_XML = (
    "<task_result>done</task_result>"
    "<plan_diff><subplan_update>- [x] t\n- [ ] u</subplan_update>"
    "<next_task>next</next_task></plan_diff>"
    "<outcome_summary><what_was_done>did</what_was_done>"
    "<files_changed>claimed.txt</files_changed></outcome_summary>"
)


def _resp(text="", tool_calls=None, stop_reason="end_turn"):
    from aimandshoot.providers.router import RouterResponse

    return RouterResponse(
        text=text,
        model="m",
        input_tokens=10,
        output_tokens=5,
        cost=0.0,
        retries=0,
        stop_reason=stop_reason,
        provider="mock",
        tool_calls=tool_calls or [],
    )


class _FakeConvo:
    """Scripted ModelConversation double — repeats the last response when
    the script runs out (used to exercise the iteration cap)."""

    script: list = []
    last: "_FakeConvo | None" = None

    def __init__(self, model, config=None, api_key=None, **kwargs):
        self.config = config
        self.sent_results: list = []
        self._i = 0
        type(self).last = self

    def start(self, prompt_text, cached_blocks=None):
        return self._next()

    def send_tool_results(self, results):
        self.sent_results.append(results)
        return self._next()

    def _next(self):
        resp = self.script[min(self._i, len(self.script) - 1)]
        self._i += 1
        return resp


class TestBuilderToolLoop:
    @pytest.fixture
    def loop_orch(self, tmp_path: Path, monkeypatch) -> Orchestrator:
        import aimandshoot.engine.orchestrator as orch_mod

        cfg = OrchestratorConfig(
            root=tmp_path, api_key="k", dashboard_enabled=False
        )
        orch = Orchestrator(cfg)
        orch.store.initialise()
        orch.store.write_master_plan("# Goal")
        orch.store.write_subplan(1, "# P1\n\n- [ ] t\n- [ ] u\n")
        orch.store.update_session(active_phase=1, status="idle")
        orch.store.write_current_task("do t")
        monkeypatch.setattr(orch_mod, "ModelConversation", _FakeConvo)
        monkeypatch.setattr(
            orch_mod,
            "request_approval",
            lambda summary, mode: SimpleNamespace(
                decision=orch_mod.Decision.APPROVE,
                reject_note=None,
                edited_files=None,
            ),
        )
        return orch

    def test_write_applied_and_ok_fed_back(self, loop_orch: Orchestrator):
        from aimandshoot.providers.router import ToolCall

        _FakeConvo.script = [
            _resp(
                tool_calls=[
                    ToolCall("t1", "write_file", {"path": "hello.txt", "content": "hi"})
                ]
            ),
            _resp(text=_FINAL_XML),
        ]
        assert loop_orch._execute_turn() is True
        assert (loop_orch.config.root / "hello.txt").read_text() == "hi"
        result = _FakeConvo.last.sent_results[0][0]
        assert not result.is_error
        assert "OK" in result.output

    def test_rejection_reason_fed_back(self, loop_orch: Orchestrator):
        from aimandshoot.providers.router import ToolCall

        _FakeConvo.script = [
            _resp(
                tool_calls=[
                    ToolCall(
                        "t1",
                        "str_replace",
                        {"path": "missing.js", "old_str": "a", "new_str": "b"},
                    )
                ]
            ),
            _resp(text=_FINAL_XML),
        ]
        assert loop_orch._execute_turn() is True
        result = _FakeConvo.last.sent_results[0][0]
        assert result.is_error
        assert result.output  # the reason, not silence

    def test_read_file_returns_content(self, loop_orch: Orchestrator):
        from aimandshoot.providers.router import ToolCall

        (loop_orch.config.root / "app.js").write_text("const x = 1;\n")
        _FakeConvo.script = [
            _resp(tool_calls=[ToolCall("t1", "read_file", {"path": "app.js"})]),
            _resp(text=_FINAL_XML),
        ]
        loop_orch._execute_turn()
        result = _FakeConvo.last.sent_results[0][0]
        assert result.output == "const x = 1;\n"

    def test_iteration_cap_fails_turn(self, loop_orch: Orchestrator):
        from aimandshoot.providers.router import ToolCall

        _FakeConvo.script = [
            _resp(tool_calls=[ToolCall("t1", "read_file", {"path": "nope"})]),
        ]
        assert loop_orch._execute_turn() is True
        # The turn must fail into the retry path, not hang or approve a no-op.
        retry_counts = loop_orch.store.read_session().get("retry_counts", {})
        assert retry_counts
        calls = _FakeConvo.last
        assert len(calls.sent_results) == Orchestrator._MAX_TOOL_ITERATIONS
        # The last batch tells the model its tool budget is gone.
        assert "exhausted" in calls.sent_results[-1][-1].output

    def test_dev_log_files_are_ground_truth(self, loop_orch: Orchestrator):
        """The AI_LOG Files line must record what was applied, not the
        model's files_changed claim (which says claimed.txt)."""
        from aimandshoot.providers.router import ToolCall

        _FakeConvo.script = [
            _resp(
                tool_calls=[
                    ToolCall("t1", "write_file", {"path": "real.txt", "content": "x"})
                ]
            ),
            _resp(text=_FINAL_XML),
        ]
        loop_orch._execute_turn()
        ai_log = (loop_orch.config.root / "AI_LOG.md").read_text()
        assert "**Files:** real.txt" in ai_log
        assert "claimed.txt" not in ai_log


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


# ======================================================================
# Phase pointer + subplan routing (run-5 corruption)
# ======================================================================


def _parsed(subplan_update=None, next_task=None, what="did work"):
    return SimpleNamespace(
        plan_diff=SimpleNamespace(
            subplan_update=subplan_update,
            master_plan_changed=False,
            master_plan_update=None,
            next_task=next_task,
            raw="",
        ),
        outcome_summary=SimpleNamespace(
            what_was_done=what,
            files_changed=[],
            decisions_locked=None,
            flag="",
        ),
        has_flag=False,
    )


class TestSubplanRouting:
    """Run 5 wrote a Phase 3 checkbox list into phase1.md, destroying Phase 1's
    tasks, because subplan updates always went to `active_phase`."""

    def test_update_naming_another_phase_goes_to_that_phase(self, orch: Orchestrator):
        orch.store.initialise()
        orch.store.write_subplan(1, "# Phase 1\n\n- [ ] one\n")
        orch.store.write_subplan(3, "# Phase 3\n\n- [ ] three\n")
        orch.store.update_session(active_phase=1)

        update = "# Phase 3: Filters\n\n- [x] three\n"
        orch._finalise_turn(1, "t", _parsed(subplan_update=update, next_task="go on"))

        assert "one" in orch.store.read_subplan(1)  # phase 1 survived
        assert "- [x] three" in orch.store.read_subplan(3)

    def test_unlabelled_update_goes_to_active_phase(self, orch: Orchestrator):
        orch.store.initialise()
        orch.store.write_subplan(2, "# Phase 2\n\n- [ ] two\n")
        orch.store.update_session(active_phase=2)

        orch._finalise_turn(
            1, "t", _parsed(subplan_update="- [x] two\n", next_task="go on")
        )
        assert "- [x] two" in orch.store.read_subplan(2)

    def test_update_naming_unknown_phase_is_dropped(self, orch: Orchestrator):
        orch.store.initialise()
        orch.store.write_subplan(1, "# Phase 1\n\n- [ ] one\n- [ ] two\n")
        orch.store.update_session(active_phase=1)

        orch._finalise_turn(
            1,
            "t",
            _parsed(subplan_update="# Phase 9\n\n- [x] ghost\n", next_task="go on"),
        )
        text = orch.store.read_subplan(1)
        assert "ghost" not in text
        assert "- [x] one" in text  # fell back to the ordered-checkbox rule
        assert "- [ ] two" in text


class TestActivePhaseAdvances:
    """`active_phase` used to move only when the model omitted <next_task>;
    live models supply it every turn, so the pointer never advanced at all."""

    def test_advances_when_phase_completes_despite_next_task(
        self, orch: Orchestrator
    ):
        orch.store.initialise()
        orch.store.write_subplan(1, "# Phase 1\n\n- [ ] last one\n")
        orch.store.write_subplan(2, "# Phase 2\n\n- [ ] start here\n")
        orch.store.update_session(active_phase=1)

        # Model supplies next_task — the old code took the branch that never
        # touched active_phase.
        orch._finalise_turn(1, "t", _parsed(next_task="whatever comes next"))

        assert orch.store.read_session()["active_phase"] == 2

    def test_stays_put_while_phase_has_open_tasks(self, orch: Orchestrator):
        orch.store.initialise()
        orch.store.write_subplan(1, "# Phase 1\n\n- [ ] a\n- [ ] b\n")
        orch.store.write_subplan(2, "# Phase 2\n\n- [ ] later\n")
        orch.store.update_session(active_phase=1)

        orch._finalise_turn(1, "t", _parsed(next_task="do b"))
        assert orch.store.read_session()["active_phase"] == 1

    def test_milestone_names_the_phase_that_completed(self, orch: Orchestrator):
        orch.store.initialise()
        orch.store.write_subplan(1, "# Phase 1: Structure\n\n- [ ] last one\n")
        orch.store.write_subplan(2, "# Phase 2\n\n- [ ] start here\n")
        orch.store.update_session(active_phase=1)

        orch._finalise_turn(1, "t", _parsed(next_task="next"))
        agents = (orch.config.root / "AGENTS.md").read_text()
        assert "Phase 1: Structure complete" in agents


# ======================================================================
# Failure handling: auth aborts, no-op turns
# ======================================================================


class _RaisingConvo:
    """ModelConversation double whose first call raises `exc`."""

    exc: Exception = RuntimeError("boom")

    def __init__(self, model, config=None, api_key=None, **kwargs):
        pass

    def start(self, prompt_text, cached_blocks=None):
        raise type(self).exc

    def send_tool_results(self, results):  # pragma: no cover - never reached
        raise type(self).exc


class TestAuthErrorAborts:
    """A 401 once burned three retries plus an architect escalation before
    quitting with the reason off-screen."""

    @pytest.fixture
    def auth_orch(self, tmp_path: Path, monkeypatch) -> Orchestrator:
        import aimandshoot.engine.orchestrator as orch_mod
        from aimandshoot.providers.router import AuthError

        cfg = OrchestratorConfig(root=tmp_path, api_key="k", dashboard_enabled=False)
        orch = Orchestrator(cfg)
        orch.store.initialise()
        orch.store.write_master_plan("# Goal")
        orch.store.write_subplan(1, "# P1\n\n- [ ] t\n")
        orch.store.update_session(active_phase=1)
        orch.store.write_current_task("do t")
        _RaisingConvo.exc = AuthError("Authentication failed (401): nope")
        monkeypatch.setattr(orch_mod, "ModelConversation", _RaisingConvo)
        return orch

    def test_turn_stops_the_loop(self, auth_orch: Orchestrator):
        assert auth_orch._execute_turn() is False

    def test_no_retry_is_recorded(self, auth_orch: Orchestrator):
        auth_orch._execute_turn()
        assert auth_orch.store.read_session().get("retry_counts", {}) == {}

    def test_session_marked_errored(self, auth_orch: Orchestrator):
        auth_orch._execute_turn()
        assert auth_orch.store.read_session()["status"] == "error"

    def test_plain_router_error_still_retries(self, auth_orch: Orchestrator):
        from aimandshoot.providers.router import RouterError

        _RaisingConvo.exc = RouterError("500 upstream")
        assert auth_orch._execute_turn() is True
        assert auth_orch.store.read_session()["retry_counts"]


class TestNoOpTurn:
    """With no test command `tests_passed` is None, so auto-approve used to
    rubber-stamp a turn that wrote nothing and claimed the phase was done."""

    def _orch(self, tmp_path: Path, monkeypatch, mode: str) -> Orchestrator:
        import aimandshoot.engine.orchestrator as orch_mod

        cfg = OrchestratorConfig(
            root=tmp_path, api_key="k", approval_mode=mode, dashboard_enabled=False
        )
        orch = Orchestrator(cfg)
        orch.store.initialise()
        orch.store.write_master_plan("# Goal")
        orch.store.write_subplan(1, "# P1\n\n- [ ] t\n- [ ] u\n")
        orch.store.update_session(active_phase=1)
        orch.store.write_current_task("do t")
        _FakeConvo.script = [_resp(text=_NO_OP_XML)]
        monkeypatch.setattr(orch_mod, "ModelConversation", _FakeConvo)
        monkeypatch.setattr(
            orch_mod,
            "request_approval",
            lambda summary, mode: SimpleNamespace(
                decision=orch_mod.Decision.APPROVE,
                reject_note=None,
                edited_files=None,
            ),
        )
        return orch

    def test_auto_mode_retries_instead_of_advancing(self, tmp_path: Path, monkeypatch):
        orch = self._orch(tmp_path, monkeypatch, "auto")
        assert orch._execute_turn() is True
        assert "- [ ] t" in orch.store.read_subplan(1)  # no checkbox ticked
        assert orch.store.read_session()["retry_counts"]

    def test_manual_mode_still_defers_to_the_human(self, tmp_path: Path, monkeypatch):
        orch = self._orch(tmp_path, monkeypatch, "manual")
        assert orch._execute_turn() is True
        assert "- [x] t" in orch.store.read_subplan(1)  # human approved it


class TestSubplanRewriteRejected:
    """A builder reports progress; changing the task list is replanning and
    belongs to the architect. Without this a stale list silently replaces a
    different phase's tasks."""

    def test_different_task_list_is_rejected(self, orch: Orchestrator):
        orch.store.initialise()
        orch.store.write_subplan(1, "# Phase 1\n\n- [ ] keep me\n- [ ] and me\n")
        orch.store.update_session(active_phase=1)

        orch._finalise_turn(
            1,
            "t",
            _parsed(subplan_update="- [x] something else entirely\n", next_task="go"),
        )
        text = orch.store.read_subplan(1)
        assert "something else entirely" not in text
        assert "- [x] keep me" in text  # fell back to ticking the first box
        assert "- [ ] and me" in text

    def test_checkbox_only_change_is_accepted(self, orch: Orchestrator):
        orch.store.initialise()
        orch.store.write_subplan(1, "# Phase 1\n\n- [ ] alpha\n- [ ] beta\n")
        orch.store.update_session(active_phase=1)

        orch._finalise_turn(
            1,
            "t",
            _parsed(
                subplan_update="# Phase 1\n\n- [x] alpha\n- [x] beta\n", next_task="go"
            ),
        )
        text = orch.store.read_subplan(1)
        assert "- [x] alpha" in text and "- [x] beta" in text

    def test_whitespace_reformatting_still_accepted(self, orch: Orchestrator):
        orch.store.initialise()
        orch.store.write_subplan(1, "# Phase 1\n\n- [ ] alpha  task\n")
        orch.store.update_session(active_phase=1)

        orch._finalise_turn(
            1, "t", _parsed(subplan_update="- [x]   alpha task\n", next_task="go")
        )
        assert "- [x]   alpha task" in orch.store.read_subplan(1)
