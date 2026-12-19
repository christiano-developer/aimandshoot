"""
context_scenario.py — A scripted, realistic builder turn for measuring context.

The stock SmartMockClient writes files and submits — two model calls, no
reads — so it never exercises what makes a tool-use turn expensive. This
module plays the builder the way a real one works a medium task: list the
tree, read the files involved, edit, run the tests, read again, fix, re-run,
re-read a file it already has, add a test file, re-run, submit. Twelve
model calls.

It drives the REAL Orchestrator and the REAL ModelConversation (provider
"mock", Anthropic-shaped history) — only the client underneath is scripted,
and it records the size of every request's `messages`, which is exactly
what a provider would bill as input. No network, no API key, no spend.

Deliberately independent of engine/context.py so the same scenario can be
run against code from before that module existed (the before/after numbers
in the PR come from running `run_scenario` on both trees).
"""

from __future__ import annotations

import json
import types
from pathlib import Path

# Project files the builder works on — sized like a small real module set.
_API_PY = '"""api.py — HTTP handlers."""\n' + "".join(
    f"\n\ndef handler_{i}(request):\n"
    f'    """Handle route {i}."""\n'
    f"    payload = request.json()\n"
    f"    item = storage.get(payload['id'])\n"
    f"    return {{'status': 200, 'route': {i}, 'item': item}}\n"
    for i in range(40)
)
_MODELS_PY = '"""models.py — data models."""\n' + "".join(
    f"\n\n@dataclass\nclass Model{i}:\n"
    f'    """Model {i}."""\n'
    f"    id: str\n    name: str = ''\n    value_{i}: int = 0\n"
    for i in range(30)
)
_STORAGE_PY = '"""storage.py — persistence."""\n' + "".join(
    f"\n\ndef op_{i}(key):\n"
    f'    """Storage op {i}."""\n'
    f"    data = _load()\n    return data.get(key, {i})\n"
    for i in range(45)
)
PROJECT_FILES = {
    "src/api.py": _API_PY,
    "src/models.py": _MODELS_PY,
    "src/storage.py": _STORAGE_PY,
    "README.md": "# Demo\n\nA demo service.\n",
}

_FAIL_OUTPUT = (
    "============================= test session starts ==============================\n"
    + "".join(f"tests/test_api.py::test_route_{i} PASSED\n" for i in range(30))
    + "tests/test_api.py::test_missing FAILED\n"
    + "E   KeyError: 'id'\n" * 3
    + "=========================== short test summary info ============================\n"
    + "FAILED tests/test_api.py::test_missing - KeyError: 'id'\n"
    + "1 failed, 30 passed in 0.42s\n"
)
_PASS_OUTPUT = (
    "".join(f"tests/test_api.py::test_route_{i} PASSED\n" for i in range(31))
    + "31 passed in 0.40s\n"
)
_PASS_OUTPUT_2 = (
    "".join(f"tests/test_api.py::test_route_{i} PASSED\n" for i in range(31))
    + "tests/test_api_errors.py::test_404 PASSED\n32 passed in 0.44s\n"
)

_NEW_TEST = '"""test_api_errors.py."""\n' + "".join(
    f"\n\ndef test_error_{i}(client):\n"
    f'    """Error case {i}."""\n'
    f"    assert client.get('/missing/{i}').status_code == 404\n"
    for i in range(25)
)

_SUBMIT = {
    "summary": "Missing ids now return 404; added error tests.",
    "completed_tasks": ["build API"],
    "next_task": "write README",
    "what_was_done": "Mapped KeyError to 404 in api.py and added tests.",
    "files_changed": ["src/api.py", "tests/test_api_errors.py"],
}


def _script(with_notes: bool) -> list:
    """The builder's calls, one list per model response."""
    steps = [
        [("list_files", {})],
        [("read_file", {"path": "src/api.py"}), ("read_file", {"path": "src/models.py"})],
        [("read_file", {"path": "src/storage.py"})],
        [("str_replace", {
            "path": "src/api.py",
            "old_str": "    item = storage.get(payload['id'])\n    return {'status': 200, 'route': 0,",
            "new_str": "    item = storage.get(payload.get('id'))\n    return {'status': 200, 'route': 0,",
        })],
        [("run_bash", {"command": "python -m pytest tests/ -q"})],
        [("read_file", {"path": "src/api.py"})],
        [("str_replace", {
            "path": "src/api.py",
            "old_str": "def handler_1(request):",
            "new_str": "def handler_1(request):  # 404 on missing id",
        })],
        [("run_bash", {"command": "python -m pytest tests/ -q"})],
        [("read_file", {"path": "src/models.py"})],  # already has it, unchanged
        [("write_file", {"path": "tests/test_api_errors.py", "content": _NEW_TEST})],
        [("run_bash", {"command": "python -m pytest tests/ -q"})],
    ]
    if with_notes:
        steps.append([("save_context", {
            "key": "api/errors",
            "content": "api.py handlers read payload['id']; missing ids map to 404. "
                       "Error tests live in tests/test_api_errors.py.",
            "tags": ["api", "errors"],
            "path": "src/api.py",
        })])
    steps.append([("submit_turn", _SUBMIT)])
    return steps


