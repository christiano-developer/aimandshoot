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
from aimandshoot.ui.approvals import ApprovalResult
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
            # A real ApprovalResult, not a SimpleNamespace: a hand-rolled
            # stand-in silently drifts from the dataclass every time a field
            # is added.
            lambda summary, mode: ApprovalResult(decision=orch_mod.Decision.APPROVE),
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

    def test_bare_phase_heading_has_no_title(self):
        """"# Phase 1" with nothing after it kept its whole text as the title,
        and the renderer's own prefix made it "Phase 1: Phase 1"."""
        phases = parse_plan_for_dashboard("# Master", {1: "# Phase 1\n\n- [ ] a\n"})
        assert phases[0]["title"] == ""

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

    def _orch(
        self, tmp_path: Path, monkeypatch, mode: str, xml: str = _NO_OP_XML
    ) -> Orchestrator:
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
        _FakeConvo.script = [_resp(text=xml)]
        monkeypatch.setattr(orch_mod, "ModelConversation", _FakeConvo)
        monkeypatch.setattr(
            orch_mod,
            "request_approval",
            # A real ApprovalResult, not a SimpleNamespace: a hand-rolled
            # stand-in silently drifts from the dataclass every time a field
            # is added.
            lambda summary, mode: ApprovalResult(decision=orch_mod.Decision.APPROVE),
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

    def test_verified_no_op_is_progress_not_failure(
        self, tmp_path: Path, monkeypatch
    ):
        """Changing no files is the right answer when the code already does
        the job — as long as the turn checks a box to prove it looked."""
        verified = (
            "<task_result>Read app.js; both tasks are already implemented."
            "</task_result>"
            "<plan_diff><subplan_update>- [x] t\n- [x] u</subplan_update>"
            "</plan_diff>"
            "<outcome_summary><what_was_done>verified</what_was_done>"
            "</outcome_summary>"
        )
        orch = self._orch(tmp_path, monkeypatch, "auto", xml=verified)
        assert orch._execute_turn() is True
        text = orch.store.read_subplan(1)
        assert "- [x] t" in text and "- [x] u" in text
        assert not orch.store.read_session()["retry_counts"]  # not a failed turn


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
        """Task identity ignores spacing, but the merge writes the state onto
        the architect's line — the model's formatting is never adopted."""
        orch.store.initialise()
        orch.store.write_subplan(1, "# Phase 1\n\n- [ ] alpha  task\n")
        orch.store.update_session(active_phase=1)

        orch._finalise_turn(
            1, "t", _parsed(subplan_update="- [x]   alpha task\n", next_task="go")
        )
        assert orch.store.read_subplan(1) == "# Phase 1\n\n- [x] alpha  task\n"


class TestSubplanStateMerge:
    """A partial update naming only the tasks that changed is the shape live
    models send when verifying existing code — whole-file replacement rejected
    it, which is what stalled run 6 at 3/26 tasks."""

    def test_partial_update_ticks_only_named_tasks(self, orch: Orchestrator):
        orch.store.initialise()
        orch.store.write_subplan(
            1, "# Phase 1\n\n- [ ] alpha\n- [ ] beta\n- [ ] gamma\n"
        )
        orch.store.update_session(active_phase=1)

        orch._finalise_turn(
            1,
            "t",
            _parsed(subplan_update="- [x] alpha\n- [x] gamma\n", next_task="go"),
        )
        text = orch.store.read_subplan(1)
        assert "- [x] alpha" in text
        assert "- [ ] beta" in text  # untouched, still open
        assert "- [x] gamma" in text

    def test_surrounding_prose_is_preserved(self, orch: Orchestrator):
        orch.store.initialise()
        orch.store.write_subplan(
            1,
            "# Phase 1: Setup\n\nSome notes the architect wrote.\n\n"
            "- [ ] alpha\n    detail line\n- [ ] beta\n",
        )
        orch.store.update_session(active_phase=1)

        orch._finalise_turn(1, "t", _parsed(subplan_update="- [x] alpha\n"))
        text = orch.store.read_subplan(1)
        assert "Some notes the architect wrote." in text
        assert "    detail line" in text
        assert "# Phase 1: Setup" in text

    def test_one_unknown_task_rejects_whole_update(self, orch: Orchestrator):
        """A single invented task means the list is stale or fabricated — the
        rest of it cannot be trusted either."""
        orch.store.initialise()
        orch.store.write_subplan(1, "# Phase 1\n\n- [ ] alpha\n- [ ] beta\n")
        orch.store.update_session(active_phase=1)

        orch._finalise_turn(
            1,
            "t",
            _parsed(subplan_update="- [x] alpha\n- [x] not a real task\n"),
        )
        text = orch.store.read_subplan(1)
        assert "not a real task" not in text
        assert "- [x] alpha" in text  # fallback ticked the first open box
        assert "- [ ] beta" in text

    def test_regression_is_ignored(self, orch: Orchestrator):
        """A builder may report a task finished, never un-finish one."""
        orch.store.initialise()
        orch.store.write_subplan(1, "# Phase 1\n\n- [x] alpha\n- [ ] beta\n")
        orch.store.update_session(active_phase=1)

        orch._finalise_turn(
            1, "t", _parsed(subplan_update="- [ ] alpha\n- [x] beta\n")
        )
        text = orch.store.read_subplan(1)
        assert "- [x] alpha" in text  # not reopened
        assert "- [x] beta" in text

    def test_no_state_change_falls_back_to_first_open_box(self, orch: Orchestrator):
        """An echoed-unchanged checklist must not leave an approved turn with
        nothing to show for itself."""
        orch.store.initialise()
        orch.store.write_subplan(1, "# Phase 1\n\n- [ ] alpha\n- [ ] beta\n")
        orch.store.update_session(active_phase=1)

        orch._finalise_turn(
            1, "t", _parsed(subplan_update="- [ ] alpha\n- [ ] beta\n")
        )
        text = orch.store.read_subplan(1)
        assert "- [x] alpha" in text
        assert "- [ ] beta" in text


# ======================================================================
# Planning against a codebase that already exists
# ======================================================================


def _init_response(phases: dict, next_task: str = "first thing") -> str:
    """An architect init reply carrying the given phase subplans."""
    blocks = "".join(
        f'<phase number="{n}">{text}</phase>' for n, text in sorted(phases.items())
    )
    return (
        "<task_result><stack>JS</stack><test_command></test_command>"
        "<master_plan># Goal</master_plan>"
        f"<subplans>{blocks}</subplans></task_result>"
        f"<plan_diff><next_task>{next_task}</next_task></plan_diff>"
        "<outcome_summary><what_was_done>planned</what_was_done></outcome_summary>"
    )


class TestInitStartsAtFirstOpenTask:
    """The architect is asked to check off what the existing code already
    satisfies, so a brand-new plan can arrive part-way done. Turn 1 must not
    re-execute work it just declared finished."""

    def test_pre_checked_tasks_move_the_pointer(self, orch: Orchestrator):
        orch.store.initialise()
        orch._apply_init_plan(
            _init_response(
                {
                    1: "# Phase 1\n\n- [x] scaffold\n- [x] styles\n",
                    2: "# Phase 2\n\n- [ ] add search\n",
                },
                next_task="scaffold the app",
            )
        )
        assert orch.store.read_session()["active_phase"] == 2
        # The architect's next_task named already-finished work; the checkboxes
        # are the ground truth, so the derived task wins.
        assert "add search" in orch.store.read_current_task()
        assert "scaffold the app" not in orch.store.read_current_task()

    def test_fully_satisfied_plan_has_no_current_task(self, orch: Orchestrator):
        orch.store.initialise()
        orch._apply_init_plan(
            _init_response({1: "# Phase 1\n\n- [x] a\n- [x] b\n"}, next_task="do a")
        )
        assert orch.store.read_current_task().strip() == ""

    def test_unreconciled_plan_keeps_the_architects_task(self, orch: Orchestrator):
        """Nothing pre-checked — the greenfield path is unchanged."""
        orch.store.initialise()
        orch._apply_init_plan(
            _init_response({1: "# Phase 1\n\n- [ ] a\n- [ ] b\n"}, next_task="do a")
        )
        assert orch.store.read_session()["active_phase"] == 1
        assert orch.store.read_current_task().strip() == "do a"


class TestScanIncludesSources:
    """Planning from a directory tree alone means the architect cannot tell an
    empty file from a finished one."""

    def _project(self, tmp_path: Path) -> Path:
        (tmp_path / "app.js").write_text("function saveTodos() { return 1; }\n")
        (tmp_path / "index.html").write_text("<h1>Todo</h1>\n")
        (tmp_path / ".env").write_text("SECRET=hunter2\n")
        (tmp_path / "src").mkdir()
        (tmp_path / "src" / "util.py").write_text("def helper():\n    pass\n")
        return tmp_path

    def test_source_contents_reach_the_architect(self, tmp_path: Path):
        context = Orchestrator.scan_existing_project(self._project(tmp_path))
        assert "function saveTodos()" in context
        assert "def helper():" in context
        assert "### app.js" in context

    def test_secrets_are_never_read(self, tmp_path: Path):
        context = Orchestrator.scan_existing_project(self._project(tmp_path))
        assert "hunter2" not in context

    def test_sources_can_be_disabled(self, tmp_path: Path):
        context = Orchestrator.scan_existing_project(
            self._project(tmp_path), include_sources=False
        )
        assert "function saveTodos()" not in context
        assert "## Project Structure" in context

    def test_budget_is_respected(self, tmp_path: Path):
        root = self._project(tmp_path)
        (root / "big.js").write_text("// padding\n" * 20000)
        context = Orchestrator.scan_existing_project(root, char_budget=6000)
        assert len(context) < 12000  # bounded, even against a huge file

    def test_one_huge_file_does_not_starve_the_others(self, tmp_path: Path):
        """First-come-first-served let a 25KB app.js hide every other file —
        knowing which files are implemented beats reading one to the end."""
        root = self._project(tmp_path)
        (root / "a_huge.js").write_text("// padding\n" * 5000)
        context = Orchestrator.scan_existing_project(root, char_budget=12000)
        assert "### a_huge.js" in context
        assert "### app.js" in context
        assert "### index.html" in context

    def test_truncated_file_still_lists_its_symbols(self, tmp_path: Path):
        """A clipped body must still answer 'is this implemented?'."""
        root = tmp_path
        body = "// filler\n" * 3000 + "\nfunction deepInTheFile() {}\n"
        (root / "app.js").write_text(body)
        context = Orchestrator.scan_existing_project(root, char_budget=4000)
        assert "… (truncated)" in context or "more lines" in context
        assert "deepInTheFile" in context  # via the Defines: inventory

    def test_reconciliation_is_demanded_of_the_architect(self, tmp_path: Path):
        """The scan is useless if the prompt doesn't ask for pre-checked boxes."""
        import inspect

        source = inspect.getsource(Orchestrator.init_project)
        assert "RECONCILE THE PLAN WITH WHAT ALREADY EXISTS" in source


# ======================================================================
# Human replan carries its own trigger and reason
# ======================================================================


class TestHumanReplanIsLabelled:
    """A human asking for a different direction used to reach the architect
    as trigger='retry_exhausted' with no reason — indistinguishable from a
    builder that failed three times, so the plan came back unchanged."""

    def _orch(self, tmp_path: Path, monkeypatch, decision_raw: str):
        import aimandshoot.engine.orchestrator as orch_mod
        from aimandshoot.ui.approvals import _parse_decision

        cfg = OrchestratorConfig(
            root=tmp_path, api_key="k", dashboard_enabled=False
        )
        orch = Orchestrator(cfg)
        orch.store.initialise()
        orch.store.write_master_plan("# Goal")
        orch.store.write_subplan(1, "# P1\n\n- [ ] t\n")
        orch.store.update_session(active_phase=1)
        orch.store.write_current_task("do t")
        _FakeConvo.script = [_resp(text=_FINAL_XML)]
        monkeypatch.setattr(orch_mod, "ModelConversation", _FakeConvo)
        monkeypatch.setattr(
            orch_mod,
            "request_approval",
            lambda summary, mode: _parse_decision(decision_raw, []),
        )

        captured = {}

        def fake_escalate(task_name, history, trigger="retry_exhausted", reason=""):
            captured["trigger"] = trigger
            captured["reason"] = reason
            return False

        monkeypatch.setattr(orch, "_escalate_to_opus", fake_escalate)
        return orch, captured

    def test_reason_reaches_the_architect(self, tmp_path: Path, monkeypatch):
        orch, captured = self._orch(
            tmp_path, monkeypatch, "replan:plain html/css/js, no build step"
        )
        orch._execute_turn()
        assert captured["trigger"] == "human_replan"
        assert captured["reason"] == "plain html/css/js, no build step"

    def test_bare_replan_still_labelled_human(self, tmp_path: Path, monkeypatch):
        orch, captured = self._orch(tmp_path, monkeypatch, "o")
        orch._execute_turn()
        assert captured["trigger"] == "human_replan"
        assert captured["reason"] == ""


# ======================================================================
# A queued human task survives the turn it was typed during (run-8)
# ======================================================================


class TestQueuedHumanTask:
    """`/do` used to write `current_task.md` from the UI thread while the
    engine was finishing a turn. `_finalise_turn` rewrites that file
    unconditionally, so a task typed mid-turn was overwritten before the loop
    read it — the run reported itself complete and the user had to retype the
    task after "Session ended" for it to take. The pending task now has its own
    file and only the loop promotes it.
    """

    def _complete_project(self, orch: Orchestrator) -> None:
        orch.store.initialise()
        orch.store.write_subplan(1, "# Phase 1\n\n- [x] all done\n")
        orch.store.update_session(active_phase=1)
        orch.store.write_current_task("the last task")

    def test_finalise_turn_cannot_destroy_a_queued_task(self, orch: Orchestrator):
        self._complete_project(orch)

        # The human types /do while the turn is still finishing.
        orch.store.write_human_task("use a softer colour scheme")
        # …and the turn finishes, clearing the current task (every box ticked).
        orch._finalise_turn(1, "the last task", _parsed())
        assert orch.store.read_current_task().strip() == ""

        orch._promote_human_task()
        assert "softer colour scheme" in orch.store.read_current_task()
        assert orch.store.read_human_task() == ""  # consumed exactly once

    def test_promotion_runs_before_the_completion_check(self, orch: Orchestrator):
        """The loop must not declare the session complete with a task queued."""
        self._complete_project(orch)
        orch.store.clear_current_task()
        orch.store.write_human_task("redesign the header")

        executed = []

        def fake_turn():
            executed.append(orch.store.read_current_task())
            return False  # one turn, then stop

        orch._execute_turn = fake_turn
        orch._main_loop()

        assert len(executed) == 1, "the loop completed instead of running the task"
        assert "redesign the header" in executed[0]
        assert orch.store.read_session()["status"] != "complete"

    def test_a_human_turn_does_not_tick_a_plan_checkbox(self, orch: Orchestrator):
        """A task the human typed is not a task the plan described."""
        orch.store.initialise()
        orch.store.write_subplan(1, "# Phase 1\n\n- [ ] build the parser\n")
        orch.store.update_session(active_phase=1)
        orch.store.write_human_task("tweak the colours")
        orch._promote_human_task()

        orch._finalise_turn(1, "tweak the colours", _parsed())

        assert "- [ ] build the parser" in orch.store.read_subplan(1)

    def test_the_source_resets_so_the_next_turn_is_a_plan_turn(
        self, orch: Orchestrator
    ):
        orch.store.initialise()
        orch.store.write_subplan(1, "# Phase 1\n\n- [ ] a\n- [ ] b\n")
        orch.store.update_session(active_phase=1)
        orch.store.write_human_task("one-off tweak")
        orch._promote_human_task()
        assert orch.store.read_session()["current_task_source"] == "human"

        orch._finalise_turn(1, "one-off tweak", _parsed())
        assert orch.store.read_session()["current_task_source"] == "plan"

        # The plan resumes where it was, and now ticks normally again.
        orch._finalise_turn(2, "a", _parsed())
        assert "- [x] a" in orch.store.read_subplan(1)

    def test_a_builder_subplan_update_still_merges_on_a_human_turn(
        self, orch: Orchestrator
    ):
        """Skipping the auto-tick must not gag the builder: an update verified
        against the plan on disk is still a real progress report."""
        orch.store.initialise()
        orch.store.write_subplan(1, "# Phase 1\n\n- [ ] a\n- [ ] b\n")
        orch.store.update_session(active_phase=1)
        orch.store.write_human_task("also fix b while you are there")
        orch._promote_human_task()

        orch._finalise_turn(1, "t", _parsed(subplan_update="- [x] b\n"))

        text = orch.store.read_subplan(1)
        assert "- [x] b" in text
        assert "- [ ] a" in text  # nothing auto-ticked


class TestDashboardSeededFromSession:
    """A resumed session displayed "Architect 0 calls" and no cost: the
    dashboard counters started at zero and only the code paths that increment
    them ever wrote a value."""

    def test_run_seeds_counters_from_disk(self, orch: Orchestrator, monkeypatch):
        orch.store.initialise()
        orch.store.update_session(turn=7, opus_call_count=5)
        orch.store.add_token_usage("m", 10, 20, 0.42)

        seen = {}
        monkeypatch.setattr(
            orch.dashboard, "update_status", lambda **kw: seen.update(kw)
        )
        orch._seed_dashboard_from_session()

        assert seen["opus_call_count"] == 5
        assert seen["turn"] == 7
        assert seen["session_cost"] == pytest.approx(0.42)


class TestApproveNote:
    """`A` approves and attaches a note in one action. The note has to reach
    the *next* turn, which is delicate: `_finalise_turn` clears the note the
    finished turn consumed, so anything written before it is erased."""

    def _orch(self, tmp_path: Path, monkeypatch, note):
        from aimandshoot.engine import orchestrator as orch_mod

        orch = Orchestrator(
            OrchestratorConfig(root=tmp_path, api_key="k", dashboard_enabled=False)
        )
        orch.store.initialise()
        orch.store.write_subplan(1, "# Phase 1\n\n- [ ] a\n- [ ] b\n")
        orch.store.update_session(active_phase=1, status="idle")
        orch.store.write_current_task("do a")
        orch.store.write_human_note("the note this turn already consumed")
        _FakeConvo.script = [_resp(text=_FINAL_XML)]
        monkeypatch.setattr(orch_mod, "ModelConversation", _FakeConvo)
        monkeypatch.setattr(
            orch_mod,
            "request_approval",
            lambda summary, mode: ApprovalResult(
                decision=orch_mod.Decision.APPROVE, approve_note=note
            ),
        )
        return orch

    def test_note_survives_the_turn_it_was_written_in(
        self, tmp_path: Path, monkeypatch
    ):
        orch = self._orch(tmp_path, monkeypatch, "keep the CSS in one file")
        assert orch._execute_turn() is True
        assert orch.store.read_human_note() == "keep the CSS in one file"

    def test_plain_approval_leaves_no_note_behind(self, tmp_path: Path, monkeypatch):
        orch = self._orch(tmp_path, monkeypatch, None)
        assert orch._execute_turn() is True
        assert orch.store.read_human_note() == ""


class TestBashIsAudited:
    """`audit.jsonl` recorded file writes, turns, rollbacks and human
    commands — but not a single shell command. The one tool that can do
    anything left only a transcript line, which is why the browser launch was
    caught by someone happening to watch the screen at the time."""

    def _orch_and_call(self, tmp_path: Path, command: str):
        orch = Orchestrator(
            OrchestratorConfig(root=tmp_path, api_key="k", dashboard_enabled=False)
        )
        orch.store.initialise()
        tc = SimpleNamespace(id="t1", name="run_bash", input={"command": command})
        orch._run_builder_tool(tc, orch._make_tool_config(3), turn=3, file_diffs=[])
        return orch.store.read_audit(event_type="run_bash")

    def test_an_allowed_command_is_recorded(self, tmp_path: Path):
        events = self._orch_and_call(tmp_path, "echo hello")
        assert len(events) == 1
        assert events[0]["command"] == "echo hello"
        assert events[0]["verdict"] == "ok"
        assert events[0]["turn"] == 3

    def test_a_refused_command_is_recorded_too(self, tmp_path: Path):
        """The refusals are the interesting half of the trail."""
        events = self._orch_and_call(tmp_path, 'open -a "Google Chrome" index.html')
        assert len(events) == 1
        assert events[0]["verdict"] == "refused"

    def test_the_refusal_reaches_the_model_as_an_error(self, tmp_path: Path):
        orch = Orchestrator(
            OrchestratorConfig(root=tmp_path, api_key="k", dashboard_enabled=False)
        )
        orch.store.initialise()
        tc = SimpleNamespace(
            id="t1", name="run_bash", input={"command": "npm install left-pad"}
        )
        msg = orch._run_builder_tool(tc, orch._make_tool_config(1), 1, [])
        assert msg.is_error
        # It is told what it may use instead, so it can recover in this turn.
        assert "Allowed:" in msg.output
