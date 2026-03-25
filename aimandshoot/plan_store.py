"""
plan_store.py — All read/write operations for the aimandshoot plan store.

The plan store is the sole memory of the system. Opus writes to it.
Sonnet reads from it. The orchestrator manages it. Nothing else touches
the filesystem directly for plan content.

Files managed:
    plans/master_plan.md        — top-level goal, phases, constraints
    plans/current_task.md       — active task definition (written by Opus)
    plans/completed.md          — append-only log of completed turns
    plans/subplans/phaseN.md    — one file per phase (written by Opus)
    .aimandshoot/session.json     — current session state and token counts
    .aimandshoot/audit.jsonl      — append-only event log
"""

from __future__ import annotations

import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

# ---------------------------------------------------------------------------
# Constants — all paths are relative to the project root
# ---------------------------------------------------------------------------

PLANS_DIR = Path("plans")
SUBPLANS_DIR = PLANS_DIR / "subplans"
OUTCOMES_DIR = Path("outcomes")
SNAPSHOTS_DIR = OUTCOMES_DIR / "snapshots"
META_DIR = Path(".aimandshoot")

MASTER_PLAN_FILE = PLANS_DIR / "master_plan.md"
CURRENT_TASK_FILE = PLANS_DIR / "current_task.md"
COMPLETED_FILE = PLANS_DIR / "completed.md"
SESSION_FILE = META_DIR / "session.json"
AUDIT_FILE = META_DIR / "audit.jsonl"
HUMAN_NOTE_FILE = PLANS_DIR / "human_note.md"


# ---------------------------------------------------------------------------
# PlanStore
# ---------------------------------------------------------------------------


