"""
mock_runner.py — Scripted scenario mock for aimandshoot.

Simulates a real agent building a todo app — actual file writes,
str_replace edits on existing files, test files, and a simulated
test failure that triggers retry logic.

Turn sequence (loops after exhausting script):
  1  → write src/models.py          (new file)
  2  → write src/storage.py         (new file)
  3  → str_replace edit models.py   (adds validation method)
  4  → write src/api.py             (new file, references models)
  5  → write tests/test_models.py   (test file)
  6  → FAIL — broken test file      (triggers retry)
  7  → write tests/test_models.py   (fixed version)
  8  → str_replace edit api.py      (adds delete endpoint)
  9  → write src/main.py            (entry point)
  10 → FLAG raised                  (triggers Opus replan)
  11+ → loop back to turn 1 pattern
"""

from __future__ import annotations

import os
import types
from pathlib import Path

# ---------------------------------------------------------------------------
# Scripted turns — each becomes a submit_turn call (or XML, when the caller
# offers no submission tool) that the orchestrator parses
# ---------------------------------------------------------------------------

_TURN_SCRIPTS = {
    1: lambda: (
        "Created Todo model with id, title, done fields.",
        [
            (
                "write_file",
                "src/models.py",
                '''\
"""
models.py — Data models for the todo app.
"""
from dataclasses import dataclass, field
from typing import Optional
import uuid


@dataclass
class Todo:
    """Represents a single todo item."""
    title: str
    done: bool = False
    id: str = field(default_factory=lambda: str(uuid.uuid4())[:8])
    notes: Optional[str] = None

    def mark_done(self) -> None:
        """Mark this todo as complete."""
        self.done = True

    def to_dict(self) -> dict:
        """Serialise to dictionary."""
        return {"id": self.id, "title": self.title, "done": self.done, "notes": self.notes}
''',
            )
        ],
        "- [x] create Todo model\n- [ ] implement storage\n- [ ] build API\n- [ ] write tests",
        "implement storage layer",
    ),
    2: lambda: (
        "Created JSON file storage for todos.",
        [
            (
                "write_file",
                "src/storage.py",
                '''\
"""
storage.py — JSON file-based storage for todos.
"""
import json
from pathlib import Path
from typing import Optional
from src.models import Todo


DATA_FILE = Path("data/todos.json")


def _load() -> list[dict]:
    if not DATA_FILE.exists():
        return []
    return json.loads(DATA_FILE.read_text())


def _save(todos: list[dict]) -> None:
    DATA_FILE.parent.mkdir(exist_ok=True)
    DATA_FILE.write_text(json.dumps(todos, indent=2))


def get_all() -> list[Todo]:
    """Return all todos."""
    return [Todo(**t) for t in _load()]


def get_by_id(todo_id: str) -> Optional[Todo]:
    """Return a todo by ID, or None."""
    return next((t for t in get_all() if t.id == todo_id), None)


def save(todo: Todo) -> Todo:
    """Persist a todo (insert or update)."""
    todos = _load()
    existing = next((i for i, t in enumerate(todos) if t["id"] == todo.id), None)
    if existing is not None:
        todos[existing] = todo.to_dict()
    else:
        todos.append(todo.to_dict())
    _save(todos)
    return todo


def delete(todo_id: str) -> bool:
    """Delete a todo by ID. Returns True if deleted."""
    todos = _load()
    filtered = [t for t in todos if t["id"] != todo_id]
    if len(filtered) == len(todos):
        return False
    _save(filtered)
    return True
''',
            )
        ],
        "- [x] create Todo model\n- [x] implement storage\n- [ ] build API\n- [ ] write tests",
        "build REST API endpoints",
    ),
    3: lambda: (
        "Added input validation to Todo model via str_replace.",
        [
            (
                "str_replace",
                "src/models.py",
                "    def to_dict(self) -> dict:",
                '''\
    def validate(self) -> None:
        """Raise ValueError if the todo is invalid."""
        if not self.title or not self.title.strip():
            raise ValueError("Todo title cannot be empty.")
        if len(self.title) > 200:
            raise ValueError("Todo title cannot exceed 200 characters.")

    def to_dict(self) -> dict:''',
            )
        ],
        "- [x] create Todo model\n- [x] implement storage\n- [ ] build API\n- [ ] write tests",
        "build REST API endpoints",
    ),
    4: lambda: (
        "Created Flask API with CRUD endpoints for todos.",
        [
            (
                "write_file",
                "src/api.py",
                '''\
"""
api.py — Flask REST API for the todo app.
"""
from flask import Flask, jsonify, request, abort
from src.models import Todo
from src import storage

app = Flask(__name__)


@app.route("/todos", methods=["GET"])
def list_todos():
    """Return all todos."""
    return jsonify([t.to_dict() for t in storage.get_all()])


@app.route("/todos", methods=["POST"])
def create_todo():
    """Create a new todo."""
    data = request.get_json(force=True)
    if not data or "title" not in data:
        abort(400, "title is required")
    todo = Todo(title=data["title"], notes=data.get("notes"))
    todo.validate()
    storage.save(todo)
    return jsonify(todo.to_dict()), 201


@app.route("/todos/<todo_id>", methods=["GET"])
def get_todo(todo_id: str):
    """Return a single todo by ID."""
    todo = storage.get_by_id(todo_id)
    if todo is None:
        abort(404, f"Todo {todo_id} not found")
    return jsonify(todo.to_dict())


@app.route("/todos/<todo_id>/done", methods=["POST"])
def mark_done(todo_id: str):
    """Mark a todo as done."""
    todo = storage.get_by_id(todo_id)
    if todo is None:
        abort(404)
    todo.mark_done()
    storage.save(todo)
    return jsonify(todo.to_dict())
''',
            )
        ],
        "- [x] create Todo model\n- [x] implement storage\n- [x] build API\n- [ ] write tests",
        "write unit tests",
    ),
    5: lambda: (
        "Written unit tests for Todo model and storage.",
        [
            (
                "write_file",
                "tests/test_models.py",
                '''\
"""
test_models.py — Unit tests for Todo model.
"""
import pytest
from src.models import Todo


def test_todo_creation():
    todo = Todo(title="Buy milk")
    assert todo.title == "Buy milk"
    assert todo.done is False
    assert todo.id is not None


def test_todo_mark_done():
    todo = Todo(title="Buy milk")
    todo.mark_done()
    assert todo.done is True


def test_todo_to_dict():
    todo = Todo(title="Buy milk")
    d = todo.to_dict()
    assert d["title"] == "Buy milk"
    assert d["done"] is False


def test_todo_validate_empty_title():
    todo = Todo(title="")
    with pytest.raises(ValueError, match="empty"):
        todo.validate()


def test_todo_validate_long_title():
    todo = Todo(title="x" * 201)
    with pytest.raises(ValueError, match="200"):
        todo.validate()


def test_todo_validate_passes():
    todo = Todo(title="Valid title")
    todo.validate()  # should not raise
''',
            )
        ],
        "- [x] create Todo model\n- [x] implement storage\n- [x] build API\n- [ ] write tests",
        "fix failing test — test_storage needs data dir",
    ),
    6: lambda: (
        "Attempted storage tests — introduced import error.",
        [
            (
                "write_file",
                "tests/test_storage.py",
                '''\
"""
test_storage.py — Tests for storage layer.
BROKEN: missing conftest.py for tmp_path fixture wiring.
"""
import pytest
from src.models import Todo
from src import storage  # ImportError: No module named src


def test_save_and_retrieve():
    todo = Todo(title="Test todo")
    storage.save(todo)
    retrieved = storage.get_by_id(todo.id)
    assert retrieved.title == todo.title
''',
            )
        ],
        "- [x] create Todo model\n- [x] implement storage\n- [x] build API\n- [ ] write tests",
        "fix storage test imports",
        True,  # mark as failing
    ),
    7: lambda: (
        "Fixed storage tests with proper conftest and tmp_path wiring.",
        [
            (
                "write_file",
                "conftest.py",
                '''\
"""conftest.py — pytest configuration."""
import pytest
from pathlib import Path
from src import storage


@pytest.fixture(autouse=True)
def tmp_data_dir(tmp_path, monkeypatch):
    """Redirect storage to a temp dir for each test."""
    monkeypatch.setattr(storage, "DATA_FILE", tmp_path / "todos.json")
''',
            ),
            (
                "write_file",
                "tests/test_storage.py",
                '''\
"""
test_storage.py — Tests for storage layer.
"""
import pytest
from src.models import Todo
from src import storage


def test_save_and_retrieve():
    todo = Todo(title="Test todo")
    storage.save(todo)
    retrieved = storage.get_by_id(todo.id)
    assert retrieved is not None
    assert retrieved.title == todo.title


def test_delete():
    todo = Todo(title="Delete me")
    storage.save(todo)
    result = storage.delete(todo.id)
    assert result is True
    assert storage.get_by_id(todo.id) is None


def test_delete_nonexistent():
    result = storage.delete("nonexistent_id")
    assert result is False


def test_get_all_empty():
    assert storage.get_all() == []
''',
            ),
        ],
        "- [x] create Todo model\n- [x] implement storage\n- [x] build API\n- [x] write tests",
        "add delete endpoint to API",
    ),
    8: lambda: (
        "Added DELETE endpoint to API via str_replace.",
        [
            (
                "str_replace",
                "src/api.py",
                # Unique anchor — "return jsonify(todo.to_dict())" alone
                # appears twice in api.py, which fails the exactly-once check.
                '''\
    todo.mark_done()
    storage.save(todo)
    return jsonify(todo.to_dict())
''',
                '''\
    todo.mark_done()
    storage.save(todo)
    return jsonify(todo.to_dict())


@app.route("/todos/<todo_id>", methods=["DELETE"])
def delete_todo(todo_id: str):
    """Delete a todo by ID."""
    deleted = storage.delete(todo_id)
    if not deleted:
        abort(404, f"Todo {todo_id} not found")
    return "", 204
''',
            )
        ],
        "- [x] create Todo model\n- [x] implement storage\n- [x] build API\n- [x] write tests",
        "create application entry point",
    ),
    9: lambda: (
        "Created main.py entry point with configuration.",
        [
            (
                "write_file",
                "src/main.py",
                '''\
"""
main.py — Entry point for the todo app.
"""
import os
from src.api import app


def main():
    """Run the Flask development server."""
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "5000"))
    debug = os.environ.get("DEBUG", "true").lower() == "true"
    print(f"Starting todo app on {host}:{port}")
    app.run(host=host, port=port, debug=debug)


if __name__ == "__main__":
    main()
''',
            )
        ],
        "- [x] create Todo model\n- [x] implement storage\n- [x] build API\n- [x] write tests",
        "write README and deployment config",
    ),
    10: lambda: (
        "Encountered ambiguity — storage layer and API have conflicting error handling patterns.",
        [],
        "- [x] create Todo model\n- [x] implement storage\n- [x] build API\n- [x] write tests",
        "resolve error handling strategy",
        False,
        "The storage layer returns None/False for missing items, but the API uses abort(404). "
        "This inconsistency will cause issues when adding batch operations. "
        "Opus needs to decide: should storage raise exceptions or return None?",
    ),
}


