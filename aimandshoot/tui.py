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
  s  → sandbox replay
"""

from __future__ import annotations

import threading
from typing import Optional

from textual import events
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widgets import Input, Label, Static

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
        border: round #3a86ff;
        padding: 0 1;
        overflow-y: auto;
        color: #e0e0e0;
    }

    #status-panel {
        width: 2fr;
        border: round #8338ec;
        padding: 0 1;
        color: #e0e0e0;
    }

    #summary-panel {
        height: 1fr;
        border: round #444;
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

    #action-input {
        height: 3;
        border: round #f4a261;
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
    """

    BINDINGS = []

    def __init__(self) -> None:
        super().__init__()
        self._waiting = False
        self._decision: Optional[str] = None
        self._event = threading.Event()

    def compose(self) -> ComposeResult:
        with Horizontal(id="top-row"):
            yield Static(
                "  [dim]No plan loaded yet.[/dim]", id="plan-panel", markup=True
            )
            yield Static("  [dim]Status:[/dim]  idle", id="status-panel", markup=True)
        yield Static(
            "  [dim]Waiting for first turn...[/dim]", id="summary-panel", markup=True
        )
        yield Static(
            "  [bold cyan][a][/bold cyan] Approve  "
            "[bold red][r][/bold red] Reject  "
            "[bold magenta][p][/bold magenta] Pause  "
            "[bold blue][o][/bold blue] Replan  "
            "[dim][s][/dim] Sandbox",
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

    def on_mount(self) -> None:
        global _app_instance
        _app_instance = self
        self.screen.set_focus(None)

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
        return self._decision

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

    def on_key(self, event: events.Key) -> None:
        if not self._waiting:
            return

        action_row_visible = self.query_one("#action-row").display
        confirm_row_visible = self.query_one("#confirm-row").display

        # ── In confirm (replan y/n) state ──
        if confirm_row_visible:
            if event.key == "y":
                self._waiting = False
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

        # ── Normal menu state ──
        if event.key in ("a", "p", "s"):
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

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "action-input":
            note = event.value.strip()
            self._waiting = False
            self._decision = f"reject:{note}"
            self._show_menu_state()
            self._event.set()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def quit_app(self) -> None:
        self.call_from_thread(self.exit)