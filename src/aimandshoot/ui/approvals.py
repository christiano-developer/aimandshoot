"""
approvals.py — Human-in-the-loop approval gate using the Textual TUI.

request_approval() formats the turn summary into the summary panel,
shows the menu bar, then blocks the orchestrator thread until the
user presses a key. One keypress, no Enter needed.
"""

from __future__ import annotations

import difflib
import os
import subprocess
import tempfile
from dataclasses import dataclass
from enum import Enum, auto
from pathlib import Path
from typing import Optional


class Decision(Enum):
    APPROVE = auto()
    REJECT = auto()
    EDIT = auto()
    PAUSE = auto()
    REPLAN = auto()


@dataclass
class ApprovalResult:
    decision: Decision
    reject_note: Optional[str] = None
    edited_files: Optional[dict] = None
    raw_decision: Optional[str] = None
    # Why the human wants a replan. Without it the architect is only told the
    # builder failed, and rebuilds the plan it already had.
    replan_reason: Optional[str] = None
    # Guidance attached while approving — it becomes the next turn's steering
    # note. Written at the one moment the human has just read the diff.
    approve_note: Optional[str] = None


@dataclass
class FileDiff:
    path: str
    before: str
    after: str
    is_new: bool = False
    is_deleted: bool = False


@dataclass
class TurnSummary:
    turn: int
    what_was_done: str
    next_task: Optional[str]
    file_diffs: list
    test_result: Optional[str]
    tests_passed: Optional[bool]
    plan_diff_text: str
    is_opus_update: bool = False
    retry_count: int = 0


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def request_approval(
    summary: TurnSummary, approval_mode: str = "manual"
) -> ApprovalResult:
    """
    Show turn summary in the TUI summary panel, wait for keypress.
    Falls back to plain terminal if TUI is not running.
    """
    from .tui import get_app
    from ..link.hub import active_hub

    # The session link (Mac app, `aimandshoot attach`) is a second source of
    # answers when it is running. First answer wins — key press or remote.
    hub = active_hub()

    # Auto-approve path
    if (
        approval_mode == "auto"
        and not summary.is_opus_update
        and summary.tests_passed is not False
    ):
        app = get_app()
        if app:
            app.set_turn_data(summary)
            _push_summary(app, summary, auto=True)
        if hub is not None and hub.auto_decision(summary) is not None:
            return ApprovalResult(decision=Decision.PAUSE)  # remote asked to pause
        return ApprovalResult(decision=Decision.APPROVE)

    app = get_app()
    if app:
        # Give the TUI the full summary so the d/t viewers can render
        # diffs and test output while the decision is pending.
        app.set_turn_data(summary)
        _push_summary(app, summary)
        raw = hub.wait_for_decision(summary) if hub else app.wait_for_decision()
        return _parse_decision(raw, summary.file_diffs)
    elif hub is not None and hub.frontend.name == "headless":
        # `start --headless`: no terminal to ask, only attached clients.
        return _parse_decision(hub.wait_for_decision(summary), summary.file_diffs)
    else:
        # Fallback: plain terminal
        return _plain_approval(summary)


def make_file_diff(path: str, before: str, after: str) -> FileDiff:
    return FileDiff(
        path=path,
        before=before,
        after=after,
        is_new=(before == ""),
        is_deleted=(after == ""),
    )