# ---------------------------------------------------------------------------
# Response builders
# ---------------------------------------------------------------------------


def _build_final_xml(turn_data: tuple) -> str:
    """Build the final three-section XML for a script turn. File operations
    are NOT embedded — they were already made as tool calls on the first leg
    of the turn; task_result carries only the explanation."""
    what_done = turn_data[0]
    operations = turn_data[1]
    subplan = turn_data[2] if len(turn_data) > 2 else ""
    next_task = turn_data[3] if len(turn_data) > 3 else "continue"
    flag_text = turn_data[5] if len(turn_data) > 5 else None

    files_changed = [op[1] for op in operations]
    files_xml = "\n".join(f"- {f}" for f in files_changed)
    flag_xml = f"<flag>{flag_text}</flag>" if flag_text else ""

    return (
        f"<task_result>{what_done}</task_result>\n"
        f"<plan_diff>"
        f"<subplan_update>{subplan}</subplan_update>"
        f"<master_plan_changed>false</master_plan_changed>"
        f"<next_task>{next_task}</next_task>"
        f"</plan_diff>\n"
        f"<outcome_summary>"
        f"<what_was_done>{what_done}</what_was_done>"
        f"<files_changed>\n{files_xml}\n</files_changed>"
        f"{flag_xml}"
        f"</outcome_summary>"
    )


