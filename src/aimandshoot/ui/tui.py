"""
tui.py — Full-screen Textual TUI for aimandshoot.

All user interaction flows through the TUI — no raw input() calls
in background threads. The orchestrator thread calls wait_for_decision()
which blocks until the user acts in the TUI.

Decisions:
  a  → approve
  r  → reject (shows inline text input for note, Escape to cancel)
  e  → edit changed files in $EDITOR (TUI suspends, resumes on exit)
  p  → pause
  o  → replan (shows inline confirmation panel)

Viewers (available while a decision is pending):
  d  → diff pager for this turn's file changes
  t  → test output pager
  ?  → help overlay (available any time)

The menu bar doubles as the state indicator: dim "working…" with elapsed
time while the agent runs, bright key menu (plus a terminal bell) when a
decision is pending.
"""

from __future__ import annotations

import threading
import time
from typing import Optional

from rich.markup import escape
from textual import events
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Input, Label, OptionList, Static

_app_instance: Optional["AimandshootApp"] = None


def get_app() -> Optional["AimandshootApp"]:
    return _app_instance


# ---------------------------------------------------------------------------
# Menu bar renderings
# ---------------------------------------------------------------------------

MENU_WAITING = (
    "  [bold cyan][a][/bold cyan] Approve  "
    "[bold red][r][/bold red] Reject  "
    "[bold yellow][d][/bold yellow] Diff  "
    "[bold yellow][t][/bold yellow] Tests  "
    "[bold white][e][/bold white] Edit  "
    "[bold magenta][p][/bold magenta] Pause  "
    "[bold blue][o][/bold blue] Replan  "
    "[bold green][n][/bold green] Note  "
    "[dim][?] Help[/dim]"
)

NOTE_LABEL_DEFAULT = (
    "  [bold green][n][/bold green] Steer next turn (Enter to save, Escape to cancel):"
)

HELP_MARKUP = "\n".join(
    [
        "[bold]Keys (when a decision is pending)[/bold]",
        "",
        "  [bold cyan]a[/bold cyan]  approve this turn",
        "  [bold red]r[/bold red]  reject — asks for a note explaining why",
        "  [bold yellow]d[/bold yellow]  view this turn's file diffs",
        "  [bold yellow]t[/bold yellow]  view test output",
        "  [bold white]e[/bold white]  open changed files in $EDITOR (TUI suspends)",
        "  [bold magenta]p[/bold magenta]  pause the session",
        "  [bold blue]o[/bold blue]  force an Opus replan (asks to confirm)",
        "  [bold green]n[/bold green]  focus the steering-note field",
        "",
        "[bold]Steering-note field[/bold]",
        "",
        "  Plain text — saved as a note injected into the next prompt.",
        "  Enter saves · Escape cancels editing (a saved note is kept).",
        "  Submit an empty note to clear a saved one.",
        "",
        "[bold]Slash commands (typed in the note field)[/bold]",
        "",
        "  [cyan]/do <task>[/cyan]     inject a specific task for the next turn",
        "  [cyan]/plan <note>[/cyan]   send a planning note to Opus",
        "  [cyan]/skip[/cyan]          skip the current task",
        "  [cyan]/rollback[/cyan]      roll back the last turn (asks to confirm)",
        "  [cyan]/pause[/cyan]         pause the session",
        "  [cyan]/help[/cyan]          list commands inline",
        "",
        "[dim]Escape or q closes this overlay.[/dim]",
    ]
)


# ---------------------------------------------------------------------------
# Modal pager — used for diffs, test output, and help
# ---------------------------------------------------------------------------


