"""
test_structured_orchestrator.py — The engine side of roadmap Phase 2.

Builder turns finish with a submit_turn tool call; architect init and replan
finish with submit_plan / submit_replan. These tests play the model: each
scripted response below is what a model would send, fed through a
ModelConversation double into the real orchestrator, with the real plan
store on disk. No provider, no network, no API key.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

import aimandshoot.engine.orchestrator as orch_mod
from aimandshoot.engine.orchestrator import Orchestrator, OrchestratorConfig
from aimandshoot.providers.router import RouterResponse, ToolCall
from aimandshoot.ui.approvals import ApprovalResult


def _resp(text="", tool_calls=None, stop_reason="end_turn"):
    return RouterResponse(
        text=text,
        model="m",
        input_tokens=10,
        output_tokens=5,
        cost=0.001,
        retries=0,
        stop_reason=stop_reason,
        provider="mock",
        tool_calls=tool_calls or [],
    )


def _submit(name: str, payload: dict, call_id: str = "s1") -> ToolCall:
    return ToolCall(call_id, name, payload)


class _Convo:
    """Scripted ModelConversation double. Records what it was offered and
    every tool-result batch it was sent."""

    script: list = []
    instances: list = []

    def __init__(self, model, config=None, api_key=None, **kwargs):
        self.model = model
        self.config = config
        self.sent: list = []
        self._i = 0
        type(self).instances.append(self)

    @property
    def offered(self) -> list:
        return [t["name"] for t in (self.config.tools or [])]

    def start(self, prompt_text, cached_blocks=None):
        self.prompt = prompt_text
        return self._next()

    def send_tool_results(self, results):
        self.sent.append(results)
        return self._next()

    def _next(self):
        resp = self.script[min(self._i, len(self.script) - 1)]
        self._i += 1
        return resp


@pytest.fixture(autouse=True)
def _reset_convo(monkeypatch):
    _Convo.script = []
    _Convo.instances = []
    monkeypatch.setattr(orch_mod, "ModelConversation", _Convo)


def _audit(orch: Orchestrator) -> list:
    path = orch.config.root / ".aimandshoot" / "audit.jsonl"
    events = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    return [e for e in events if e["event"] == "structured_output"]


@pytest.fixture
def orch(tmp_path: Path, monkeypatch) -> Orchestrator:
    cfg = OrchestratorConfig(root=tmp_path, api_key="k", dashboard_enabled=False)
    o = Orchestrator(cfg)
    o.store.initialise()
    o.store.write_master_plan("# Goal")
    o.store.write_subplan(1, "# Phase 1\n\n- [ ] create model\n- [ ] build API\n")
    o.store.write_subplan(2, "# Phase 2\n\n- [ ] write README\n")
    o.store.update_session(active_phase=1, status="idle")
    o.store.write_current_task("create model")
    monkeypatch.setattr(
        orch_mod,
        "request_approval",
        lambda summary, mode: ApprovalResult(decision=orch_mod.Decision.APPROVE),
    )
    return o


TURN = {
    "summary": "Wrote the model.",
    "completed_tasks": ["create model"],
    "next_task": "build API",
    "what_was_done": "Created model.py.",
    "files_changed": ["model.py"],
}


# ======================================================================
# Builder turn: submit_turn
# ======================================================================


class TestBuilderSubmission:
    def test_submit_turn_is_offered_alongside_file_tools(self, orch):
        _Convo.script = [_resp(tool_calls=[_submit("submit_turn", TURN)])]
        orch._execute_turn()
        offered = _Convo.instances[0].offered
        assert "submit_turn" in offered
        assert "write_file" in offered and "read_file" in offered

    def test_valid_submission_advances_the_plan(self, orch):
        _Convo.script = [
            _resp(tool_calls=[ToolCall("w1", "write_file", {"path": "model.py", "content": "x"})]),
            _resp(tool_calls=[_submit("submit_turn", TURN)]),
        ]
        assert orch._execute_turn() is True
        assert "- [x] create model" in orch.store.read_subplan(1)
        assert "- [ ] build API" in orch.store.read_subplan(1)
        assert orch.store.read_current_task().strip() == "build API"
        assert [e["outcome"] for e in _audit(orch)] == ["structured"]
        # The turn ends on the accepted submission — no reply is sent to it.
        assert len(_Convo.instances[0].sent) == 1

    def test_file_tools_in_the_same_response_run_first(self, orch):
        """A model may write its last file and submit in one response; the
        write must land before the submission is accepted."""
        _Convo.script = [
            _resp(
                tool_calls=[
                    ToolCall("w1", "write_file", {"path": "model.py", "content": "x"}),
                    _submit("submit_turn", TURN),
                ]
            )
        ]
        assert orch._execute_turn() is True
        assert (orch.config.root / "model.py").read_text() == "x"
        assert "- [x] create model" in orch.store.read_subplan(1)
        assert "model.py" in orch.store.read_last_outcome()

    def test_invalid_submission_is_sent_back_and_corrected(self, orch):
        bad = dict(TURN, completed_tasks="create model")  # string, not a list
        _Convo.script = [
            _resp(tool_calls=[_submit("submit_turn", bad, "s1")]),
            _resp(tool_calls=[_submit("submit_turn", TURN, "s2")]),
        ]
        assert orch._execute_turn() is True
        rejection = _Convo.instances[0].sent[0][0]
        assert rejection.is_error
        assert rejection.tool_call_id == "s1"
        assert "completed_tasks must be array" in rejection.output
        assert "- [x] create model" in orch.store.read_subplan(1)
        outcomes = [e["outcome"] for e in _audit(orch)]
        assert outcomes == ["rejected", "structured"]
        assert "completed_tasks must be array, got string" in _audit(orch)[0]["problems"]

    def test_every_tool_call_gets_a_result_when_a_submission_is_rejected(self, orch):
        """Anthropic requires a tool_result for every tool_use in the turn."""
        _Convo.script = [
            _resp(
                tool_calls=[
                    ToolCall("w1", "write_file", {"path": "a.txt", "content": "a"}),
                    _submit("submit_turn", {"summary": "s"}, "s1"),
                ]
            ),
            _resp(tool_calls=[_submit("submit_turn", TURN, "s2")]),
        ]
        orch._execute_turn()
        first_batch = _Convo.instances[0].sent[0]
        assert [r.tool_call_id for r in first_batch] == ["w1", "s1"]
        assert not first_batch[0].is_error and first_batch[1].is_error

    def test_never_valid_fails_into_the_retry_path(self, orch):
        _Convo.script = [_resp(tool_calls=[_submit("submit_turn", {"summary": "s"})])]
        assert orch._execute_turn() is True
        assert orch.store.read_session().get("retry_counts")
        assert "- [ ] create model" in orch.store.read_subplan(1)  # untouched
        assert len(_Convo.instances[0].sent) == Orchestrator._MAX_TOOL_ITERATIONS

    def test_submission_after_the_last_tool_batch_is_accepted(self, orch):
        """The cap stops the loop answering — a lone valid submission in the
        final response still finishes the turn."""
        reads = [_resp(tool_calls=[ToolCall("r", "list_files", {"path": "."})])] * (
            Orchestrator._MAX_TOOL_ITERATIONS
        )
        _Convo.script = reads + [_resp(tool_calls=[_submit("submit_turn", TURN)])]
        assert orch._execute_turn() is True
        assert "- [x] create model" in orch.store.read_subplan(1)

    def test_submission_beside_unrun_file_tools_at_the_cap_is_refused(self, orch):
        reads = [_resp(tool_calls=[ToolCall("r", "list_files", {"path": "."})])] * (
            Orchestrator._MAX_TOOL_ITERATIONS
        )
        last = _resp(
            tool_calls=[
                ToolCall("w", "write_file", {"path": "late.txt", "content": "x"}),
                _submit("submit_turn", TURN),
            ]
        )
        _Convo.script = reads + [last]
        assert orch._execute_turn() is True
        assert not (orch.config.root / "late.txt").exists()
        assert "- [ ] create model" in orch.store.read_subplan(1)
        assert orch.store.read_session().get("retry_counts")

    def test_truncated_submission_raises_the_cap(self, orch):
        _Convo.script = [
            _resp(
                tool_calls=[_submit("submit_turn", {"summary": "s"})],
                stop_reason="max_tokens",
            )
        ]
        assert orch._execute_turn() is True
        assert orch._output_token_boost == 1
        assert _Convo.instances[0].sent == []  # no futile correction round
        assert "- [ ] create model" in orch.store.read_subplan(1)

    def test_unknown_task_text_is_refused_by_the_merge(self, orch):
        """Structured input does not bypass the plan guard: a task that is
        not on disk is still refused, and the executed task is ticked."""
        _Convo.script = [
            _resp(tool_calls=[_submit("submit_turn", dict(TURN, completed_tasks=["invented"]))])
        ]
        orch._execute_turn()
        text = orch.store.read_subplan(1)
        assert "invented" not in text
        assert "- [x] create model" in text

    def test_phase_field_routes_the_update(self, orch):
        orch.store.write_subplan(1, "# Phase 1\n\n- [x] create model\n- [x] build API\n")
        orch.store.write_current_task("write README")
        payload = dict(TURN, completed_tasks=["write README"], phase=2, next_task=None)
        _Convo.script = [_resp(tool_calls=[_submit("submit_turn", payload)])]
        orch._execute_turn()
        assert "- [x] write README" in orch.store.read_subplan(2)

    def test_code_quoted_in_a_structured_summary_is_not_written(self, orch):
        summary = 'Example:\n<write_file path="evil.txt">nope</write_file>'
        _Convo.script = [_resp(tool_calls=[_submit("submit_turn", dict(TURN, summary=summary))])]
        orch._execute_turn()
        assert not (orch.config.root / "evil.txt").exists()

    def test_flag_is_reported(self, orch, monkeypatch):
        printed = []
        monkeypatch.setattr(orch.dashboard, "print", lambda msg: printed.append(msg))
        _Convo.script = [_resp(tool_calls=[_submit("submit_turn", dict(TURN, flag="Which DB?"))])]
        orch._execute_turn()
        assert any("Which DB?" in p for p in printed)


class TestBuilderLegacyFallback:
    XML = (
        "<task_result>done</task_result>"
        "<plan_diff><subplan_update>- [x] create model</subplan_update>"
        "<next_task>build API</next_task></plan_diff>"
        "<outcome_summary><what_was_done>did</what_was_done></outcome_summary>"
    )

    def test_xml_text_reply_still_works_and_is_audited(self, orch):
        _Convo.script = [_resp(text=self.XML)]
        assert orch._execute_turn() is True
        assert "- [x] create model" in orch.store.read_subplan(1)
        assert [e["outcome"] for e in _audit(orch)] == ["legacy_xml"]

    def test_neither_submission_nor_xml_is_a_failed_attempt(self, orch):
        _Convo.script = [_resp(text="All done!")]
        assert orch._execute_turn() is True
        retry = orch.store.read_session()["retry_counts"]
        history = json.dumps(retry)
        assert "submit_turn" in history  # the failure tells the model what to do
        assert "- [ ] create model" in orch.store.read_subplan(1)


# ======================================================================
# Architect init: submit_plan
# ======================================================================

PLAN = {
    "stack": "Python/pytest",
    "test_command": "python -m pytest tests/ -x -q",
    "master_plan": "# Todo app",
    "phases": [
        {
            "number": 1,
            "title": "Core",
            "tasks": [
                {"description": "create model", "done": True},
                {"description": "build API", "done": False},
            ],
        },
        {"number": 2, "title": "Ship", "tasks": [{"description": "write README", "done": False}]},
    ],
    "next_task": "create model",
}


@pytest.fixture
def fresh(tmp_path: Path) -> Orchestrator:
    cfg = OrchestratorConfig(root=tmp_path, api_key="k", dashboard_enabled=False)
    return Orchestrator(cfg)


class TestInitSubmission:
    def test_plan_is_written_from_the_submission(self, fresh):
        _Convo.script = [_resp(tool_calls=[_submit("submit_plan", PLAN)])]
        fresh.init_project("a todo app")
        assert _Convo.instances[0].offered == ["submit_plan"]
        assert "submit_plan" in _Convo.instances[0].prompt
        assert fresh.store.read_master_plan().strip() == "# Todo app"
        assert fresh.store.read_subplan(1).startswith("# Phase 1: Core")
        assert "- [x] create model" in fresh.store.read_subplan(1)
        assert "- [ ] write README" in fresh.store.read_subplan(2)
        session = fresh.store.read_session()
        assert session["stack"] == "Python/pytest"
        assert session["test_command"] == "python -m pytest tests/ -x -q"
        # Pre-checked work is skipped: the first open task is the pointer.
        assert "build API" in fresh.store.read_current_task()
        assert [e["outcome"] for e in _audit(fresh)] == ["structured"]

    def test_one_correction_round(self, fresh):
        bad = dict(PLAN, phases=[])
        _Convo.script = [
            _resp(tool_calls=[_submit("submit_plan", bad, "p1")]),
            _resp(tool_calls=[_submit("submit_plan", PLAN, "p2")]),
        ]
        fresh.init_project("a todo app")
        sent = _Convo.instances[0].sent[0][0]
        assert sent.is_error and "at least one phase" in sent.output
        assert "- [ ] build API" in fresh.store.read_subplan(1)
        # Both calls are billed.
        assert fresh.store.read_session()["token_usage"]["total_cost"] == pytest.approx(0.002)

    def test_still_invalid_after_correction_writes_nothing(self, fresh):
        _Convo.script = [_resp(tool_calls=[_submit("submit_plan", {"stack": "x"})])]
        with pytest.raises(RuntimeError, match="plan schema"):
            fresh.init_project("a todo app")
        assert fresh.store.list_subplans() == []
        assert len(_Convo.instances[0].sent) == Orchestrator._MAX_SUBMIT_REPAIRS

    def test_text_reply_falls_back_to_legacy_xml(self, fresh):
        text = (
            "<task_result><stack>html</stack><test_command></test_command>"
            "<master_plan># Page</master_plan>"
            '<subplans><phase number="1"># P1\n\n- [ ] make page</phase></subplans>'
            "</task_result><plan_diff><next_task>make page</next_task></plan_diff>"
            "<outcome_summary><what_was_done>planned</what_was_done></outcome_summary>"
        )
        _Convo.script = [_resp(text=text)]
        fresh.init_project("a page")
        assert "- [ ] make page" in fresh.store.read_subplan(1)
        assert fresh.store.read_current_task().strip() == "make page"
        assert [e["outcome"] for e in _audit(fresh)] == ["legacy_xml"]


# ======================================================================
# Architect replan: submit_replan
# ======================================================================


class TestReplanSubmission:
    def test_replan_rewrites_only_what_it_names(self, orch):
        payload = {
            "summary": "Split the API task.",
            "phases": [
                {
                    "number": 1,
                    "title": "Core",
                    "tasks": [
                        {"description": "create model", "done": True},
                        {"description": "GET endpoints", "done": False},
                        {"description": "POST endpoints", "done": False},
                    ],
                }
            ],
            "next_task": "GET endpoints",
        }
        _Convo.script = [_resp(tool_calls=[_submit("submit_replan", payload)])]
        assert orch._escalate_to_opus("create model", ["failed"]) is True
        assert _Convo.instances[0].offered == ["submit_replan"]
        assert "- [ ] GET endpoints" in orch.store.read_subplan(1)
        assert orch.store.read_subplan(2).startswith("# Phase 2")  # untouched
        assert orch.store.read_master_plan().strip() == "# Goal"  # omitted → kept
        assert orch.store.read_current_task().strip() == "GET endpoints"

    def test_replan_prompt_asks_for_the_submission(self, orch):
        _Convo.script = [_resp(tool_calls=[_submit("submit_replan", {"summary": "s", "next_task": "n"})])]
        orch._escalate_to_opus("create model", [])
        assert "submit_replan" in _Convo.instances[0].prompt

    def test_invalid_replan_stops_without_touching_the_plan(self, orch):
        before = orch.store.read_subplan(1)
        _Convo.script = [_resp(tool_calls=[_submit("submit_replan", {"summary": "nothing"})])]
        assert orch._escalate_to_opus("create model", []) is False
        assert orch.store.read_subplan(1) == before
        assert orch.store.read_current_task().strip() == "create model"

    def test_truncated_replan_retries_with_a_bigger_cap(self, orch):
        _Convo.script = [
            _resp(tool_calls=[_submit("submit_replan", {})], stop_reason="max_tokens")
        ]
        assert orch._escalate_to_opus("create model", []) is True
        assert orch._output_token_boost == 1

    def test_legacy_xml_replan_still_applies(self, orch):
        text = (
            "<task_result>r</task_result>"
            "<plan_diff><subplan_update># Phase 1\n\n- [ ] redo model</subplan_update>"
            "<next_task>redo model</next_task></plan_diff>"
            "<outcome_summary><what_was_done>replanned</what_was_done></outcome_summary>"
        )
        _Convo.script = [_resp(text=text)]
        assert orch._escalate_to_opus("create model", []) is True
        assert "- [ ] redo model" in orch.store.read_subplan(1)
        assert [e["outcome"] for e in _audit(orch)] == ["legacy_xml"]


# ======================================================================
# The repo's mock provider, end to end (PROVIDER=mock)
# ======================================================================


class TestMockProviderSpeaksTheContract:
    @pytest.fixture(autouse=True)
    def _real_convo(self, monkeypatch, tmp_path):
        # Undo the module-level double: these go through the real
        # ModelConversation and the scripted SmartMockClient.
        from aimandshoot.providers.router import ModelConversation

        monkeypatch.setattr(orch_mod, "ModelConversation", ModelConversation)
        monkeypatch.setattr(time, "sleep", lambda s: None)
        monkeypatch.setenv("PROVIDER", "mock")
        monkeypatch.setenv("MOCK_MODE", "realistic")
        monkeypatch.setenv("MOCK_PROJECT_ROOT", str(tmp_path))

    def _orch(self, tmp_path):
        cfg = OrchestratorConfig(
            root=tmp_path, api_key="k", approval_mode="auto", dashboard_enabled=False
        )
        return Orchestrator(cfg)

    def test_init_then_turns_all_structured(self, tmp_path):
        o = self._orch(tmp_path)
        o.init_project("todo app")
        assert "- [ ] create Todo model" in o.store.read_subplan(1)
        assert o.config.test_command == "python -m pytest tests/ -x -q"
        o.config.test_command = ""  # the mock's todo app has no Flask installed here
        for _ in range(2):
            assert o._execute_turn() is True
        subplan = o.store.read_subplan(1)
        assert "- [x] create Todo model" in subplan
        assert "- [x] implement storage" in subplan
        assert (tmp_path / "src" / "storage.py").exists()
        outcomes = [e["outcome"] for e in _audit(o)]
        assert outcomes == ["structured"] * 3
        assert "legacy_xml" not in outcomes

    def test_escalation_through_the_mock(self, tmp_path):
        o = self._orch(tmp_path)
        o.init_project("todo app")
        assert o._escalate_to_opus("create Todo model", ["failed"]) is True
        assert "KeyError" in o.store.read_current_task()
