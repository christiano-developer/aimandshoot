"""
tui.py — Full-screen Textual TUI for aimandshoot.

Two-pane workspace layout:

  ┌───────────────────────────────┬────────────────────┐
  │ transcript (scrollback)       │ session state      │
  │   every event of the session  │   status · plan    │
  │                               ├────────────────────┤
  │ menu bar (state / decisions)  │ session config     │
  │ prompt (only when text is     │   models · mode    │
  │         actually wanted)      │                    │
  └───────────────────────────────┴────────────────────┘

All user interaction flows through the TUI — no raw input() calls in
background threads. The orchestrator thread calls wait_for_decision()
which blocks until the user acts here.

A decision point offers options, not a text field. Single keys act directly;
the prompt box appears only for the modes that want a line of text, and
closes again as soon as they are done:

  a  approve                    A  approve + a note steering the next turn
  r  reject — reason required   o  replan  — reason required
  d  diffs   t  test output     e  edit in $EDITOR (TUI suspends)
  p  pause   ?  help            /  open the box for a command or a note

Escape closes the box and leaves the decision pending. PgUp/PgDn scroll the
transcript from anywhere.
"""

from __future__ import annotations

import threading
import time
from typing import NamedTuple, Optional

from rich.markup import escape
from textual import events
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Input, OptionList, RichLog, Static

_app_instance: Optional["AimandshootApp"] = None


def get_app() -> Optional["AimandshootApp"]:
    return _app_instance


# ---------------------------------------------------------------------------
# Menu bar renderings
# ---------------------------------------------------------------------------

MENU_WAITING = (
    "  [bold cyan][a][/bold cyan] Approve  "
    "[bold cyan][A][/bold cyan] Approve+note  "
    "[bold red][r][/bold red] Reject  "
    "[bold yellow][d][/bold yellow] Diff  "
    "[bold yellow][t][/bold yellow] Tests  "
    "[bold white][e][/bold white] Edit  "
    "[bold magenta][p][/bold magenta] Pause  "
    "[bold blue][o][/bold blue] Replan  "
    "[dim]\\[/] Command  [?] Help[/dim]"
)

MENU_APPROVE_NOTE = (
    "  [bold cyan]✓ approve + note[/bold cyan] — steers the next turn"
    "  ·  Enter to send  ·  Escape to cancel"
)

MENU_REJECT = (
    "  [bold red]✍ why are you rejecting this?[/bold red] — a reason is required"
    "  ·  Escape to cancel"
)

MENU_ENDED = (
    "  [bold]run finished[/bold]  ·  [cyan]\\[/] then /do <task>[/cyan] continues"
    "  ·  PgUp/PgDn scrolls  ·  [bold cyan][q][/bold cyan] exit"
)

MENU_REPLAN = (
    "  [bold blue]⟳ what should the architect do differently?[/bold blue]"
    " — a reason is required  ·  Escape to cancel"
)

MENU_COMMAND = (
    "  [bold]/command[/bold] — or plain text to steer the next turn"
    "  ·  Enter to send  ·  Escape to close"
)

CONFIRM_ROLLBACK = (
    "  [bold red]⚠ Rollback last turn?[/bold red] undoes file changes and resets"
    " the turn counter\n"
    "  [bold green][y][/bold green] confirm  ·  [bold red][n][/bold red]/Esc cancel"
)

PROMPT_PLACEHOLDER = "/command · or plain text to steer the next turn"
PROMPT_PLACEHOLDER_APPROVE = "note to steer the next turn"
PROMPT_PLACEHOLDER_REJECT = "why are you rejecting this turn?"
PROMPT_PLACEHOLDER_REPLAN = "what should the architect change?"


class _CaptureMode(NamedTuple):
    """A prompt-box mode that collects one line of text for a pending decision.

    `required` is the point of the type: a rejection with no reason spends a
    retry and tells the builder nothing, and a replan with no reason is what
    made a human's "I want a different stack" arrive at the architect as "the
    builder failed three times". An empty Enter is refused, not sent blank.
    """

    menu: str
    placeholder: str
    prefix: str
    required: bool