def unified_diff_text(diff: FileDiff) -> str:
    before_lines = diff.before.splitlines(keepends=True)
    after_lines = diff.after.splitlines(keepends=True)
    label_before = f"a/{diff.path}" if not diff.is_new else "/dev/null"
    label_after = f"b/{diff.path}" if not diff.is_deleted else "/dev/null"
    lines = list(
        difflib.unified_diff(
            before_lines,
            after_lines,
            fromfile=label_before,
            tofile=label_after,
            lineterm="",
        )
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# TUI summary builder
# ---------------------------------------------------------------------------


def _push_summary(app, summary: TurnSummary, auto: bool = False) -> None:
    """Format turn summary as Rich markup and push to summary panel."""
    kind = "OPUS PLAN UPDATE" if summary.is_opus_update else f"TURN {summary.turn}"
    retry = f"  (retry {summary.retry_count})" if summary.retry_count else ""
    auto_note = "  [dim]auto-approved[/dim]" if auto else ""

    lines = [
        f"  [bold cyan]● {kind}[/bold cyan]{retry}{auto_note}",
        f"  [dim]─────────────────────────────────────────[/dim]",
        f"  [bold]What was done:[/bold] {summary.what_was_done.strip() or '(none)'}",
    ]

    # Test result
    if summary.test_result is not None:
        icon = "[green]✓[/green]" if summary.tests_passed else "[red]✗[/red]"
        label = "Tests passed" if summary.tests_passed else "Tests failed"
        lines.append(f"  {icon} {label}")

    # Files changed
    if summary.file_diffs:
        file_parts = []
        for d in summary.file_diffs:
            if d.is_new:
                file_parts.append(f"[green]+{d.path}[/green]")
            elif d.is_deleted:
                file_parts.append(f"[red]-{d.path}[/red]")
            else:
                file_parts.append(f"[yellow]~{d.path}[/yellow]")
        lines.append(f"  [bold]Files:[/bold] {' '.join(file_parts)}")
    else:
        lines.append("  [dim]No file changes this turn.[/dim]")

    # Next task
    if summary.next_task:
        lines.append(f"  [bold]Next:[/bold] {summary.next_task.strip()}")

    app.set_summary("\n".join(lines))


# ---------------------------------------------------------------------------
# Decision parsing
# ---------------------------------------------------------------------------

_KEY_MAP = {
    "a": Decision.APPROVE,
    "e": Decision.EDIT,
    "p": Decision.PAUSE,
    "o": Decision.REPLAN,
}


def _parse_decision(raw: str, file_diffs: list) -> ApprovalResult:
    if raw.startswith("approve:"):
        note = raw[8:].strip() or None
        return ApprovalResult(decision=Decision.APPROVE, approve_note=note)

    if raw.startswith("reject:"):
        note = raw[7:].strip() or None
        return ApprovalResult(decision=Decision.REJECT, reject_note=note)

    if raw.startswith("replan:"):
        reason = raw[7:].strip() or None
        return ApprovalResult(decision=Decision.REPLAN, replan_reason=reason)

    if raw == "rollback_confirmed":
        # Pass through raw decision for the orchestrator to handle
        res = ApprovalResult(decision=Decision.PAUSE)  # placeholder
        res.raw_decision = "rollback_confirmed"
        return res

    decision = _KEY_MAP.get(raw)
    if decision is None:
        return ApprovalResult(decision=Decision.PAUSE)

    if decision == Decision.EDIT:
        return _handle_edit(file_diffs)

    return ApprovalResult(decision=decision)


def _run_editor(editor: str, tmp_path: str) -> None:
    """Open the editor on tmp_path. Under the TUI, suspend it first so the
    editor gets the real terminal; resume when the editor exits.

    Called on the orchestrator thread; the suspend variant hops onto the
    TUI thread (call_from_thread blocks until the editor closes)."""
    from .tui import get_app

    app = get_app()
    if app:
        def _edit_suspended() -> None:
            with app.suspend():
                subprocess.run([editor, tmp_path], check=True)

        app.call_from_thread(_edit_suspended)
    else:
        subprocess.run([editor, tmp_path], check=True)


def _handle_edit(diffs: list) -> ApprovalResult:
    editor = os.environ.get("EDITOR") or os.environ.get("VISUAL")
    if not editor:
        # No editor configured — approve unchanged (documented behaviour).
        return ApprovalResult(decision=Decision.APPROVE)

    edited_files: dict = {}
    for diff in diffs:
        if diff.is_deleted:
            continue
        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=Path(diff.path).suffix or ".txt",
            delete=False,
            encoding="utf-8",
        ) as tmp:
            tmp.write(diff.after)
            tmp_path = tmp.name
        try:
            _run_editor(editor, tmp_path)
            edited = Path(tmp_path).read_text(encoding="utf-8")
            if edited != diff.after:
                edited_files[diff.path] = edited
        except subprocess.CalledProcessError:
            pass
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    return ApprovalResult(decision=Decision.EDIT, edited_files=edited_files or None)


# ---------------------------------------------------------------------------
# Plain terminal fallback (when TUI not running, e.g. init command)
# ---------------------------------------------------------------------------


def _plain_approval(summary: TurnSummary) -> ApprovalResult:
    from .dashboard import read_single_key

    print(f"\n─── TURN {summary.turn} ───────────────────────────────")
    print(f"  What was done: {summary.what_was_done or '(none)'}")
    if summary.file_diffs:
        files = ", ".join(d.path for d in summary.file_diffs)
        print(f"  Files: {files}")
    if summary.next_task:
        print(f"  Next: {summary.next_task}")
    print()

    valid = {"a", "r", "e", "p", "o"}
    while True:
        print("  [a] Approve  [r] Reject  [e] Edit  [p] Pause  [o] Replan")
        key = read_single_key("> ")
        if key == "r":
            note = input("  Rejection note: ").strip()
            return ApprovalResult(decision=Decision.REJECT, reject_note=note or None)
        if key in valid:
            break
    if key == "e":
        return _handle_edit(summary.file_diffs)
    return ApprovalResult(decision=_KEY_MAP.get(key, Decision.PAUSE))