def _tool_use_blocks(turn_data: tuple) -> list:
    """Build Anthropic-shaped tool_use content blocks for a turn's file ops."""
    blocks = []
    for i, op in enumerate(turn_data[1]):
        if op[0] == "write_file":
            _, path, content = op
            tool_input = {"path": path, "content": content}
        else:  # str_replace
            _, path, old, new = op
            tool_input = {"path": path, "old_str": old, "new_str": new}
        blocks.append(
            types.SimpleNamespace(
                type="tool_use",
                id=f"mock_tu_{i}",
                name=op[0],
                input=tool_input,
            )
        )
    return blocks


def _final_response(turn_data: tuple) -> object:
    r = types.SimpleNamespace()
    r.content = [types.SimpleNamespace(type="text", text=_build_final_xml(turn_data))]
    r.usage = types.SimpleNamespace(input_tokens=1200, output_tokens=800)
    r.stop_reason = "end_turn"
    return r


# ---------------------------------------------------------------------------
# Structured submissions (roadmap Phase 2) — when the caller offers a
# submission tool, the mock calls it the way a real model would, instead of
# replying with XML. Without the tool it still replies with XML, which keeps
# the engine's legacy fallback exercised too.
# ---------------------------------------------------------------------------

_MOCK_PLAN = {
    "stack": "Python/Flask/pytest",
    "test_command": "python -m pytest tests/ -x -q",
    "master_plan": "# Todo app\n\nA small Flask REST API for todos with JSON storage.",
    "phases": [
        {
            "number": 1,
            "title": "Core",
            "tasks": [
                {"description": "create Todo model", "done": False},
                {"description": "implement storage", "done": False},
                {"description": "build API", "done": False},
                {"description": "write tests", "done": False},
            ],
        },
        {
            "number": 2,
            "title": "Ship",
            "tasks": [
                {"description": "create application entry point", "done": False},
                {"description": "write README and deployment config", "done": False},
            ],
        },
    ],
    "next_task": "create Todo model",
}

