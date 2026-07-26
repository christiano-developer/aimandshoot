"""
snapshots.py — Rollback logic for aimandshoot.

Wraps the snapshot primitives in plan_store.py into clean rollback
operations. Two public functions:

    rollback_last(store)         — undo the most recent completed turn
    rollback_to(store, turn_n)   — undo everything after turn N

What rollback does:
  1. Identifies which turns to undo (last turn, or all turns > N)
  2. For each turn (newest first), restores all snapshotted files
  3. Strips the completed.md entries for those turns
  4. Strips the outcome files for those turns
  5. Resets session turn counter to the target turn
  6. Writes a rollback event to the audit log
  7. Returns a RollbackResult describing what was undone

What rollback does NOT do:
  - It does not touch audit.jsonl — the full history is always preserved
  - It does not delete snapshot directories — they remain for reference
  - It does not re-run tests or reopen the approval gate

Guarantee: if rollback raises an exception partway through, the system
may be in a partial state. The caller (orchestrator/CLI) should catch
RollbackError and warn the user rather than silently continuing.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .plan_store import PlanStore


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class RollbackError(Exception):
    """Raised when rollback cannot complete cleanly."""


# ---------------------------------------------------------------------------
# Result type
# ---------------------------------------------------------------------------

@dataclass
class RollbackResult:
    """
    Summary of what was undone by a rollback operation.

    turns_undone:    List of turn numbers that were reversed (newest first).
    files_restored:  Paths of every file restored from snapshots.
    completed_trimmed: Number of entries removed from completed.md.
    target_turn:     The turn the session was reset to.
    """
    turns_undone: list[int]
    files_restored: list[Path]
    completed_trimmed: int
    target_turn: int


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def rollback_last(store: PlanStore) -> RollbackResult:
    """
    Undo the most recently completed turn.

    Args:
        store: Initialised PlanStore for the project.

    Returns:
        RollbackResult describing what was undone.

    Raises:
        RollbackError: If there is nothing to roll back (turn == 0).
    """
    session = store.read_session()
    current_turn = session.get("turn", 0)

    if current_turn == 0:
        raise RollbackError("Nothing to roll back — no turns have completed.")

    return rollback_to(store, current_turn - 1)


def rollback_to(store: PlanStore, target_turn: int) -> RollbackResult:
    """
    Roll back to the state immediately after target_turn completed.
    All turns after target_turn are undone.

    Args:
        store:       Initialised PlanStore for the project.
        target_turn: The turn to roll back to. Pass 0 to undo everything.

    Returns:
        RollbackResult describing what was undone.

    Raises:
        RollbackError: If target_turn is negative, or >= current turn
                       (nothing to undo).
    """
    if target_turn < 0:
        raise RollbackError(f"target_turn must be >= 0, got {target_turn}.")

    session = store.read_session()
    current_turn = session.get("turn", 0)

    if target_turn >= current_turn:
        raise RollbackError(
            f"Nothing to roll back: current turn is {current_turn}, "
            f"target is {target_turn}."
        )

    # Turns to undo: (target_turn+1) through current_turn, newest first
    turns_to_undo = list(range(current_turn, target_turn, -1))

    all_restored: list[Path] = []

    # Restore file snapshots for each turn (newest first)
    for turn in turns_to_undo:
        restored = store.restore_snapshot(turn)
        all_restored.extend(restored)

    # Trim completed.md — keep only entries for turns <= target_turn
    trimmed = _trim_completed(store, target_turn)

    # Remove outcome files for undone turns
    for turn in turns_to_undo:
        _remove_outcome(store, turn)

    # Reset session turn counter
    store.update_session(turn=target_turn)

    # Audit log entry
    store.append_audit("rollback", {
        "turn": target_turn,
        "turns_undone": turns_to_undo,
        "files_restored": [str(p) for p in all_restored],
        "completed_trimmed": trimmed,
    })

    return RollbackResult(
        turns_undone=turns_to_undo,
        files_restored=all_restored,
        completed_trimmed=trimmed,
        target_turn=target_turn,
    )


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _trim_completed(store: PlanStore, keep_up_to_turn: int) -> int:
    """
    Rewrite completed.md keeping only entries whose turn number is
    <= keep_up_to_turn.

    Entries in completed.md are separated by '\\n---\\n'. Each entry
    may contain a 'Turn N:' prefix written by the orchestrator. If an
    entry has no recognisable turn header we keep it (conservative).

    Returns the number of entries removed.
    """
    text = store.read_completed().strip()
    if not text:
        return 0

    blocks = [b.strip() for b in text.split("\n---\n") if b.strip()]
    kept = []
    removed = 0

    for block in blocks:
        turn_num = _parse_turn_number(block)
        if turn_num is None or turn_num <= keep_up_to_turn:
            kept.append(block)
        else:
            removed += 1

    # Rewrite completed.md from scratch with kept entries
    path = store.root / "plans" / "completed.md"
    if kept:
        path.write_text("\n\n---\n\n".join(kept) + "\n", encoding="utf-8")
    else:
        path.write_text("", encoding="utf-8")

    return removed


def _parse_turn_number(block: str) -> Optional[int]:
    """
    Extract the turn number from a completed.md entry.
    Looks for patterns like 'Turn 5:' or '## Turn 5' at the start.
    Returns None if no turn number is found.
    """
    import re
    match = re.search(r"(?i)turn\s+(\d+)", block[:200])
    if match:
        return int(match.group(1))
    return None


def _remove_outcome(store: PlanStore, turn: int) -> None:
    """Delete outcomes/turn_NNNN.md if it exists."""
    from .plan_store import OUTCOMES_DIR
    path = store.root / OUTCOMES_DIR / f"turn_{turn:04d}.md"
    if path.exists():
        path.unlink()