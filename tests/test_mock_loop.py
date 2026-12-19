"""
test_mock_loop.py — The scripted mock through the real tool-use pipeline.

SmartMockClient speaks the Anthropic conversation shape (tool_use blocks on
the first leg, final XML after tool results), so these tests exercise the
ModelConversation → orchestrator tool loop end-to-end with no network:
real prompts, real tool execution, real files on disk.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from aimandshoot.engine.orchestrator import Orchestrator, OrchestratorConfig
from aimandshoot.providers.mock_runner import SmartMockClient


@pytest.fixture(autouse=True)
def _fast_mock(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)  # skip fake latency


# ======================================================================
# Client legs
# ======================================================================


class TestSmartMockLegs:
    def test_first_leg_returns_tool_use(self):
        client = SmartMockClient()
        r = client.messages.create(
            messages=[{"role": "user", "content": "p"}], tools=[{"name": "write_file"}]
        )
        assert r.stop_reason == "tool_use"
        assert r.content[0].type == "tool_use"
        assert r.content[0].name == "write_file"
        assert r.content[0].input["path"] == "src/models.py"

    def test_second_leg_returns_final_xml(self):
        client = SmartMockClient()
        client.messages.create(
            messages=[{"role": "user", "content": "p"}], tools=[{"name": "write_file"}]
        )
        r = client.messages.create(
            messages=[
                {"role": "user", "content": "p"},
                {"role": "assistant", "content": []},
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "mock_tu_0",
                         "content": "OK", "is_error": False}
                    ],
                },
            ],
            tools=[{"name": "write_file"}],
        )
        assert r.stop_reason == "end_turn"
        assert "<task_result>" in r.content[0].text
        assert "<write_file" not in r.content[0].text  # ops went through tools

    def test_single_shot_without_tools_gets_final_xml(self):
        """call_model (architect init/replan) never declares tools — it must
        get parseable XML, not tool_use blocks."""
        client = SmartMockClient()
        r = client.messages.create(messages=[{"role": "user", "content": "p"}])
        assert r.stop_reason == "end_turn"
        assert "<task_result>" in r.content[0].text


    def test_second_leg_calls_submit_turn_when_offered(self):
        client = SmartMockClient()
        tools = [{"name": "write_file"}, {"name": "submit_turn"}]
        client.messages.create(messages=[{"role": "user", "content": "p"}], tools=tools)
        r = client.messages.create(
            messages=[
                {"role": "user", "content": "p"},
                {"role": "assistant", "content": []},
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "mock_tu_0",
                         "content": "OK", "is_error": False}
                    ],
                },
            ],
            tools=tools,
        )
        assert r.content[0].type == "tool_use"
        assert r.content[0].name == "submit_turn"
        assert r.content[0].input["completed_tasks"] == ["create Todo model"]
        assert r.content[0].input["files_changed"] == ["src/models.py"]

    def test_architect_tools_get_submissions_not_file_ops(self):
        client = SmartMockClient()
        for name in ("submit_plan", "submit_replan"):
            r = client.messages.create(
                messages=[{"role": "user", "content": "p"}], tools=[{"name": name}]
            )
            assert [b.name for b in r.content] == [name]


# ======================================================================
# Orchestrator end-to-end (PROVIDER=mock)
# ======================================================================


@pytest.fixture
def mock_orch(tmp_path: Path, monkeypatch) -> Orchestrator:
    monkeypatch.setenv("PROVIDER", "mock")
    monkeypatch.setenv("MOCK_MODE", "realistic")
    monkeypatch.setenv("MOCK_PROJECT_ROOT", str(tmp_path))
    cfg = OrchestratorConfig(
        root=tmp_path,
        api_key="test-key",
        approval_mode="auto",
        dashboard_enabled=False,
    )
    orch = Orchestrator(cfg)
    orch.store.initialise()
    orch.store.write_master_plan("# Todo app")
    orch.store.write_subplan(
        1,
        "# Phase 1\n\n- [ ] create Todo model\n- [ ] implement storage\n"
        "- [ ] build API\n- [ ] write tests\n",
    )
    orch.store.update_session(active_phase=1, status="idle")
    orch.store.write_current_task("create Todo model")
    return orch


class TestMockEndToEnd:
    def test_turn_one_writes_model_file(self, mock_orch: Orchestrator):
        assert mock_orch._execute_turn() is True
        assert (mock_orch.config.root / "src" / "models.py").exists()

    def test_str_replace_lands_on_file_written_earlier(self, mock_orch: Orchestrator):
        """Script turn 3 edits models.py (written turn 1) via str_replace —
        the exactly-once edit must apply through the tool loop."""
        for _ in range(3):
            assert mock_orch._execute_turn() is True
        text = (mock_orch.config.root / "src" / "models.py").read_text()
        assert "def validate" in text
        assert (mock_orch.config.root / "src" / "storage.py").exists()

    def test_audit_records_actual_writes(self, mock_orch: Orchestrator):
        mock_orch._execute_turn()
        audit = (
            mock_orch.config.root / ".aimandshoot" / "audit.jsonl"
        ).read_text()
        assert '"file_write"' in audit
        assert "src/models.py" in audit
