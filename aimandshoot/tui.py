"""
tui.py — Full-screen Textual TUI for aimandshoot.

All user interaction flows through the TUI — no raw input() calls
in background threads. The orchestrator thread calls wait_for_decision()
which blocks until the user acts in the TUI.

Decisions:
  a  → approve
  r  → reject (shows inline text input for note, Escape to cancel)
  e  → edit (not supported in TUI mode, auto-approves)
  p  → pause
  o  → replan (shows inline confirmation panel)
"""

from __future__ import annotations

import threading
from typing import Optional

from textual import events
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widgets import Input, Label, OptionList, Static

_app_instance: Optional["AimandshootApp"] = None


def get_app() -> Optional["AimandshootApp"]:
    return _app_instance


class AimandshootApp(App):
    CSS = """
    Screen {
        background: #0d0d0d;
        layout: vertical;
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

    #note-input {
        height: 3;
        border: round #2dc653;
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

    Screen {
        layers: base overlay;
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
    """

    BINDINGS = []

    def __init__(self) -> None:
        super().__init__()
        self._waiting = False
        self._decision: Optional[str] = None
        self._event = threading.Event()
        self._plan_store = None  # injected by orchestrator via set_store()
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
        yield Static(
            "  [bold cyan][a][/bold cyan] Approve  "
            "[bold red][r][/bold red] Reject  "
            "[bold magenta][p][/bold magenta] Pause  "
            "[bold blue][o][/bold blue] Replan  "
            "[bold green][n][/bold green] Note",
            id="menu-bar",
            markup=True,
        )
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
            yield Label(
                "  [bold green][n][/bold green] Steer next turn (Enter to save, Escape to clear):",
                id="note-label",
                markup=True,
            )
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

            from .plan_store import PlanStore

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

    # ------------------------------------------------------------------
    # Approval flow — called from orchestrator thread
    # ------------------------------------------------------------------

    def wait_for_decision(self) -> str:
        """
        Block orchestrator thread until user makes a decision.
        Returns: 'a', 'e', 'p', 's', 'reject:<note>', 'replan_confirmed', 'replan_cancelled'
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
        """Normal menu — waiting for a/r/e/p/o/s."""
        self.query_one("#menu-bar").display = True
        self.query_one("#action-row").display = False
        self.query_one("#confirm-row").display = False
        self.screen.set_focus(None)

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

    def on_key(self, event: events.Key) -> None:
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

        # ── In note-input state — Escape defocuses and clears ──
        note_input = self.query_one("#note-input", Input)
        if note_input.has_focus:
            if event.key == "escape":
                store = self._get_store()
                if store:
                    store.clear_human_note()
                note_input.clear()
                self.query_one("#note-label", Label).update(
                    "  [bold green][n][/bold green] Steer next turn (Enter to save, Escape to clear):"
                )
                self.screen.set_focus(None)
                event.stop()
            return

        # ── Normal menu state ──
        if event.key in ("a", "p"):
            self._waiting = False
            self._decision = event.key
            self._event.set()
            event.stop()

        elif event.key == "r":
            self._show_reject_state()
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
                self.query_one("#note-label", Label).update(
                    "  [bold green][n][/bold green] Steer next turn (Enter to save, Escape to clear):"
                )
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