class PagerScreen(ModalScreen):
    """Scrollable full-screen overlay. Escape or q dismisses it."""

    def __init__(self, title: str, body_markup: str) -> None:
        super().__init__()
        self._title = title
        self._body_markup = body_markup

    def compose(self) -> ComposeResult:
        with Vertical(id="pager-box"):
            yield Static(f"  [bold]{self._title}[/bold]", id="pager-title", markup=True)
            with VerticalScroll(id="pager-scroll"):
                yield Static(self._body_markup, id="pager-body", markup=True)
            yield Static(
                "  [dim]↑/↓ PgUp/PgDn scroll  ·  Escape/q close[/dim]",
                id="pager-hint",
                markup=True,
            )

    def on_mount(self) -> None:
        self.query_one("#pager-scroll", VerticalScroll).focus()

    def on_key(self, event: events.Key) -> None:
        if event.key in ("escape", "q"):
            self.dismiss()
            event.stop()


class AimandshootApp(App):
    CSS = """
    Screen {
        background: #0d0d0d;
        layout: vertical;
        layers: base overlay;
    }

    #top-row {
        height: 50%;
        layout: horizontal;
    }

    #plan-panel {
        width: 3fr;
        border-top: solid #3a86ff;
        padding: 0 1;
        overflow-y: auto;
        color: #e0e0e0;
    }

    #status-panel {
        width: 2fr;
        border-top: solid #8338ec;
        padding: 0 1;
        color: #e0e0e0;
    }

    #task-queue-panel {
        height: 7;
        border-top: solid #06d6a0;
        padding: 0 1;
        overflow: hidden;
        color: #cccccc;
    }

    #summary-panel {
        height: 1fr;
        border-top: solid #444;
        padding: 0 1;
        overflow: hidden;
        color: #cccccc;
    }

    #menu-bar {
        height: 3;
        border-top: solid #333;
        padding: 0 2;
        background: #111111;
        color: #aaaaaa;
    }

    #action-row {
        height: 5;
        background: #111111;
        padding: 0 2;
        display: none;
    }

    #action-label {
        height: 1;
        color: #f4a261;
        padding: 0 0;
    }

    #command-palette {
        display: none;
        height: 10;
        width: 60;
        border: round #3a86ff;
        background: #111;
        color: #e0e0e0;
        layer: overlay;
        offset-y: -5;
        dock: bottom;
    }

    #confirm-row {
        height: 6;
        background: #1a1500;
        border-top: solid #ffbe0b;
        padding: 0 2;
        display: none;
    }

    #confirm-label {
        height: 2;
        color: #ffbe0b;
        padding: 0 0;
    }

    #confirm-hint {
        height: 2;
        color: #aaaaaa;
        padding: 0 0;
    }

    #note-row {
        height: 5;
        background: #0d1a0d;
        border-top: solid #2dc653;
        padding: 0 2;
        display: block;
    }

    #note-label {
        height: 1;
        color: #2dc653;
        padding: 0 0;
    }

    #note-input {
        height: 3;
        border: round #2dc653;
    }

    PagerScreen {
        align: center middle;
        background: rgba(0, 0, 0, 0.6);
    }

    #pager-box {
        width: 90%;
        height: 90%;
        background: #101010;
        border: round #3a86ff;
    }

    #pager-title {
        height: 1;
        background: #16213e;
        color: #e0e0e0;
    }

    #pager-scroll {
        height: 1fr;
        padding: 0 1;
    }

    #pager-hint {
        height: 1;
        color: #aaaaaa;
    }
    """

    BINDINGS = []
    # Never auto-focus the first focusable widget: it is the *hidden* reject
    # input, which would silently swallow menu keystrokes until the first
    # _show_menu_state() clears focus. Inputs are focused explicitly (n / r).
    AUTO_FOCUS = None

    def __init__(self) -> None:
        super().__init__()
        self._waiting = False
        self._decision: Optional[str] = None
        self._event = threading.Event()
        self._plan_store = None  # injected by orchestrator via set_store()
        self._turn_summary = None  # injected by approvals via set_turn_data()
        self._busy_op: str = "starting"
        self._busy_since: float = time.monotonic()
        self._commands = [
            ("/do ", "Execute mode — inject as next task"),
            ("/plan ", "Discuss mode — sends to Opus"),
            ("/skip", "Skip current task"),
            ("/rollback", "Rollback last turn"),
            ("/pause", "Pause session"),
            ("/help", "Show available commands"),
        ]

    def compose(self) -> ComposeResult:
        with Horizontal(id="top-row"):
            yield Static(
                "  [dim]No plan loaded yet.[/dim]", id="plan-panel", markup=True
            )
            yield Static("  [dim]Status:[/dim]  idle", id="status-panel", markup=True)
        yield Static("  [dim]Task Queue[/dim]", id="task-queue-panel", markup=True)
        yield Static(
            "  [dim]Waiting for first turn...[/dim]", id="summary-panel", markup=True
        )
        yield Static(MENU_WAITING, id="menu-bar", markup=True)
        # Reject input row (hidden by default)
        with Vertical(id="action-row"):
            yield Label(
                "  Rejection note (Enter to confirm, Escape to cancel):",
                id="action-label",
            )
            yield Input(
                placeholder="Why are you rejecting this turn?", id="action-input"
            )
        # Human note row (always visible at bottom)
        with Vertical(id="note-row"):
            yield Label(NOTE_LABEL_DEFAULT, id="note-label", markup=True)
            yield Input(
                placeholder="e.g. Don't use SQLAlchemy, use raw psycopg2",
                id="note-input",
            )
        # Replan confirm row (hidden by default)
        with Vertical(id="confirm-row"):
            yield Label(
                "  [bold yellow]⚠ Force Opus replan?[/bold yellow]\n"
                "  This will escalate the current task to Opus for replanning.",
                id="confirm-label",
                markup=True,
            )
            yield Label(
                "  Press [bold green]y[/bold green] to confirm replan  ·  "
                "Press [bold red]n[/bold red] or [dim]Escape[/dim] to cancel",
                id="confirm-hint",
                markup=True,
            )
        yield OptionList(id="command-palette")

    def on_mount(self) -> None:
        global _app_instance
        _app_instance = self
        self.screen.set_focus(None)
        # 1s heartbeat keeps the busy indicator's elapsed time ticking.
        self.set_interval(1.0, self._refresh_menu)
        self._refresh_menu()

    # ------------------------------------------------------------------
    # Store injection
    # ------------------------------------------------------------------

    def set_store(self, store) -> None:
        """Inject the PlanStore so the TUI can write human notes directly."""
        self._plan_store = store

    def _get_store(self):
        """Return plan store, lazily resolving via orchestrator if not yet injected."""
        if self._plan_store is not None:
            return self._plan_store
        # Fallback: try to get from orchestrator thread via global app ref
        try:
            import os
            from pathlib import Path

            from ..state.plan_store import PlanStore

            root = Path(os.getcwd())
            ps = PlanStore(root)
            if ps.is_initialised():
                self._plan_store = ps
                return self._plan_store
        except Exception:
            pass
        return None

    # ------------------------------------------------------------------
    # Thread-safe setters (called from orchestrator thread)
    # ------------------------------------------------------------------

    def set_plan(self, markup: str) -> None:
        self.call_from_thread(
            lambda: self.query_one("#plan-panel", Static).update(markup)
        )

    def set_status(self, markup: str) -> None:
        self.call_from_thread(
            lambda: self.query_one("#status-panel", Static).update(markup)
        )

    def set_task_queue(self, markup: str) -> None:
        self.call_from_thread(
            lambda: self.query_one("#task-queue-panel", Static).update(markup)
        )

    def set_summary(self, markup: str) -> None:
        self.call_from_thread(
            lambda: self.query_one("#summary-panel", Static).update(markup)
        )

    def set_turn_data(self, summary) -> None:
        """Store the full TurnSummary so viewers (d/t) can render it."""
        self._turn_summary = summary

    def set_busy(self, operation: str) -> None:
        """Update the busy indicator. Safe to call from the orchestrator thread."""
        try:
            self.call_from_thread(self._apply_busy, operation)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Menu bar as state indicator
    # ------------------------------------------------------------------

    def _apply_busy(self, operation: str) -> None:
        if operation != self._busy_op:
            self._busy_op = operation
            self._busy_since = time.monotonic()
        self._refresh_menu()

    def _refresh_menu(self) -> None:
        try:
            bar = self.query_one("#menu-bar", Static)
        except Exception:
            return
        if self._waiting:
            bar.update(MENU_WAITING)
        else:
            elapsed = int(time.monotonic() - self._busy_since)
            bar.update(
                f"  [dim]⏳ working — {escape(self._busy_op)}  ({elapsed}s)[/dim]  ·  "
                f"[bold green][n][/bold green] Note  [dim][?] Help[/dim]"
            )

    # ------------------------------------------------------------------
    # Approval flow — called from orchestrator thread
    # ------------------------------------------------------------------

    def wait_for_decision(self) -> str:
        """
        Block orchestrator thread until user makes a decision.
        Returns: 'a', 'e', 'p', 'reject:<note>', 'o' (confirmed replan),
        or 'rollback_confirmed'.
        """
        self._decision = None
        self._event.clear()
        self._waiting = True
        self.call_from_thread(self._show_menu_state)
        self._event.wait()
        return self._decision or ""

    # ------------------------------------------------------------------
    # UI state transitions (all called from main/TUI thread)
    # ------------------------------------------------------------------

    def _show_menu_state(self) -> None:
        """Normal menu — waiting for a/r/d/t/e/p/o."""
        self.query_one("#menu-bar").display = True
        self.query_one("#action-row").display = False
        self.query_one("#confirm-row").display = False
        self.screen.set_focus(None)
        self._refresh_menu()
        if self._waiting:
            # The human is likely tabbed away — ring once when their input is needed.
            self.bell()

    def _show_reject_state(self) -> None:
        """Show rejection note input."""
        self.query_one("#menu-bar").display = False
        self.query_one("#action-row").display = True
        self.query_one("#confirm-row").display = False
        self.query_one("#action-input", Input).clear()
        self.query_one("#action-input", Input).focus()

    def _show_replan_state(self) -> None:
        """Show replan confirmation."""
        self.query_one("#menu-bar").display = False
        self.query_one("#action-row").display = False
        self.query_one("#confirm-row").display = True
        self.screen.set_focus(None)

    # ------------------------------------------------------------------
    # Viewers (modal pagers)
    # ------------------------------------------------------------------

    def _open_help(self) -> None:
        self.push_screen(PagerScreen("Help — keys & commands", HELP_MARKUP))

    def _open_diffs(self) -> None:
        summary = self._turn_summary
        if not summary or not getattr(summary, "file_diffs", None):
            body = "  [dim]No file changes this turn.[/dim]"
        else:
            body = _render_diffs_markup(summary.file_diffs)
        self.push_screen(PagerScreen("File changes this turn", body))

    def _open_tests(self) -> None:
        summary = self._turn_summary
        result = getattr(summary, "test_result", None) if summary else None
        if not result:
            body = "  [dim]No test run this turn.[/dim]"
        else:
            passed = getattr(summary, "tests_passed", None)
            icon = "[green]✓ passed[/green]" if passed else "[red]✗ failed[/red]"
            body = f"  {icon}\n\n{escape(result)}"
        self.push_screen(PagerScreen("Test output", body))

    # ------------------------------------------------------------------
    # Key handling
    # ------------------------------------------------------------------

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id != "note-input":
            return

        val = event.value
        palette = self.query_one("#command-palette", OptionList)

        if val.startswith("/"):
            palette.display = True
            palette.clear_options()
            matches = [c for c in self._commands if c[0].startswith(val)]
            if matches:
                for cmd, desc in matches:
                    palette.add_option(f"{cmd:<10} [dim]{desc}[/dim]")
            else:
                palette.display = False
        else:
            palette.display = False

    def _input_focused(self) -> bool:
        return (
            self.query_one("#note-input", Input).has_focus
            or self.query_one("#action-input", Input).has_focus
        )

    def on_key(self, event: events.Key) -> None:
        # Modal pagers own their keys entirely.
        if isinstance(self.screen, PagerScreen):
            return

        # Help is available any time — even while the agent is working —
        # unless the user is typing in an input field.
        if (event.key == "question_mark" or event.character == "?") and (
            not self._input_focused()
        ):
            self._open_help()
            event.stop()
            return

        if not self._waiting:
            return

        action_row_visible = self.query_one("#action-row").display
        confirm_row_visible = self.query_one("#confirm-row").display
        palette = self.query_one("#command-palette", OptionList)

        # ── Command Palette navigation ──
        if palette.display and self.query_one("#note-input").has_focus:
            if event.key == "up":
                palette.action_cursor_up()
                event.stop()
                return
            elif event.key == "down":
                palette.action_cursor_down()
                event.stop()
                return
            elif event.key == "enter":
                idx = palette.highlighted
                if idx is not None:
                    cmd_text = self._commands[idx][0]
                    self.query_one("#note-input", Input).value = cmd_text
                    palette.display = False
                    event.stop()
                return

        # ── In confirm (replan y/n) state ──
        if confirm_row_visible:
            if event.key == "y":
                self._waiting = False
                if self._decision == "rollback_pending":
                    # Actual rollback happens in orchestrator or we can do it here if we have store
                    # Let's signal 'rollback' to wait_for_decision
                    self._decision = "rollback_confirmed"
                else:
                    self._decision = "o"  # confirmed replan
                self._show_menu_state()
                self._event.set()
                event.stop()
            elif event.key in ("n", "escape"):
                # Cancelled — go back to menu, re-enable waiting
                self._show_menu_state()
                # Re-arm waiting so user can pick something else
                self._waiting = True
                event.stop()
            return

        # ── In action-input (reject note) state ──
        # Input widget handles Enter via on_input_submitted
        # Handle Escape to cancel
        if action_row_visible:
            if event.key == "escape":
                self._show_menu_state()
                self._waiting = True  # re-arm
                event.stop()
            return

        # ── In note-input state — Escape cancels editing (saved note is kept) ──
        note_input = self.query_one("#note-input", Input)
        if note_input.has_focus:
            if event.key == "escape":
                note_input.clear()
                self.query_one("#note-label", Label).update(NOTE_LABEL_DEFAULT)
                self.screen.set_focus(None)
                event.stop()
            return

        # ── Normal menu state ──
        if event.key in ("a", "e", "p"):
            self._waiting = False
            self._decision = event.key
            self._event.set()
            event.stop()

        elif event.key == "r":
            self._show_reject_state()
            event.stop()

        elif event.key == "d":
            self._open_diffs()
            event.stop()

        elif event.key == "t":
            self._open_tests()
            event.stop()

        elif event.key == "o":
            self._show_replan_state()
            event.stop()

        elif event.key == "n":
            self.query_one("#note-input", Input).focus()
            event.stop()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "action-input":
            note = event.value.strip()
            self._waiting = False
            self._decision = f"reject:{note}"
            self._show_menu_state()
            self._event.set()

        elif event.input.id == "note-input":
            note = event.value.strip()
            store = self._get_store()
            if not store:
                return

            if note.startswith("/"):
                self._handle_slash_command(note, store)
                event.input.clear()
                return

            if note:
                store.write_human_note(note)
                self.query_one("#note-label", Label).update(
                    f"  [bold green]✔ Note saved:[/bold green] {note[:60]}"
                )
            else:
                store.clear_human_note()
                self.query_one("#note-label", Label).update(NOTE_LABEL_DEFAULT)
            self.screen.set_focus(None)

    def _handle_slash_command(self, note: str, store) -> None:
        cmd_parts = note.split(" ", 1)
        cmd = cmd_parts[0].lower()
        args = cmd_parts[1].strip() if len(cmd_parts) > 1 else ""

        if cmd == "/do":
            if args:
                store.write_current_task(args)
                store.append_audit("human_command", {"command": "/do", "args": args})
                self.query_one("#note-label", Label).update(
                    f"  [bold blue]✔ Task set:[/bold blue] {args[:60]}"
                )
            else:
                self.query_one("#note-label", Label).update(
                    "[red]✖ /do requires a task description[/red]"
                )

        elif cmd == "/plan":
            if args:
                store.write_human_note(args)
                store.append_audit("human_command", {"command": "/plan", "args": args})
                self.query_one("#note-label", Label).update(
                    f"  [bold blue]✔ Planning note set:[/bold blue] {args[:60]}"
                )
            else:
                self.query_one("#note-label", Label).update(
                    "[red]✖ /plan requires a note[/red]"
                )

        elif cmd == "/skip":
            session = store.read_session()
            phase = session.get("active_phase", 1)
            # Try to get current task name from current_task.md
            current_task_raw = store.read_current_task()
            task_name = "unknown"
            for line in current_task_raw.splitlines():
                line = line.strip().lstrip("#").strip()
                if line:
                    task_name = line
                    break

            store.update_subplan_task_status(phase, task_name, "complete")
            store.clear_current_task()
            store.append_audit("human_command", {"command": "/skip", "task": task_name})
            self.query_one("#note-label", Label).update(
                f"  [bold yellow]✔ Skipped:[/bold yellow] {task_name[:40]}"
            )

        elif cmd == "/rollback":
            # Repurpose replan confirm row for rollback
            self._decision = "rollback_pending"  # Internal state
            self.query_one("#confirm-label", Label).update(
                "  [bold red]⚠ Rollback last turn?[/bold red]\n"
                "  This will undo all file changes and reset the turn counter."
            )
            self._show_replan_state()

        elif cmd == "/pause":
            self._waiting = False
            self._decision = "p"
            self._event.set()

        elif cmd == "/help":
            help_text = "Commands: " + "  ".join(c[0].strip() for c in self._commands)
            self.query_one("#note-label", Label).update(f"[dim]{help_text}[/dim]")

        self.screen.set_focus(None)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def quit_app(self) -> None:
        self.call_from_thread(self.exit)