_CAPTURE_MODES = {
    "approve_note": _CaptureMode(
        MENU_APPROVE_NOTE, PROMPT_PLACEHOLDER_APPROVE, "approve:", True
    ),
    "reject": _CaptureMode(MENU_REJECT, PROMPT_PLACEHOLDER_REJECT, "reject:", True),
    "replan": _CaptureMode(MENU_REPLAN, PROMPT_PLACEHOLDER_REPLAN, "replan:", True),
}

# Modes in which the prompt box is on screen at all. At rest a decision point
# offers options, not a blinking text field.
_TEXT_MODES = frozenset({"command", *_CAPTURE_MODES})

HELP_MARKUP = "\n".join(
    [
        "[bold]Decision keys[/bold]",
        "",
        "  [bold cyan]a[/bold cyan]  approve this turn",
        "  [bold cyan]A[/bold cyan]  approve [bold]and[/bold] attach a note — it "
        "steers the next turn",
        "  [bold red]r[/bold red]  reject — a reason is required",
        "  [bold yellow]d[/bold yellow]  view this turn's file diffs",
        "  [bold yellow]t[/bold yellow]  view test output",
        "  [bold white]e[/bold white]  open changed files in $EDITOR (TUI suspends)",
        "  [bold magenta]p[/bold magenta]  pause the session",
        "  [bold blue]o[/bold blue]  force an architect replan — a reason is required",
        "",
        "[bold]The prompt box[/bold]",
        "",
        "  It is not always on screen: a decision point offers options, not a "
        "text field.",
        "  [cyan]/[/cyan] opens it for a command, or for plain text saved as a "
        "steering note",
        "  for the [bold]next[/bold] prompt only. A note attached with "
        "[bold cyan]A[/bold cyan] does the same",
        "  at the moment you have just read the diff.",
        "  For a rule that must hold [bold]every[/bold] turn, use "
        "[cyan]/constraint[/cyan].",
        "  Escape closes the box; a pending decision stays pending.",
        "",
        "[bold]Slash commands[/bold]",
        "",
        "  [cyan]/do <task>[/cyan]         inject a task — also continues a "
        "finished run",
        "  [cyan]/constraint <rule>[/cyan] standing rule for every turn "
        "(blank lists them)",
        "  [cyan]/plan <note>[/cyan]       send a planning note to the architect",
        "  [cyan]/skip[/cyan]              skip the current task",
        "  [cyan]/rollback[/cyan]          roll back the last turn (asks to confirm)",
        "  [cyan]/pause[/cyan]             pause the session",
        "  [cyan]/help[/cyan]              list commands in the transcript",
        "",
        "[bold]Session config (applies next turn)[/bold]",
        "",
        "  [cyan]/model architect|builder <id>[/cyan]  switch a model",
        "  [cyan]/effort low|medium|high[/cyan]        output + thinking budget",
        "  [cyan]/auto on|off[/cyan]                   auto-approve when tests pass",
        "  [cyan]/context <0-5>[/cyan]                 recent turns sent per prompt",
        "",
        "[bold]Scrolling[/bold]",
        "",
        "  PgUp/PgDn or the mouse wheel scroll the transcript.",
        "",
        "[dim]Escape or q closes this overlay.  ? opens it any time.[/dim]",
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


# ---------------------------------------------------------------------------
# Prompt input — always focused, dispatches decision hotkeys when empty
# ---------------------------------------------------------------------------


class PromptInput(Input):
    """The workspace prompt. On screen only while something wants a line of
    text; while it is open, every key is text. PgUp/PgDn are always forwarded
    to the transcript, and Escape closes the box.

    `select_on_focus` is off: the box is opened programmatically, sometimes
    pre-filled (`/` for a command), and the default select-all meant the first
    keystroke wiped what it was opened with.
    """

    def __init__(self, **kwargs) -> None:
        kwargs.setdefault("select_on_focus", False)
        super().__init__(**kwargs)

    def on_key(self, event: events.Key) -> None:
        app = self.app
        if not isinstance(app, AimandshootApp):
            return

        # Transcript scrolling works regardless of input state.
        if event.key in ("pageup", "pagedown"):
            log = app.query_one("#transcript", RichLog)
            if event.key == "pageup":
                log.scroll_page_up()
            else:
                log.scroll_page_down()
            event.prevent_default()
            event.stop()
            return

        # Command-palette navigation while it is showing.
        palette = app.query_one("#command-palette", OptionList)
        if palette.display:
            if event.key == "up":
                palette.action_cursor_up()
                event.prevent_default()
                event.stop()
                return
            if event.key == "down":
                palette.action_cursor_down()
                event.prevent_default()
                event.stop()
                return
            if event.key == "enter":
                idx = palette.highlighted
                matches = app._palette_matches
                if idx is not None and idx < len(matches):
                    chosen = matches[idx][0]
                    palette.display = False
                    if chosen.endswith(" "):
                        # Listed with a trailing space = takes an argument.
                        # Complete it and wait for the rest of the line.
                        self.value = chosen
                        self.action_end()
                    else:
                        # Nothing left to type, so Enter runs it. Completing
                        # here and demanding a second Enter is what turned one
                        # keystroke too many into "✖ /do requires a task
                        # description".
                        self.value = ""
                        app._close_prompt()
                        app._handle_slash_command(chosen, app._get_store())
                    event.prevent_default()
                    event.stop()
                return

        if event.key == "escape":
            # One meaning everywhere: close the box. A pending decision is
            # still pending — cancelling the text is not answering the
            # question, and the menu comes straight back to say so.
            if app._mode == "confirm":
                app._cancel_confirm()
            else:
                app._close_prompt()
            event.prevent_default()
            event.stop()


class AimandshootApp(App):
    CSS = """
    /* No background fills anywhere — the terminal's own background (and the
       user's theme) shows through. Borders are square: `round` corners read
       as a widget toolkit, not a terminal tool. */
    Screen {
        layout: vertical;
        layers: base overlay;
        background: transparent;
    }

    RichLog, Static, Input, OptionList, VerticalScroll {
        background: transparent;
    }

    /* Scrollbars are 2 cells wide by default, which reads as a widget
       toolkit's furniture. One cell, dim, no gutter: a hairline that shows
       position without taking space from the content. */
    Screen, RichLog, Static, OptionList, VerticalScroll {
        scrollbar-size: 1 1;
        scrollbar-background: transparent;
        scrollbar-background-hover: transparent;
        scrollbar-background-active: transparent;
        scrollbar-color: #3a3a3a;
        scrollbar-color-hover: #555555;
        scrollbar-color-active: #6a9955;
    }

    #workspace {
        layout: horizontal;
        height: 1fr;
    }

    #left-pane {
        layout: vertical;
        width: 3fr;
    }

    #right-pane {
        layout: vertical;
        width: 2fr;
    }

    #transcript {
        height: 1fr;
        border: solid #444444;
        border-title-color: #888888;
        padding: 0 1;
    }

    #menu-bar {
        height: 2;
        padding: 0 1;
        color: #aaaaaa;
    }

    #prompt-input {
        height: 3;
        border: solid #555555;
    }

    #prompt-input:focus {
        border: solid #6a9955;
    }

    #state-panel {
        height: 2fr;
        border: solid #444444;
        border-title-color: #888888;
        padding: 0 1;
        overflow-y: auto;
    }

    #config-panel {
        height: 11;
        border: solid #444444;
        border-title-color: #888888;
        padding: 0 1;
    }

    #command-palette {
        display: none;
        height: 10;
        width: 60;
        border: solid #666666;
        layer: overlay;
        offset-y: -5;
        dock: bottom;
    }

    PagerScreen {
        align: center middle;
        background: transparent;
    }

    /* The pager takes the whole screen rather than floating as a dimmed
       card: a modal is the one place that must occlude what is under it,
       and full-bleed keeps it from needing a tinted backdrop to do so. */
    #pager-box {
        width: 100%;
        height: 100%;
        background: $background;
        border: solid #666666;
    }

    #pager-title {
        height: 1;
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
    # Nothing is focused at rest: the prompt box is hidden until a mode wants
    # text, so keys reach App.on_key and act as decisions.
    AUTO_FOCUS = None

    def __init__(self) -> None:
        super().__init__()
        self._waiting = False
        self._decision: Optional[str] = None
        self._event = threading.Event()
        self._plan_store = None  # injected by orchestrator via set_store()
        self._turn_summary = None  # injected by approvals via set_turn_data()
        self._session_config = None  # injected via set_session_config()
        self._busy_op: str = "starting"
        self._busy_since: float = time.monotonic()
        self._ended = False  # run finished — transcript stays up until 'q'
        self._restart_event = threading.Event()
        self._restart_requested = False
        self._shutting_down = False
        # UI modes: _mode ∈ {menu, confirm}. _input_mode is "closed" whenever
        # the prompt box is off screen, "command" when opened with /, or one
        # of _CAPTURE_MODES when it is collecting text for a decision.
        self._mode: str = "menu"
        self._confirm_kind: str = "replan"
        self._input_mode: str = "closed"
        self._status_markup: str = "  [dim]Status:[/dim]  idle"
        self._plan_markup: str = "  [dim]No plan loaded yet.[/dim]"
        self._palette_matches: list = []  # commands currently shown in the palette
        self._commands = [
            ("/do ", "Execute mode — inject as next task"),
            ("/constraint ", "Standing rule — applies to every turn"),
            ("/plan ", "Discuss mode — sends to the architect"),
            ("/skip", "Skip current task"),
            ("/rollback", "Rollback last turn"),
            ("/pause", "Pause session"),
            ("/model ", "Switch model: architect|builder <id>"),
            ("/effort ", "Set effort: low|medium|high"),
            ("/auto ", "Autonomy: on|off"),
            ("/context ", "Context depth: 0-5 recent turns"),
            ("/help", "Show available commands"),
        ]

    def compose(self) -> ComposeResult:
        with Horizontal(id="workspace"):
            with Vertical(id="left-pane"):
                yield RichLog(id="transcript", markup=True, wrap=True)
                yield Static(MENU_WAITING, id="menu-bar", markup=True)
                yield PromptInput(placeholder=PROMPT_PLACEHOLDER, id="prompt-input")
            with Vertical(id="right-pane"):
                yield Static(self._status_markup, id="state-panel", markup=True)
                yield Static(
                    "  [dim]No session config attached.[/dim]",
                    id="config-panel",
                    markup=True,
                )
        yield OptionList(id="command-palette")

    def on_mount(self) -> None:
        global _app_instance
        _app_instance = self
        self.query_one("#transcript", RichLog).border_title = "session"
        self.query_one("#state-panel", Static).border_title = "state"
        self.query_one("#config-panel", Static).border_title = "config"
        self.query_one("#prompt-input", PromptInput).display = False
        self._render_config()
        # 1s heartbeat keeps the busy indicator's elapsed time ticking.
        self.set_interval(1.0, self._refresh_menu)
        self._refresh_menu()

    # ------------------------------------------------------------------
    # Injection (store / session config)
    # ------------------------------------------------------------------

    def set_store(self, store) -> None:
        """Inject the PlanStore so the TUI can write human notes directly."""
        self._plan_store = store

    def _get_store(self):
        """Return plan store, lazily resolving via orchestrator if not yet injected."""
        if self._plan_store is not None:
            return self._plan_store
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

    def set_session_config(self, config) -> None:
        """Attach the live OrchestratorConfig (before app.run() — rendered on
        mount; the config panel becomes interactive in a later phase)."""
        self._session_config = config

    def _render_config(self) -> None:
        panel = self.query_one("#config-panel", Static)
        cfg = self._session_config
        if cfg is None:
            panel.update("  [dim]No session config attached.[/dim]")
            return
        rows = [
            ("architect", getattr(cfg, "architect_model", "—")),
            ("builder", getattr(cfg, "builder_model", "—")),
            ("autonomy", getattr(cfg, "approval_mode", "—")),
            ("effort", getattr(cfg, "effort", "—")),
            ("context", getattr(cfg, "context_depth", "—")),
        ]
        lines = [f"  [dim]{label:<10}[/dim] {escape(str(value))}" for label, value in rows]
        panel.update("\n".join(lines))

    # ------------------------------------------------------------------
    # Thread-safe setters (called from orchestrator thread)
    # ------------------------------------------------------------------

    def set_plan(self, markup: str) -> None:
        self.call_from_thread(self._apply_plan, markup)

    def _apply_plan(self, markup: str) -> None:
        self._plan_markup = markup
        self._render_state_panel()

    def set_status(self, markup: str) -> None:
        self.call_from_thread(self._apply_status, markup)

    def _apply_status(self, markup: str) -> None:
        self._status_markup = markup
        self._render_state_panel()

    def _render_state_panel(self) -> None:
        self.query_one("#state-panel", Static).update(
            f"{self._status_markup}\n\n{self._plan_markup}"
        )

    def set_summary(self, markup: str) -> None:
        """Turn summaries are transcript events in the workspace layout."""
        self.transcript(markup)

    def transcript(self, markup: str) -> None:
        """Append an event to the transcript. Safe from any thread."""
        try:
            self.call_from_thread(self._append_transcript, markup)
        except Exception:
            # call_from_thread refuses same-thread calls — append directly.
            try:
                self._append_transcript(markup)
            except Exception:
                pass

    def _append_transcript(self, markup: str) -> None:
        self.query_one("#transcript", RichLog).write(markup)

    def set_turn_data(self, summary) -> None:
        """Store the full TurnSummary so viewers (d/t) can render it."""
        try:
            self.call_from_thread(setattr, self, "_turn_summary", summary)
        except Exception:
            self._turn_summary = summary

    def set_busy(self, operation: str) -> None:
        """Update the busy indicator. Safe to call from the orchestrator thread."""
        try:
            self.call_from_thread(self._apply_busy, operation)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Run lifecycle — ended state and restart
    # ------------------------------------------------------------------

    def request_restart(self) -> None:
        """Ask the runner to start the orchestrator loop again."""
        self._restart_requested = True
        self._ended = False
        self._append_transcript("  [bold cyan]▶ continuing the run…[/bold cyan]")
        self._refresh_menu()
        self._restart_event.set()

    def wait_for_restart(self) -> bool:
        """Block the orchestrator thread until a restart is asked for.

        Returns False when the app is shutting down, which is how the runner
        thread learns to stop waiting and exit.
        """
        self._restart_event.wait()
        self._restart_event.clear()
        return self._restart_requested and not self._shutting_down

    def exit(self, *args, **kwargs):  # type: ignore[override]
        # A thread parked in wait_for_restart() would otherwise keep waiting
        # for an event that can no longer arrive.
        self._shutting_down = True
        self._restart_event.set()
        return super().exit(*args, **kwargs)

    def session_ended(self, message: str = "Session ended") -> None:
        """Put the workspace into its terminal state — the run is over, but
        the transcript stays readable until the user chooses to leave."""
        try:
            self.call_from_thread(self._apply_ended, message)
        except Exception:
            # call_from_thread refuses same-thread calls; the app may also
            # already be gone (user quit first). Neither can fail the run.
            try:
                self._apply_ended(message)
            except Exception:
                pass

    def _apply_ended(self, message: str) -> None:
        self._ended = True
        self._restart_requested = False
        self._waiting = False
        self._append_transcript(f"\n  [bold]{escape(message)}[/bold]")
        self._append_transcript(
            "  [dim]/do <task> continues the run · q exits.[/dim]"
        )
        self._refresh_menu()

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
        if self._mode == "confirm":
            bar.update(CONFIRM_ROLLBACK)
        elif self._input_mode in _CAPTURE_MODES:
            bar.update(_CAPTURE_MODES[self._input_mode].menu)
        elif self._input_mode == "command":
            bar.update(MENU_COMMAND)
        elif self._ended:
            bar.update(MENU_ENDED)
        elif self._waiting:
            bar.update(MENU_WAITING)
        else:
            elapsed = int(time.monotonic() - self._busy_since)
            bar.update(
                f"  [dim]⏳ working — {escape(self._busy_op)}  ({elapsed}s)[/dim]  ·  "
                f"[dim]\\[/] command · [?] help[/dim]"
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

    def _decide(self, decision: str) -> None:
        """Resolve the pending decision and wake the orchestrator thread."""
        self._waiting = False
        self._decision = decision
        self._mode = "menu"
        self._close_prompt(refresh=False)
        self._refresh_menu()
        self._event.set()

    # ------------------------------------------------------------------
    # UI state transitions (all called from main/TUI thread)
    # ------------------------------------------------------------------

    def _show_menu_state(self) -> None:
        """Decision pending — show the key menu and ring once."""
        self._mode = "menu"
        self._refresh_menu()
        if self._waiting:
            # The human is likely tabbed away — ring once when input is needed.
            self.bell()

    def _open_prompt(self, mode: str, value: str = "") -> None:
        """Put the prompt box on screen in `mode` and focus it.

        The box is off screen the rest of the time — a decision point offers
        options, and a text field that is always there invites typing into a
        moment that wants a choice.
        """
        self._input_mode = mode
        prompt = self.query_one("#prompt-input", PromptInput)
        prompt.display = True
        prompt.value = value
        prompt.placeholder = (
            _CAPTURE_MODES[mode].placeholder
            if mode in _CAPTURE_MODES
            else PROMPT_PLACEHOLDER
        )
        prompt.focus()
        prompt.action_end()
        self._refresh_menu()

    def _close_prompt(self, refresh: bool = True) -> None:
        """Take the prompt box off screen. A pending decision stays pending."""
        if self._input_mode == "closed":
            return
        self._input_mode = "closed"
        prompt = self.query_one("#prompt-input", PromptInput)
        prompt.value = ""
        prompt.display = False
        self.query_one("#command-palette", OptionList).display = False
        self.set_focus(None)
        if refresh:
            self._refresh_menu()

    def _enter_capture_mode(self, kind: str) -> None:
        """Switch the prompt box to capturing a line of text for a decision."""
        self._open_prompt(kind)

    def _enter_reject_mode(self) -> None:
        self._enter_capture_mode("reject")

    def _enter_confirm(self, kind: str) -> None:
        self._mode = "confirm"
        self._confirm_kind = kind
        self.query_one("#prompt-input", PromptInput).value = ""
        self._refresh_menu()

    def _cancel_confirm(self) -> None:
        self._mode = "menu"
        self._refresh_menu()

    # ------------------------------------------------------------------
    # Hotkey dispatch (prompt box closed, or focus elsewhere)
    # ------------------------------------------------------------------

    def _handle_hotkey(self, key: str, character: Optional[str] = None) -> bool:
        """Single-key actions. Returns True when the key was consumed."""
        if isinstance(self.screen, PagerScreen):
            return False

        if key == "question_mark" or character == "?":
            self._open_help()
            return True

        if self._mode == "confirm":
            if key == "y":
                self._decide("rollback_confirmed")
                return True
            if key in ("n", "escape"):
                self._cancel_confirm()
                return True
            return False

        # `/` opens the box from any state — it is the only way in now that it
        # is not permanently on screen.
        if self._input_mode == "closed" and (key == "slash" or character == "/"):
            self._open_prompt("command", "/")
            return True

        if self._ended:
            # The run is over: the only meaningful key is the way out.
            if key == "q":
                self.exit()
                return True
            return False

        if not self._waiting or self._input_mode != "closed":
            return False

        if key in ("a", "e", "p"):
            self._decide(key)
            return True
        if character == "A":
            # Approve *and* steer. The note reaches the next turn, written at
            # the one moment the human has just read the diff.
            self._enter_capture_mode("approve_note")
            return True
        if key == "r":
            self._enter_reject_mode()
            return True
        if key == "d":
            self._open_diffs()
            return True
        if key == "t":
            self._open_tests()
            return True
        if key == "o":
            # Asking for the reason *is* the confirmation — and unlike the old
            # y/n gate it gives the architect something to act on. A replan
            # with no reason reaches it as "the builder failed", which is how
            # a run once got replanned straight back onto the stack the human
            # was trying to get rid of.
            self._enter_capture_mode("replan")
            return True
        return False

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
    # Key handling — App level (prompt box handles its own keys)
    # ------------------------------------------------------------------

    def on_key(self, event: events.Key) -> None:
        if isinstance(self.screen, PagerScreen):
            return
        if self.query_one("#prompt-input", PromptInput).has_focus:
            return  # PromptInput dispatches its own hotkeys
        if event.key in ("pageup", "pagedown"):
            log = self.query_one("#transcript", RichLog)
            if event.key == "pageup":
                log.scroll_page_up()
            else:
                log.scroll_page_down()
            event.stop()
            return
        if self._handle_hotkey(event.key, event.character):
            event.stop()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id != "prompt-input":
            return
        val = event.value
        palette = self.query_one("#command-palette", OptionList)
        if val.startswith("/") and self._input_mode == "command":
            palette.display = True
            palette.clear_options()
            self._palette_matches = [c for c in self._commands if c[0].startswith(val)]
            if self._palette_matches:
                for cmd, desc in self._palette_matches:
                    palette.add_option(f"{cmd:<10} [dim]{desc}[/dim]")
            else:
                palette.display = False
        else:
            palette.display = False

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "prompt-input":
            return
        text = event.value.strip()

        mode = _CAPTURE_MODES.get(self._input_mode)
        if mode is not None:
            if mode.required and not text:
                # Refused, not sent blank: an empty rejection spends a retry
                # and tells the builder nothing, and an empty replan reaches
                # the architect indistinguishable from a builder that failed.
                self.transcript(f"  [yellow]✖ {escape(mode.placeholder)}[/yellow]")
                return
            self._decide(f"{mode.prefix}{text}")
            return

        if text.startswith("/"):
            # A command that needs an argument keeps what was typed, so the
            # user finishes the line instead of retyping the command.
            if self._handle_slash_command(text, self._get_store()) is not False:
                self._close_prompt()
            return

        store = self._get_store()
        if not store:
            return
        if text:
            store.write_human_note(text)
            self.transcript(f"  [green]✎ note saved:[/green] {escape(text[:80])}")
        else:
            store.clear_human_note()
            self.transcript("  [dim]✎ note cleared[/dim]")
        self._close_prompt()

    def _usage_hint(self, usage: str) -> bool:
        """Show a command's usage and report that the input should be kept.

        Returning False tells `on_input_submitted` not to clear the box: the
        command is right, only the argument is missing.
        """
        self.transcript(f"  [dim]usage: {escape(usage)}[/dim]")
        return False

    def _handle_slash_command(self, note: str, store) -> Optional[bool]:
        """Run a slash command. Returns False when the input should be kept
        (an argument is missing); anything else clears the prompt box."""
        cmd_parts = note.split(" ", 1)
        cmd = cmd_parts[0].lower()
        args = cmd_parts[1].strip() if len(cmd_parts) > 1 else ""

        # Session-config commands need no plan store.
        if cmd in ("/model", "/effort", "/auto", "/context"):
            self._handle_config_command(cmd, args)
            return

        if store is None:
            self.transcript("  [red]✖ no session found in this directory[/red]")
            return

        if cmd == "/do":
            if args:
                # Queued, never written straight to current_task.md: the loop
                # promotes it between turns. Writing the current task from here
                # raced `_finalise_turn`, which rewrites that file at the end of
                # every turn — a /do typed mid-turn was silently destroyed and
                # only took effect when retyped after the run had ended.
                store.write_human_task(args)
                store.append_audit("human_command", {"command": "/do", "args": args})
                if self._ended:
                    # The loop has exited, so nothing would ever promote it.
                    self.transcript(f"  [blue]▶ task set:[/blue] {escape(args[:80])}")
                    self.request_restart()
                else:
                    self.transcript(
                        f"  [blue]▶ task queued:[/blue] {escape(args[:80])}"
                        "  [dim]— starts after this turn[/dim]"
                    )
            else:
                return self._usage_hint("/do <task description>")

        elif cmd == "/constraint":
            if args:
                store.add_constraint(args)
                store.append_audit(
                    "human_command", {"command": "/constraint", "args": args}
                )
                self.transcript(
                    f"  [green]⚑ constraint added:[/green] {escape(args[:80])}"
                )
            else:
                current = store.read_constraints()
                if current:
                    self.transcript("  [bold]Standing constraints[/bold]")
                    for line in current.splitlines():
                        self.transcript(f"  [green]{escape(line)}[/green]")
                else:
                    self.transcript(
                        "  [dim]No standing constraints. "
                        "/constraint <rule> adds one.[/dim]"
                    )

        elif cmd == "/plan":
            if args:
                store.write_human_note(args)
                store.append_audit("human_command", {"command": "/plan", "args": args})
                self.transcript(f"  [blue]▶ planning note:[/blue] {escape(args[:80])}")
            else:
                return self._usage_hint("/plan <note>")

        elif cmd == "/skip":
            session = store.read_session()
            phase = session.get("active_phase", 1)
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
            self.transcript(f"  [yellow]⏭ skipped:[/yellow] {escape(task_name[:60])}")

        elif cmd == "/rollback":
            self._enter_confirm("rollback")

        elif cmd == "/pause":
            self._decide("p")

        elif cmd == "/help":
            help_text = "  ".join(c[0].strip() for c in self._commands)
            self.transcript(f"  [dim]commands: {help_text}[/dim]")

    def _handle_config_command(self, cmd: str, args: str) -> None:
        """Mutate the live session config. The engine reads config fresh each
        turn, so changes apply from the next turn onward."""
        cfg = self._session_config
        if cfg is None:
            self.transcript("  [red]✖ no session config attached[/red]")
            return

        if cmd == "/model":
            parts = args.split(None, 1)
            if len(parts) != 2 or parts[0] not in ("architect", "builder"):
                self.transcript(
                    "  [red]✖ usage: /model architect|builder <model-id>[/red]"
                )
                return
            role, model_id = parts[0], parts[1].strip()
            from ..providers.router import PROVIDER_MODELS, _resolve_provider

            try:
                provider = _resolve_provider(None)
            except Exception:
                provider = None
            allowed = PROVIDER_MODELS.get(provider or "", {}).get("all")
            if allowed and model_id not in allowed:
                self.transcript(
                    f"  [red]✖ '{escape(model_id)}' is not valid for provider "
                    f"'{provider}'. Choose from: {', '.join(allowed)}[/red]"
                )
                return
            setattr(cfg, f"{role}_model", model_id)
            self._persist_model_choice(cfg)
            self.transcript(
                f"  [cyan]⚙ {role} model → {escape(model_id)}[/cyan] "
                f"[dim](applies next turn)[/dim]"
            )

        elif cmd == "/effort":
            value = args.lower()
            if value not in ("low", "medium", "high"):
                self.transcript("  [red]✖ usage: /effort low|medium|high[/red]")
                return
            cfg.effort = value
            self.transcript(
                f"  [cyan]⚙ effort → {value}[/cyan] [dim](applies next turn)[/dim]"
            )

        elif cmd == "/auto":
            value = args.lower()
            if value not in ("on", "off"):
                self.transcript("  [red]✖ usage: /auto on|off[/red]")
                return
            cfg.approval_mode = "auto" if value == "on" else "manual"
            self.transcript(
                f"  [cyan]⚙ autonomy → {cfg.approval_mode}[/cyan] "
                f"[dim](applies next turn)[/dim]"
            )

        elif cmd == "/context":
            try:
                depth = int(args)
            except ValueError:
                depth = -1
            if not 0 <= depth <= 5:
                self.transcript("  [red]✖ usage: /context <0-5>[/red]")
                return
            cfg.context_depth = depth
            self.transcript(
                f"  [cyan]⚙ context depth → {depth} recent turn(s)[/cyan] "
                f"[dim](applies next turn)[/dim]"
            )

        self._render_config()

    def _persist_model_choice(self, cfg) -> None:
        """Write the switched models through to the project config.yaml."""
        try:
            from ..cli import _persist_models

            _persist_models(cfg.root, cfg.architect_model, cfg.builder_model)
        except Exception:
            pass  # persistence is best-effort; the live session already changed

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