_MOCK_REPLAN = {
    "summary": "Storage raises KeyError for missing items; the API maps it to 404.",
    "next_task": "make storage raise KeyError for missing items and map it to 404 in the API",
}


def _submit_turn_input(turn_data: tuple) -> dict:
    """The structured equivalent of _build_final_xml."""
    subplan = turn_data[2] if len(turn_data) > 2 else ""
    payload = {
        "summary": turn_data[0],
        "completed_tasks": [
            line.strip()[len("- [x] "):]
            for line in subplan.splitlines()
            if line.strip().startswith("- [x] ")
        ],
        "next_task": turn_data[3] if len(turn_data) > 3 else "continue",
        "what_was_done": turn_data[0],
        "files_changed": [op[1] for op in turn_data[1]],
    }
    if len(turn_data) > 5 and turn_data[5]:
        payload["flag"] = turn_data[5]
    return payload


def _tool_use_response(name: str, tool_input: dict) -> object:
    r = types.SimpleNamespace()
    r.content = [
        types.SimpleNamespace(type="tool_use", id=f"mock_{name}", name=name, input=tool_input)
    ]
    r.usage = types.SimpleNamespace(input_tokens=1200, output_tokens=600)
    r.stop_reason = "tool_use"
    return r


# ---------------------------------------------------------------------------
# Smart mock client
# ---------------------------------------------------------------------------