# ---------------------------------------------------------------------------
# Diff rendering
# ---------------------------------------------------------------------------


def _render_diffs_markup(file_diffs: list) -> str:
    """Colorize unified diffs as Rich markup for the pager."""
    # Lazy import to avoid a module-level cycle (approvals imports tui).
    from .approvals import unified_diff_text

    parts: list = []
    for d in file_diffs:
        if d.is_new:
            badge = "[green]new file[/green]"
        elif d.is_deleted:
            badge = "[red]deleted[/red]"
        else:
            badge = "[yellow]modified[/yellow]"
        parts.append(f"[bold cyan]▌ {escape(d.path)}[/bold cyan]  {badge}")
        diff_text = unified_diff_text(d)
        if not diff_text:
            parts.append("  [dim](no textual change)[/dim]")
        for line in diff_text.splitlines():
            esc = escape(line)
            if line.startswith("+++") or line.startswith("---"):
                parts.append(f"[dim]{esc}[/dim]")
            elif line.startswith("@@"):
                parts.append(f"[cyan]{esc}[/cyan]")
            elif line.startswith("+"):
                parts.append(f"[green]{esc}[/green]")
            elif line.startswith("-"):
                parts.append(f"[red]{esc}[/red]")
            else:
                parts.append(esc)
        parts.append("")
    return "\n".join(parts)
