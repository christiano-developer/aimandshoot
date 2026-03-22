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
# Scripted turns — each is a full XML response the orchestrator parses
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
                'if __name__ == "__main__":'
                if "if __name__" in ""
                else "    return jsonify(todo.to_dict())\n",
                '''\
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
# Response builder
# ---------------------------------------------------------------------------


def _build_response(turn_data: tuple) -> str:
    """Convert a turn script tuple into XML the orchestrator can parse."""
    what_done = turn_data[0]
    operations = turn_data[1]
    subplan = turn_data[2] if len(turn_data) > 2 else ""
    next_task = turn_data[3] if len(turn_data) > 3 else "continue"
    is_failing = turn_data[4] if len(turn_data) > 4 else False
    flag_text = turn_data[5] if len(turn_data) > 5 else None

    # Build task_result with file operations
    ops_xml = ""
    files_changed = []
    for op in operations:
        if op[0] == "write_file":
            _, path, content = op
            ops_xml += f'<write_file path="{path}">{content}</write_file>\n'
            files_changed.append(path)
        elif op[0] == "str_replace":
            _, path, old, new = op
            ops_xml += f'<str_replace path="{path}"><old>{old}</old><new>{new}</new></str_replace>\n'
            files_changed.append(path)

    files_xml = "\n".join(f"- {f}" for f in files_changed)
    flag_xml = f"<flag>{flag_text}</flag>" if flag_text else ""

    return (
        f"<task_result>{ops_xml}</task_result>\n"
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


# ---------------------------------------------------------------------------
# Smart mock client
# ---------------------------------------------------------------------------


class SmartMockClient:
    """
    Scripted mock — plays through a realistic todo app build scenario.
    Each call advances to the next turn in the script.
    """

    def __init__(self, plan_store=None) -> None:
        self._plan_store = plan_store
        self._turn = 0

    @property
    def messages(self):
        return _Messages(self)


class _Messages:
    def __init__(self, client: SmartMockClient) -> None:
        self._client = client

    def create(self, **kwargs) -> object:
        import time

        time.sleep(0.4)  # simulate network latency

        self._client._turn += 1
        script_turn = ((self._client._turn - 1) % len(_TURN_SCRIPTS)) + 1
        turn_fn = _TURN_SCRIPTS.get(script_turn)
        turn_data = turn_fn() if turn_fn else ("No-op turn.", [], "", "done")

        text = _build_response(turn_data)

        r = types.SimpleNamespace()
        r.content = [types.SimpleNamespace(text=text)]
        r.usage = types.SimpleNamespace(input_tokens=1200, output_tokens=800)
        r.stop_reason = "end_turn"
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