class PlanStore:
    """
    Manages all filesystem operations for the aimandshoot plan store.

    All methods take paths relative to the project root (self.root).
    The caller is responsible for passing the correct project root.

    This class does NOT call any model. It is pure filesystem I/O.
    """

    def __init__(self, root: Path) -> None:
        self.root = Path(root).resolve()

    # ------------------------------------------------------------------
    # Initialisation
    # ------------------------------------------------------------------

    def initialise(self) -> None:
        """
        Create the full directory structure for a new project.
        Safe to call on an existing project — skips already-existing dirs.
        """
        dirs = [
            PLANS_DIR,
            SUBPLANS_DIR,
            OUTCOMES_DIR,
            SNAPSHOTS_DIR,
            META_DIR,
        ]
        for d in dirs:
            (self.root / d).mkdir(parents=True, exist_ok=True)

        # Seed empty files that are append-only (touch only if missing)
        self._touch_if_missing(COMPLETED_FILE)
        self._touch_if_missing(AUDIT_FILE)

        # Seed session.json with a blank state if it doesn't exist
        session_path = self.root / SESSION_FILE
        if not session_path.exists():
            self._write_json(SESSION_FILE, _blank_session())

    def is_initialised(self) -> bool:
        """Return True if the project root looks like a aimandshoot project."""
        return (self.root / PLANS_DIR).exists() and (self.root / META_DIR).exists()

    # ------------------------------------------------------------------
    # Master plan
    # ------------------------------------------------------------------

    def read_master_plan(self) -> str:
        """Return the full text of master_plan.md, or '' if it doesn't exist."""
        return self._read_text(MASTER_PLAN_FILE)

    def write_master_plan(self, content: str) -> None:
        """Overwrite master_plan.md. Called only by the orchestrator after Opus approval."""
        self._write_text(MASTER_PLAN_FILE, content)

    # ------------------------------------------------------------------
    # Current task
    # ------------------------------------------------------------------

    def read_current_task(self) -> str:
        """Return the full text of current_task.md, or '' if it doesn't exist."""
        return self._read_text(CURRENT_TASK_FILE)

    def write_current_task(self, content: str) -> None:
        """Overwrite current_task.md. Called only by the orchestrator after Opus approval."""
        self._write_text(CURRENT_TASK_FILE, content)

    def clear_current_task(self) -> None:
        """Clear current_task.md (e.g. after a task is marked complete)."""
        self._write_text(CURRENT_TASK_FILE, "")

    # ------------------------------------------------------------------
    # Human note
    # ------------------------------------------------------------------

    def read_human_note(self) -> str:
        """Return the current human note, or '' if none set."""
        return self._read_text(HUMAN_NOTE_FILE).strip()

    def write_human_note(self, note: str) -> None:
        """Write a human steering note to be injected into the next turn prompt."""
        self._write_text(HUMAN_NOTE_FILE, note.strip())

    def clear_human_note(self) -> None:
        """Clear the human note after it has been consumed by the assembler."""
        self._write_text(HUMAN_NOTE_FILE, "")

    # ------------------------------------------------------------------
    # Subplans
    # ------------------------------------------------------------------

    def read_subplan(self, phase: int) -> str:
        """Return the text of plans/subplans/phaseN.md, or '' if missing."""
        return self._read_text(SUBPLANS_DIR / f"phase{phase}.md")

    def write_subplan(self, phase: int, content: str) -> None:
        """Write plans/subplans/phaseN.md."""
        self._write_text(SUBPLANS_DIR / f"phase{phase}.md", content)

    def update_subplan_task_status(
        self, phase: int, task_name: str, status: str, turn: int = 0
    ) -> None:
        """
        Mark a task in a subplan as complete, current, or pending.

        Looks for lines matching '- [ ] ...task_name...' or '- [x] ...'
        and updates the checkbox. Appends turn number on completion.
        Safe no-op if task not found.

        status: 'complete' | 'current' | 'pending'
        """
        text = self.read_subplan(phase)
        if not text:
            return

        lines = text.splitlines()
        updated = []
        for line in lines:
            stripped = line.strip()
            is_task = stripped.startswith("- [") and "]" in stripped[3:]
            if is_task and task_name.lower()[:30] in stripped.lower():
                if status == "complete":
                    line = line.replace("- [ ]", "- [x]").replace("- [>]", "- [x]")
                    if turn and f"(turn {turn})" not in line:
                        line = line.rstrip() + f"  (turn {turn})"
                elif status == "current":
                    line = line.replace("- [ ]", "- [>]").replace("- [x]", "- [>]")
                elif status == "pending":
                    line = line.replace("- [x]", "- [ ]").replace("- [>]", "- [ ]")
            updated.append(line)

        self.write_subplan(phase, "\n".join(updated))

    def list_subplans(self) -> list[int]:
        """Return a sorted list of phase numbers for which a subplan file exists."""
        subplan_dir = self.root / SUBPLANS_DIR
        phases = []
        for f in subplan_dir.glob("phase*.md"):
            try:
                phases.append(int(f.stem.replace("phase", "")))
            except ValueError:
                pass
        return sorted(phases)

    def read_active_subplan(self, session: dict) -> str:
        """
        Read the subplan for the currently active phase.
        Falls back to '' if no active phase is set or the file doesn't exist.
        """
        phase = session.get("active_phase")
        if phase is None:
            return ""
        return self.read_subplan(phase)

    # ------------------------------------------------------------------
    # Completed log (append-only)
    # ------------------------------------------------------------------

    def append_completed(self, entry: str) -> None:
        """
        Append one turn's completion entry to completed.md.
        A separator line is added before each entry.
        """
        path = self.root / COMPLETED_FILE
        with path.open("a", encoding="utf-8") as f:
            f.write("\n---\n\n")
            f.write(entry.rstrip())
            f.write("\n")

    def read_completed(self) -> str:
        """Return the full text of completed.md."""
        return self._read_text(COMPLETED_FILE)

    def read_last_outcome(self) -> str:
        """
        Return the text of the most recent completion entry in completed.md.
        Returns '' if completed.md is empty.
        """
        text = self.read_completed().strip()
        if not text:
            return ""
        # Each entry is separated by '---'. The last block is the last outcome.
        blocks = [b.strip() for b in text.split("\n---\n") if b.strip()]
        return blocks[-1] if blocks else ""

    # ------------------------------------------------------------------
    # Session state
    # ------------------------------------------------------------------

    def read_session(self) -> dict:
        """Return the parsed session.json dict."""
        return self._read_json(SESSION_FILE) or _blank_session()

    def write_session(self, session: dict) -> None:
        """Overwrite session.json with the given dict."""
        self._write_json(SESSION_FILE, session)

    def update_session(self, **kwargs) -> dict:
        """
        Read session.json, apply keyword updates, write back, and return
        the updated session dict. Convenient for single-field updates.
        """
        session = self.read_session()
        session.update(kwargs)
        self.write_session(session)
        return session

    def increment_turn(self) -> int:
        """Increment the turn counter in session.json and return the new value."""
        session = self.read_session()
        session["turn"] = session.get("turn", 0) + 1
        self.write_session(session)
        return session["turn"]

    def add_token_usage(
        self,
        model: str,
        input_tokens: int,
        output_tokens: int,
        cost: float,
        cache_write_tokens: int = 0,
        cache_read_tokens: int = 0,
    ) -> None:
        """
        Add token usage for one model call to the running totals in session.json.
        Includes optional prompt cache write/read token counts.
        """
        session = self.read_session()
        usage = session.setdefault("token_usage", _blank_token_usage())
        usage["total_input_tokens"] += input_tokens
        usage["total_output_tokens"] += output_tokens
        usage["total_cost"] += cost
        usage["total_cache_write_tokens"] = (
            usage.get("total_cache_write_tokens", 0) + cache_write_tokens
        )
        usage["total_cache_read_tokens"] = (
            usage.get("total_cache_read_tokens", 0) + cache_read_tokens
        )
        by_model = usage.setdefault("by_model", {})
        entry = by_model.setdefault(
            model,
            {
                "input_tokens": 0,
                "output_tokens": 0,
                "cost": 0.0,
                "cache_write_tokens": 0,
                "cache_read_tokens": 0,
            },
        )
        entry["input_tokens"] += input_tokens
        entry["output_tokens"] += output_tokens
        entry["cost"] += cost
        entry["cache_write_tokens"] = (
            entry.get("cache_write_tokens", 0) + cache_write_tokens
        )
        entry["cache_read_tokens"] = (
            entry.get("cache_read_tokens", 0) + cache_read_tokens
        )
        self.write_session(session)

    # ------------------------------------------------------------------
    # Audit log (append-only)
    # ------------------------------------------------------------------

    def append_audit(self, event_type: str, payload: dict) -> None:
        """
        Append one JSON event to audit.jsonl.
        Every event gets a UTC timestamp and event_type automatically.
        """
        event = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "event": event_type,
            **payload,
        }
        path = self.root / AUDIT_FILE
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False))
            f.write("\n")

    def read_audit(
        self,
        *,
        turn: Optional[int] = None,
        event_type: Optional[str] = None,
        filename: Optional[str] = None,
        since: Optional[str] = None,
    ) -> list[dict]:
        """
        Read and optionally filter audit.jsonl.
        All filters are ANDed together. Returns a list of event dicts.
        """
        path = self.root / AUDIT_FILE
        if not path.exists():
            return []
        events = []
        with path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if turn is not None and event.get("turn") != turn:
                    continue
                if event_type is not None and event.get("event") != event_type:
                    continue
                if filename is not None and filename not in event.get("files", []):
                    continue
                if since is not None and event.get("ts", "") < since:
                    continue
                events.append(event)
        return events

    # ------------------------------------------------------------------
    # Snapshots
    # ------------------------------------------------------------------

    def snapshot_file(self, turn: int, filepath: Path) -> Optional[Path]:
        """
        Copy filepath into outcomes/snapshots/turn_N/ before an edit.
        Returns the snapshot path, or None if the source doesn't exist.
        filepath should be an absolute path or relative to self.root.
        """
        src = Path(filepath) if Path(filepath).is_absolute() else self.root / filepath
        if not src.exists():
            return None
        snap_dir = self.root / SNAPSHOTS_DIR / f"turn_{turn:04d}"
        snap_dir.mkdir(parents=True, exist_ok=True)
        # Preserve relative path structure inside the snapshot dir
        try:
            rel = src.relative_to(self.root)
        except ValueError:
            rel = Path(src.name)
        dest = snap_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
        return dest

    def list_snapshots(self, turn: int) -> list[Path]:
        """Return all files captured in the snapshot for the given turn."""
        snap_dir = self.root / SNAPSHOTS_DIR / f"turn_{turn:04d}"
        if not snap_dir.exists():
            return []
        return sorted(f for f in snap_dir.rglob("*") if f.is_file())

    def restore_snapshot(self, turn: int) -> list[Path]:
        """
        Restore all files from the snapshot for the given turn back to their
        original locations under self.root. Returns the list of restored paths.
        """
        snap_dir = self.root / SNAPSHOTS_DIR / f"turn_{turn:04d}"
        if not snap_dir.exists():
            return []
        restored = []
        for snap_file in snap_dir.rglob("*"):
            if not snap_file.is_file():
                continue
            rel = snap_file.relative_to(snap_dir)
            dest = self.root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(snap_file, dest)
            restored.append(dest)
        return restored

    # ------------------------------------------------------------------
    # Outcome files
    # ------------------------------------------------------------------

    def write_outcome(self, turn: int, content: str) -> Path:
        """Write outcomes/turn_NNNN.md and return its path."""
        path = self.root / OUTCOMES_DIR / f"turn_{turn:04d}.md"
        self._write_text(path.relative_to(self.root), content)
        return path

    def read_outcome(self, turn: int) -> str:
        """Return the text of outcomes/turn_NNNN.md, or '' if missing."""
        rel = OUTCOMES_DIR / f"turn_{turn:04d}.md"
        return self._read_text(rel)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _read_text(self, rel: Path) -> str:
        path = self.root / rel
        if not path.exists():
            return ""
        return path.read_text(encoding="utf-8")

    def _write_text(self, rel: Path, content: str) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def _read_json(self, rel: Path) -> Optional[dict]:
        path = self.root / rel
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return None

    def _write_json(self, rel: Path, data: dict) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8"
        )

    def _touch_if_missing(self, rel: Path) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.touch()


# ---------------------------------------------------------------------------
# Default data structures
# ---------------------------------------------------------------------------


def _blank_session() -> dict:
    return {
        "turn": 0,
        "active_phase": None,
        "status": "idle",  # idle | running | paused | complete
        "stack": "",
        "test_command": "",
        "protected": [],
        "approval_mode": "manual",  # manual | auto
        "opus_call_count": 0,
        "retry_counts": {},  # task_name -> retry count
        "created_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "token_usage": _blank_token_usage(),
    }


def _blank_token_usage() -> dict:
    return {
        "total_input_tokens": 0,
        "total_output_tokens": 0,
        "total_cost": 0.0,
        "by_model": {},
    }