class RecordingClient:
    """Anthropic-shaped scripted client. Records request sizes."""

    def __init__(self, offered_check: bool = True) -> None:
        self.request_chars: list[int] = []
        self._i = 0
        self._steps: list = []

    @property
    def messages(self):
        return self

    def create(self, **kwargs):
        msgs = kwargs.get("messages") or []
        # Input = the conversation plus the tool declarations, both resent
        # on every call.
        self.request_chars.append(
            len(json.dumps(msgs, default=_dump))
            + len(json.dumps(kwargs.get("tools") or []))
        )
        offered = {t.get("name") for t in kwargs.get("tools") or []}
        if not self._steps:
            self._steps = _script(with_notes="save_context" in offered)
        step = self._steps[min(self._i, len(self._steps) - 1)]
        self._i += 1
        r = types.SimpleNamespace()
        r.content = [
            types.SimpleNamespace(type="tool_use", id=f"tu_{self._i}_{j}", name=n, input=inp)
            for j, (n, inp) in enumerate(step)
        ]
        r.usage = types.SimpleNamespace(input_tokens=0, output_tokens=0)
        r.stop_reason = "tool_use"
        return r


def _dump(obj):
    if isinstance(obj, types.SimpleNamespace):
        return obj.__dict__
    return str(obj)


def compact_tool_results(self, replacements: dict) -> int:
    """What providers/router.py would add to ModelConversation — simulated
    here (Anthropic history shape) so the engine's elision can be measured."""
    n = 0
    for msg in self._history:
        if not isinstance(msg, dict) or not isinstance(msg.get("content"), list):
            continue
        for block in msg["content"]:
            if (
                isinstance(block, dict)
                and block.get("type") == "tool_result"
                and block.get("tool_use_id") in replacements
            ):
                block["content"] = replacements[block["tool_use_id"]]
                n += 1
    return n


def run_scenario(root: Path, monkeypatch, with_compaction_hook: bool = False,
                 **config_overrides) -> dict:
    """Run one scripted builder turn in `root`. Returns the measurements."""
    import aimandshoot.engine.orchestrator as orch_mod
    import aimandshoot.providers.router as router_mod
    from aimandshoot.engine.orchestrator import Orchestrator, OrchestratorConfig
    from aimandshoot.ui.approvals import ApprovalResult

    for rel, text in PROJECT_FILES.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    client = RecordingClient()
    monkeypatch.setenv("PROVIDER", "mock")
    monkeypatch.setattr(router_mod, "_build_client", lambda *a, **k: client)
    if with_compaction_hook:
        monkeypatch.setattr(
            router_mod.ModelConversation, "compact_tool_results",
            compact_tool_results, raising=False,
        )

    outputs = iter([_FAIL_OUTPUT, _PASS_OUTPUT, _PASS_OUTPUT_2])

    def fake_bash(command, cfg):
        from aimandshoot.tools.base import ToolResult
        return ToolResult(ok=True, output=next(outputs, _PASS_OUTPUT_2), metadata={})

    monkeypatch.setattr(orch_mod, "run_bash", fake_bash)
    monkeypatch.setattr(
        orch_mod, "run_tests",
        lambda *a, **k: types.SimpleNamespace(passed=True, output="ok"),
    )
    monkeypatch.setattr(
        orch_mod, "request_approval",
        lambda summary, mode: ApprovalResult(decision=orch_mod.Decision.APPROVE),
    )

    cfg = OrchestratorConfig(
        root=root, api_key="k", dashboard_enabled=False,
        architect_model=orch_mod.SONNET, builder_model=orch_mod.SONNET,
        **config_overrides,
    )
    o = Orchestrator(cfg)
    o.store.initialise()
    o.store.write_master_plan("# Demo service")
    o.store.write_subplan(1, "# Phase 1\n\n- [ ] build API\n- [ ] write README\n")
    o.store.update_session(active_phase=1, status="idle")
    o.store.write_current_task("build API")
    # A long tool loop is the point of the scenario.
    o._MAX_TOOL_ITERATIONS = 20
    o._execute_turn()

    sent = client.request_chars
    return {
        "orchestrator": o,
        "model_calls": len(sent),
        "request_chars": sent,
        "total_input_chars": sum(sent),
        "last_request_chars": sent[-1] if sent else 0,
    }