class SmartMockClient:
    """
    Scripted mock — plays through a realistic todo app build scenario using
    the native tool-use conversation shape:

      leg 1 (user prompt)        → tool_use blocks for the turn's file ops
      leg 2 (tool_result blocks) → submit_turn call (final XML if not offered)

    Which leg is being requested is read from the message history (a fresh
    client is built per turn, so no counter can survive between calls); the
    script turn number comes from the plan store's session turn, falling
    back to an internal counter when no store is available.
    """

    def __init__(self, plan_store=None) -> None:
        self._plan_store = plan_store
        self._turn = 0

    @property
    def messages(self):
        return _Messages(self)

    def _script_turn(self, advance: bool) -> int:
        turn = 0
        if self._plan_store is not None:
            try:
                turn = int(self._plan_store.read_session().get("turn", 0) or 0)
            except Exception:
                turn = 0
        if turn <= 0:
            if advance:
                self._turn += 1
            turn = max(self._turn, 1)
        return ((turn - 1) % len(_TURN_SCRIPTS)) + 1


class _Messages:
    def __init__(self, client: SmartMockClient) -> None:
        self._client = client

    @staticmethod
    def _has_tool_results(messages: list) -> bool:
        if not messages:
            return False
        content = messages[-1].get("content") if isinstance(messages[-1], dict) else None
        if not isinstance(content, list):
            return False
        return any(
            isinstance(b, dict) and b.get("type") == "tool_result" for b in content
        )

    def create(self, **kwargs) -> object:
        import time

        time.sleep(0.4)  # simulate network latency

        messages = kwargs.get("messages") or []
        offered = {t.get("name") for t in kwargs.get("tools") or [] if isinstance(t, dict)}

        # Architect calls offer only their submission tool.
        if "submit_plan" in offered:
            return _tool_use_response("submit_plan", _MOCK_PLAN)
        if "submit_replan" in offered:
            return _tool_use_response("submit_replan", _MOCK_REPLAN)

        second_leg = self._has_tool_results(messages)
        script_turn = self._client._script_turn(advance=not second_leg)
        turn_fn = _TURN_SCRIPTS.get(script_turn)
        turn_data = turn_fn() if turn_fn else ("No-op turn.", [], "", "done")

        # File tool calls only make sense when the caller declared file tools
        # (the builder's ModelConversation). Otherwise — and on the second
        # leg of a turn, and for turns with no file ops — the turn finishes:
        # by calling submit_turn when it is offered, with XML when it is not.
        if second_leg or not turn_data[1] or "write_file" not in offered:
            if "submit_turn" in offered:
                return _tool_use_response("submit_turn", _submit_turn_input(turn_data))
            return _final_response(turn_data)

        r = types.SimpleNamespace()
        r.content = _tool_use_blocks(turn_data)
        r.usage = types.SimpleNamespace(input_tokens=1200, output_tokens=400)
        r.stop_reason = "tool_use"
        return r


# ---------------------------------------------------------------------------
# Fallback dumb mock (MOCK_MODE=dumb)
# ---------------------------------------------------------------------------


class DumbMockClient:
    @property
    def messages(self):
        return _DumbMessages()


class _DumbMessages:
    def create(self, **kwargs):
        r = types.SimpleNamespace()
        r.content = [
            types.SimpleNamespace(
                text=(
                    "<task_result>Mock task complete.</task_result>\n"
                    "<plan_diff><master_plan_changed>false</master_plan_changed>"
                    "<next_task>next mock task</next_task></plan_diff>\n"
                    "<outcome_summary><what_was_done>Mock turn executed.</what_was_done>"
                    "<files_changed></files_changed></outcome_summary>"
                )
            )
        ]
        r.usage = types.SimpleNamespace(input_tokens=100, output_tokens=50)
        r.stop_reason = "end_turn"
        return r