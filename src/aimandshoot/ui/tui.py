"""
tui.py — Full-screen Textual TUI for aimandshoot.

Horizontal bands, top to bottom:

  ┌ status ───────────────────────────┬ config ─────────────────────┐
  │ status · turn · model · retries   │ architect · builder         │
  │ tokens · cost · budget · left     │ autonomy · effort · ctx [c] │
  ├ session ──────────────────────────┴─────────────────────────────┤
  │ the transcript: every event of the run, scrollable, selectable  │
  ├ plan ───────────────────────────────────────────────────────────┤
  │ phases and tasks, checkbox ground truth                         │
  ├─────────────────────────────────────────────────────────────────┤
  │ menu bar (state / decisions)   ·   prompt (only when text is    │
  │                                     actually wanted)            │
  └─────────────────────────────────────────────────────────────────┘

The bands are horizontal because the session's numbers are short and many:
in a narrow right-hand column each one needs its own row, `Operation` wraps
mid-sentence, and the plan falls below the fold. Across the full width they
fit on two lines and the plan gets a band wide enough to read.

Status and config then share the *same* band, split left/right, because two
full-width bands is 7 rows of border and padding spent on ten short numbers
and six short settings. Side by side they cost 4, the transcript gets the
other 3, and the settings sit next to the numbers they explain instead of at
the far bottom of the screen.

All user interaction flows through the TUI — no raw input() calls in
background threads. The orchestrator thread calls wait_for_decision()
which blocks until the user acts here.

A decision point offers options, not a text field. Single keys act directly;
the prompt box appears only for the modes that want a line of text, and
closes again as soon as they are done:

  a  approve                    A  approve + a note steering the next turn
  r  reject — reason required   o  replan  — reason required
  d  diffs   t  test output     e  edit in $EDITOR (TUI suspends)
  p  pause   c  settings        P  show/hide the plan band
  ?  help    /  open the box for a command or a note

Escape closes the box and leaves the decision pending. PgUp/PgDn scroll the
transcript from anywhere.

Text is selectable: drag to select, ctrl+c to copy. Textual provides both,
but only for widgets that implement `get_selection`, and `RichLog` — the one
widget holding the run's error messages — does not. `Transcript` below does.
"""

from __future__ import annotations

import json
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
    "[dim][c] Settings  \\[/] Command  [?] Help[/dim]"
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
    "  ·  [cyan][c][/cyan] settings  ·  PgUp/PgDn scrolls"
    "  ·  [bold cyan][q][/bold cyan] exit"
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
    "  [bold red]⚠ Undo this turn?[/bold red] restores the files it changed"
    " and drops it — nothing is approved\n"
    "  [bold green][y][/bold green] confirm  ·  [bold red][n][/bold red]/Esc cancel"
)

CONFIRM_ROLLBACK_QUEUED = (
    "  [bold red]⚠ Discard the turn in progress?[/bold red] it finishes, its"
    " file changes are undone instead of offered for approval, and the run"
    " moves on\n"
    "  [bold green][y][/bold green] confirm  ·  [bold red][n][/bold red]/Esc cancel"
)

CONFIRM_ROLLBACK_LAST = (
    "  [bold red]⚠ Undo the last approved turn?[/bold red] restores its files"
    " from the snapshot taken before it\n"
    "  [bold green][y][/bold green] confirm  ·  [bold red][n][/bold red]/Esc cancel"
)

# What `y` confirms depends on where the run is: a pending decision can drop
# its own turn, a running turn can only be told what to do when it arrives at
# the gate, and only a stopped run can safely rewrite approved history — the
# engine is not reading or writing the plan store then.
_CONFIRM_MENUS = {
    "rollback": CONFIRM_ROLLBACK,
    "rollback_queued": CONFIRM_ROLLBACK_QUEUED,
    "rollback_last": CONFIRM_ROLLBACK_LAST,
}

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
        "[bold]Workspace keys[/bold]",
        "",
        "  [bold cyan]c[/bold cyan]  open settings — every value the session reads",
        "  [bold cyan]P[/bold cyan]  show or hide the plan band",
        "  [bold cyan]?[/bold cyan]  this help",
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
        "  [cyan]/settings[/cyan]          open the settings screen",
        "  [cyan]/help[/cyan]              list commands in the transcript",
        "",
        "[bold]Session config (applies next turn)[/bold]",
        "",
        "  Everything is editable on the settings screen "
        "([bold cyan]c[/bold cyan]) — these are shortcuts:",
        "  [cyan]/model architect|builder <id>[/cyan]  switch a model",
        "  [cyan]/effort low|medium|high[/cyan]        output + thinking budget",
        "  [cyan]/auto on|off[/cyan]                   auto-approve when tests pass",
        "  [cyan]/context <0-5>[/cyan]                 recent turns sent per prompt",
        "",
        "[bold]Scrolling and copying[/bold]",
        "",
        "  PgUp/PgDn or the mouse wheel scroll the transcript.",
        "  Drag to select text; [bold cyan]ctrl+c[/bold cyan] copies the selection.",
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
                "  [dim]↑/↓ PgUp/PgDn scroll  ·  drag to select, ctrl+c copies"
                "  ·  Escape/q close[/dim]",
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
# Settings — every value the running session reads
# ---------------------------------------------------------------------------


class _Setting(NamedTuple):
    """One editable row of the settings screen.

    `kind` decides how the value is edited: `choice`, `model` and `bool` cycle
    in place (Enter, ←/→, or a click), everything else opens a one-line editor
    pre-filled with the current value. `persist` writes the change through to
    the project's `config.yaml` so it survives the session, which is the whole
    difference between a settings screen and a set of slash commands.
    """

    key: str
    label: str
    kind: str
    choices: tuple = ()
    hint: str = ""
    persist: bool = True


# Order is deliberate: what a session is (models, autonomy), what it costs,
# what it verifies, then what it is allowed to touch. Every field here is read
# fresh by the engine each turn, so every one of them takes effect next turn.
SETTINGS: tuple[_Setting, ...] = (
    _Setting("architect_model", "architect model", "model", hint="plans and replans"),
    _Setting("builder_model", "builder model", "model", hint="one task per turn"),
    _Setting(
        "approval_mode",
        "autonomy",
        "choice",
        ("manual", "auto"),
        "auto approves a turn whose tests pass",
    ),
    _Setting(
        "effort",
        "effort",
        "choice",
        ("low", "medium", "high"),
        "output cap; high adds extended thinking",
    ),
    _Setting(
        "context_depth",
        "context depth",
        "choice",
        ("0", "1", "2", "3", "4", "5"),
        "recent turn records sent with each prompt",
    ),
    _Setting("budget_limit", "budget (USD)", "float", hint="the run stops when spent"),
    _Setting("alert_threshold", "alert at (USD)", "float", hint="warn once past this"),
    _Setting(
        "max_retries",
        "max retries",
        "int",
        hint="failures before the architect replans",
    ),
    _Setting(
        "max_output_tokens",
        "output cap",
        "int_or_blank",
        hint="blank = the effort preset decides",
    ),
    _Setting(
        "test_command", "test command", "text", hint="runs after a turn writes files"
    ),
    _Setting("test_timeout", "test timeout (s)", "int"),
    _Setting(
        "test_required",
        "tests must pass",
        "bool",
        hint="on = a failing suite fails the turn",
    ),
    _Setting(
        "sandbox",
        "dry run",
        "bool",
        hint="on = propose file changes, write nothing",
        persist=False,
    ),
    _Setting(
        "bash_sandbox",
        "shell confinement",
        "choice",
        ("auto", "require", "off"),
        "kernel sandbox — require fails closed",
    ),
    _Setting(
        "bash_network",
        "shell network",
        "bool",
        hint="on lets confined commands reach the network",
    ),
    _Setting(
        "bash_allow",
        "shell allowlist",
        "commands",
        hint="blank = built-in default · 'off' = no shell at all",
    ),
    _Setting(
        "whitelist",
        "write whitelist",
        "paths",
        hint="blank = anywhere inside the project",
    ),
    _Setting("max_file_bytes", "max file bytes", "int"),
)

# Changing these changes what the builder is allowed to do to the machine, so
# they are marked in the list and every change is written to the audit log.
_SECURITY_KEYS = frozenset(
    {"sandbox", "bash_sandbox", "bash_network", "bash_allow", "whitelist"}
)

SETTINGS_HINT = (
    "  [dim]↑/↓ move  ·  Enter or click changes  ·  ←/→ cycles  ·  "
    "Escape closes[/dim]"
)


def _model_choices(cfg) -> tuple:
    """Model IDs valid for the session's provider, or () if unknown."""
    try:
        from ..providers.router import PROVIDER_MODELS, _resolve_provider

        provider = _resolve_provider(None)
        allowed = PROVIDER_MODELS.get(provider, {}).get("all") or ()
        return tuple(allowed)
    except Exception:
        return ()


def format_setting(cfg, setting: _Setting) -> str:
    """Render one setting's current value for the list."""
    value = getattr(cfg, setting.key, None)
    if setting.kind == "bool":
        return "on" if value else "off"
    if setting.kind == "int_or_blank":
        return "—  (effort preset)" if value in (None, "") else str(value)
    if setting.kind in ("commands", "paths"):
        if value is None:
            return "—  (built-in default)"
        if not value:
            return "off  (no shell)" if setting.kind == "commands" else "—  (anywhere)"
        return ", ".join(str(v) for v in value)
    if setting.kind == "float":
        try:
            return f"{float(value):.2f}"
        except (TypeError, ValueError):
            return str(value)
    if value in (None, ""):
        return "—"
    return str(value)


def coerce_setting(setting: _Setting, raw: str):
    """Parse typed text into the value the config expects.

    Returns (value, None) or (None, error message). Rejecting here rather than
    at the next turn matters: a bad `budget_limit` typed into the UI would
    otherwise surface as a crash inside the orchestrator thread, where the
    only symptom the user sees is the run stopping.
    """
    raw = raw.strip()
    if setting.kind == "int_or_blank":
        if not raw or raw in ("-", "—"):
            return None, None
        try:
            n = int(raw)
        except ValueError:
            return None, f"{setting.label}: expected a whole number or blank"
        if n <= 0:
            return None, f"{setting.label}: must be greater than 0"
        return n, None
    if setting.kind == "int":
        try:
            n = int(raw)
        except ValueError:
            return None, f"{setting.label}: expected a whole number"
        if n < 0:
            return None, f"{setting.label}: must not be negative"
        return n, None
    if setting.kind == "float":
        try:
            f = float(raw)
        except ValueError:
            return None, f"{setting.label}: expected a number"
        if f < 0:
            return None, f"{setting.label}: must not be negative"
        if setting.key == "budget_limit" and f == 0:
            # A zero budget stops the run before its first model call.
            return None, f"{setting.label}: must be greater than 0"
        return f, None
    if setting.kind == "commands":
        # Blank means "take the built-in allowlist" and `off` means "no shell
        # at all" — the same None/[] distinction run_bash enforces, spelled in
        # words because an empty text box cannot express two different things.
        if not raw:
            return None, None
        if raw.lower() in ("off", "none", "no shell"):
            return [], None
        return [part.strip() for part in raw.split(",") if part.strip()], None
    if setting.kind == "paths":
        if not raw:
            return [], None
        return [part.strip() for part in raw.split(",") if part.strip()], None
    return raw, None


def _yaml_value(setting: _Setting, value) -> str:
    """Render a value as the scalar to write into config.yaml.

    Text and lists are written as JSON, which YAML reads as a double-quoted
    scalar or a flow sequence. Wrapping them in bare double quotes instead
    left `"` and `\\` unescaped, so a test command such as
    `pytest -k "not slow"` wrote a file `load_config` could not parse, and the
    next launch crashed before the UI came up.
    """
    if setting.kind == "bool":
        return "true" if value else "false"
    if value is None:
        return "null"
    if setting.kind in ("commands", "paths"):
        return json.dumps([str(v) for v in value], ensure_ascii=False)
    if setting.kind in ("int", "int_or_blank"):
        return str(int(value))
    if setting.kind == "float":
        return f"{float(value):.2f}"
    if setting.kind == "choice" and setting.key == "context_depth":
        return str(int(value))
    return json.dumps(str(value), ensure_ascii=False)


def persist_setting(cfg, setting: _Setting, value) -> Optional[str]:
    """Write one setting through to the project's config.yaml.

    Returns None on success, or a short reason when the write failed. The
    caller reports it: the live session has already changed either way, but
    a change that silently fails to persist comes back as the old value on
    the next launch, which reads as the setting not having worked.
    """
    if not setting.persist:
        return None
    root = getattr(cfg, "root", None)
    if root is None:
        return "no project root to write config.yaml into"
    try:
        from ..cli import _persist_config

        if setting.kind == "model":
            _persist_config(
                root,
                architect_model=cfg.architect_model,
                builder_model=cfg.builder_model,
            )
        else:
            _persist_config(root, **{setting.key: _yaml_value(setting, value)})
    except Exception as exc:  # noqa: BLE001 — reported to the user, not raised
        return f"{type(exc).__name__}: {exc}"
    return None


def _setting(key: str) -> _Setting:
    for setting in SETTINGS:
        if setting.key == key:
            return setting
    raise KeyError(key)


def budget_warning(cfg) -> Optional[str]:
    """Explain a budget/alert pair that cannot work as intended, or None."""
    try:
        budget = float(getattr(cfg, "budget_limit", 0.0))
        alert = float(getattr(cfg, "alert_threshold", 0.0))
    except (TypeError, ValueError):
        return None
    if alert >= budget:
        return (
            f"alert (${alert:.2f}) is not below the budget (${budget:.2f}), "
            "so the run will stop before it ever warns"
        )
    return None


class SettingsScreen(ModalScreen):
    """Every setting the running session reads, editable with keys or mouse.

    The engine re-reads `self.config` at the top of every turn, so a change
    made here lands on the next turn with no plumbing — which is why the whole
    config can be exposed rather than the four values that happened to have
    slash commands.
    """

    def __init__(self, cfg) -> None:
        super().__init__()
        self._cfg = cfg
        self._editing: Optional[_Setting] = None
        # A warning about the row just changed (not saved, budget below the
        # alert). Rebuilding the list re-highlights the row, and the hint
        # handler would otherwise paint over the warning a moment later.
        self._notice: Optional[tuple] = None

    def compose(self) -> ComposeResult:
        with Vertical(id="settings-box"):
            yield Static(
                "  [bold]Settings[/bold]  [dim]— every change applies from the "
                "next turn[/dim]",
                id="settings-title",
                markup=True,
            )
            yield OptionList(id="settings-list")
            yield Static("", id="settings-status", markup=True)
            yield Input(id="settings-edit", select_on_focus=False)
            yield Static(SETTINGS_HINT, id="settings-hint", markup=True)

    def on_mount(self) -> None:
        self.query_one("#settings-edit", Input).display = False
        # Start on the first row rather than on nothing: an unhighlighted list
        # shows no cursor and no hint line, which reads as "not interactive".
        self._rebuild(keep=0)
        self.query_one("#settings-list", OptionList).focus()

    # -- rendering -------------------------------------------------------

    def _rebuild(self, keep: Optional[int] = None) -> None:
        option_list = self.query_one("#settings-list", OptionList)
        index = keep if keep is not None else option_list.highlighted
        option_list.clear_options()
        for setting in SETTINGS:
            option_list.add_option(self._row(setting))
        if index is not None and 0 <= index < len(SETTINGS):
            option_list.highlighted = index
        self._show_hint()

    def _row(self, setting: _Setting) -> str:
        value = escape(format_setting(self._cfg, setting))
        mark = "[yellow]![/yellow]" if setting.key in _SECURITY_KEYS else " "
        cyclable = setting.kind in ("choice", "model", "bool")
        arrow = "[dim]▸[/dim]" if cyclable else "[dim]·[/dim]"
        return f" {mark} [dim]{setting.label:<18}[/dim]{arrow} {value}"

    def _show_hint(self) -> None:
        setting = self._current()
        status = self.query_one("#settings-status", Static)
        if setting is None:
            status.update("")
            return
        if self._notice is not None:
            if self._notice[0] == setting.key:
                status.update(self._notice[1])
                return
            self._notice = None
        extra = ""
        if setting.key in _SECURITY_KEYS:
            extra = "  [yellow]— changes what the builder may do[/yellow]"
        status.update(f"  [dim]{escape(setting.hint)}[/dim]{extra}")

    def _current(self) -> Optional[_Setting]:
        index = self.query_one("#settings-list", OptionList).highlighted
        if index is None or not 0 <= index < len(SETTINGS):
            return None
        return SETTINGS[index]

    # -- editing ---------------------------------------------------------

    def _choices_for(self, setting: _Setting) -> tuple:
        if setting.kind == "bool":
            return (False, True)
        if setting.kind == "model":
            return _model_choices(self._cfg)
        return setting.choices

    def _cycle(self, setting: _Setting, step: int) -> None:
        choices = self._choices_for(setting)
        if not choices:
            self._report(f"[yellow]no choices known for {setting.label}[/yellow]")
            return
        current = getattr(self._cfg, setting.key, None)
        if setting.kind == "choice":
            current = str(current)
        try:
            index = choices.index(current)
        except ValueError:
            index = -1
        value = choices[(index + step) % len(choices)]
        if setting.kind == "choice" and setting.key == "context_depth":
            value = int(value)
        self._apply(setting, value)

    def _open_editor(self, setting: _Setting) -> None:
        editor = self.query_one("#settings-edit", Input)
        raw = format_setting(self._cfg, setting)
        # The rendered placeholder text ("—  (anywhere)") is a label, not a
        # value; editing should start from what is actually set.
        if raw.startswith("—") or raw.startswith("off "):
            raw = ""
        self._editing = setting
        editor.display = True
        editor.placeholder = setting.hint or setting.label
        editor.value = raw
        editor.focus()
        editor.action_end()
        self.query_one("#settings-hint", Static).update(
            "  [dim]Enter applies  ·  Escape cancels[/dim]"
        )

    def _close_editor(self) -> None:
        editor = self.query_one("#settings-edit", Input)
        editor.value = ""
        editor.display = False
        self._editing = None
        self.query_one("#settings-hint", Static).update(SETTINGS_HINT)
        self.query_one("#settings-list", OptionList).focus()

    def _apply(self, setting: _Setting, value) -> None:
        setattr(self._cfg, setting.key, value)
        shown = format_setting(self._cfg, setting)
        app = self.app
        if isinstance(app, AimandshootApp):
            app.note_config_change(setting, shown)
        self._rebuild()
        if setting.persist:
            self._persist(setting, value)
        if setting.key in ("budget_limit", "alert_threshold"):
            warning = budget_warning(self._cfg)
            if warning:
                self._notify(setting, f"[yellow]⚠ {escape(warning)}[/yellow]")

    def _persist(self, setting: _Setting, value) -> None:
        """Write the change through to the project's config.yaml.

        A session that cannot write its config is still a session whose
        setting changed, so the edit stands — but the failure is shown,
        because otherwise the old value comes back on the next launch with
        nothing to say why.
        """
        error = persist_setting(self._cfg, setting, value)
        if error:
            self._notify(
                setting,
                f"[yellow]⚠ applied for this session, but not saved to "
                f"config.yaml — {escape(error)}[/yellow]",
            )

    def _report(self, markup: str) -> None:
        self.query_one("#settings-status", Static).update(f"  {markup}")

    def _notify(self, setting: _Setting, markup: str) -> None:
        """Show a warning that stays while its row is highlighted."""
        self._notice = (setting.key, f"  {markup}")
        self._report(markup)

    # -- events ----------------------------------------------------------

    def on_option_list_option_highlighted(self, event) -> None:
        self._show_hint()

    def on_option_list_option_selected(self, event) -> None:
        setting = SETTINGS[event.option_index]
        if setting.kind in ("choice", "model", "bool"):
            self._cycle(setting, 1)
        else:
            self._open_editor(setting)
        event.stop()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if self._editing is None:
            return
        setting = self._editing
        value, error = coerce_setting(setting, event.value)
        if error:
            self._report(f"[red]✖ {escape(error)}[/red]")
            return
        self._close_editor()
        self._apply(setting, value)
        event.stop()

    def on_key(self, event: events.Key) -> None:
        if self._editing is not None:
            if event.key == "escape":
                self._close_editor()
                event.stop()
            return
        if event.key == "escape":
            self.dismiss()
            event.stop()
            return
        if event.key in ("left", "right"):
            setting = self._current()
            if setting is not None and setting.kind in ("choice", "model", "bool"):
                self._cycle(setting, -1 if event.key == "left" else 1)
            event.stop()


# ---------------------------------------------------------------------------
# Transcript — a RichLog you can copy out of
# ---------------------------------------------------------------------------


class Transcript(RichLog):
    """The session scrollback, with text selection.

    Textual selects text by asking the widget under the mouse for the text
    under the selection; the base `Widget` implementation only works for
    widgets that render to a `Content`, and `RichLog` renders line strips
    instead — so out of the box the one widget holding every error message
    the run produced is the one widget you cannot copy from. The strips
    already carry their plain text; this hands it over.
    """

    def get_selection(self, selection):
        text = "\n".join(strip.text for strip in self.lines)
        return selection.extract(text), "\n"

    def selection_updated(self, selection) -> None:
        self.refresh()


# ---------------------------------------------------------------------------
# Prompt input — on screen only when something wants a line of text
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
            log = app.query_one("#transcript", Transcript)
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

    /* Two content rows plus the border. The bars never wrap: a wrapped line
       would push the band's own content out of its fixed height, so a narrow
       terminal truncates instead.

       Status and config share this row. The split is 3:2 rather than even
       because status carries the longer line — tokens, two costs, the budget
       bar and the remainder — while config is two short pairs and four
       one-word settings. */
    #top-row {
        height: 4;
    }

    #status-bar {
        width: 3fr;
        height: 100%;
        border: solid #444444;
        border-title-color: #888888;
        padding: 0 1;
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }

    #transcript {
        height: 1fr;
        border: solid #444444;
        border-title-color: #888888;
        padding: 0 1;
        overflow-x: hidden;
    }

    #plan-band {
        height: 9;
        border: solid #444444;
        border-title-color: #888888;
        padding: 0 1;
        overflow-y: auto;
        overflow-x: hidden;
    }

    #config-bar {
        width: 2fr;
        height: 100%;
        border: solid #444444;
        border-title-color: #888888;
        padding: 0 1;
        text-wrap: nowrap;
        text-overflow: ellipsis;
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

    #command-palette {
        display: none;
        height: 10;
        width: 60;
        border: solid #666666;
        layer: overlay;
        offset-y: -5;
        dock: bottom;
    }

    PagerScreen, SettingsScreen {
        align: center middle;
        background: transparent;
    }

    /* The overlays take the whole screen rather than floating as a dimmed
       card: a modal is the one place that must occlude what is under it,
       and full-bleed keeps it from needing a tinted backdrop to do so. */
    #pager-box, #settings-box {
        width: 100%;
        height: 100%;
        background: $background;
        border: solid #666666;
    }

    #pager-title, #settings-title {
        height: 1;
    }

    #pager-scroll {
        height: 1fr;
        padding: 0 1;
    }

    #pager-hint, #settings-hint {
        height: 1;
        color: #aaaaaa;
    }

    #settings-list {
        height: 1fr;
        border: none;
        padding: 0 1;
    }

    /* The theme's block cursor is drawn against $surface, which this app
       does not paint — the row under the cursor has to be visible on the
       terminal's own background, and the hover row has to say that clicking
       is a thing you can do here. */
    #settings-list > .option-list--option-highlighted {
        background: #2d3b2d;
        color: #ffffff;
        text-style: bold;
    }

    #settings-list > .option-list--option-hover {
        background: #26302f;
    }

    #settings-status {
        height: 1;
    }

    #settings-edit {
        height: 3;
        border: solid #6a9955;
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
        # A decision typed while a turn is still running (/pause, /rollback).
        # It used to go through _decide, which only means something while the
        # orchestrator is parked in wait_for_decision — so mid-turn it was
        # overwritten the moment the gate opened, and lost without a word.
        # Now it waits here and answers the next gate itself.
        self._queued_decision: Optional[str] = None
        self._queue_lock = threading.Lock()
        self._plan_store = None  # injected by orchestrator via set_store()
        self._turn_summary = None  # injected by approvals via set_turn_data()
        self._session_config = None  # injected via set_session_config()
        self._dashboard = None  # injected via set_dashboard()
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
        self._status_markup: str = "  [dim]status[/dim]  idle"
        self._plan_markup: str = "  [dim]No plan loaded yet.[/dim]"
        self._palette_matches: list = []  # commands currently shown in the palette
        self._commands = [
            ("/do ", "Execute mode — inject as next task"),
            ("/constraint ", "Standing rule — applies to every turn"),
            ("/plan ", "Discuss mode — sends to the architect"),
            ("/skip", "Skip current task"),
            ("/rollback", "Undo a turn (pending, running, or last approved)"),
            ("/pause", "Pause session"),
            ("/settings", "Open the settings screen"),
            ("/model ", "Switch model: architect|builder <id>"),
            ("/effort ", "Set effort: low|medium|high"),
            ("/auto ", "Autonomy: on|off"),
            ("/context ", "Context depth: 0-5 recent turns"),
            ("/help", "Show available commands"),
        ]

    def compose(self) -> ComposeResult:
        with Horizontal(id="top-row"):
            yield Static(self._status_markup, id="status-bar", markup=True)
            yield Static("", id="config-bar", markup=True)
        yield Transcript(id="transcript", markup=True, wrap=True)
        yield Static(self._plan_markup, id="plan-band", markup=True)
        yield Static(MENU_WAITING, id="menu-bar", markup=True)
        yield PromptInput(placeholder=PROMPT_PLACEHOLDER, id="prompt-input")
        yield OptionList(id="command-palette")

    def on_mount(self) -> None:
        global _app_instance
        _app_instance = self
        self.query_one("#status-bar", Static).border_title = "status"
        self.query_one("#transcript", Transcript).border_title = "session"
        self.query_one("#plan-band", Static).border_title = "plan"
        # The affordance rides in the border title, not in the content: the
        # band is two lines wide and the settings line is the one that
        # overflows first, so "[c] settings" — the whole reason the band is
        # worth clicking — was the first thing to be ellipsised away. Border
        # titles are markup, hence the escaped bracket.
        self.query_one("#config-bar", Static).border_title = (
            "config  [cyan]\\[c][/cyan] settings"
        )
        self.query_one("#prompt-input", PromptInput).display = False
        self._render_config()
        # 1s heartbeat keeps the busy indicator's elapsed time ticking.
        self.set_interval(1.0, self._refresh_menu)
        self._refresh_menu()

    # ------------------------------------------------------------------
    # Injection (store / session config / dashboard)
    # ------------------------------------------------------------------

    def _base(self):
        """The workspace screen.

        `App.query_one` searches the *current* screen, which is the settings
        or pager overlay whenever one is up — so anything that touches the
        workspace while a modal is open (a transcript write from the
        orchestrator thread, the 1s menu heartbeat, a settings change
        refreshing the config band) must ask for the base screen by name.
        """
        return self.screen_stack[0]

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
        """Attach the live OrchestratorConfig the settings screen edits."""
        self._session_config = config

    def set_dashboard(self, dashboard) -> None:
        """Attach the dashboard so a budget change reaches the status bar.

        The dashboard copies `budget_limit` at construction; without this the
        bar would keep measuring against the old ceiling while the engine
        enforced the new one.
        """
        self._dashboard = dashboard

    def _render_config(self) -> None:
        bar = self._base().query_one("#config-bar", Static)
        cfg = self._session_config
        if cfg is None:
            bar.update("  [dim]No session config attached.[/dim]")
            return
        # Two lines to match the band's height. Model ids are long and the
        # column is 2fr, so they get a line of their own and the short
        # per-turn knobs share the second.
        def row(*parts) -> str:
            return "   ".join(
                f"[dim]{label}[/dim] {escape(str(value))}" for label, value in parts
            )

        line1 = row(
            ("architect", getattr(cfg, "architect_model", "—")),
            ("builder", getattr(cfg, "builder_model", "—")),
        )
        line2 = row(
            ("autonomy", getattr(cfg, "approval_mode", "—")),
            ("effort", getattr(cfg, "effort", "—")),
            ("ctx", getattr(cfg, "context_depth", "—")),
            ("shell", getattr(cfg, "bash_sandbox", "—")),
        )
        bar.update(f"  {line1}\n  {line2}")

    def note_config_change(self, setting: _Setting, shown: str) -> None:
        """Record a settings change in the transcript, and in the audit log
        when it changes what the builder is allowed to do."""
        self.transcript(
            f"  [cyan]⚙ {escape(setting.label)} → {escape(shown)}[/cyan] "
            f"[dim](applies next turn)[/dim]"
        )
        self._render_config()
        if setting.key == "budget_limit" and self._dashboard is not None:
            try:
                self._dashboard.state.budget_limit = float(
                    getattr(self._session_config, "budget_limit", 0.0)
                )
                self._dashboard.update_status()
            except Exception:
                pass
        if setting.key in _SECURITY_KEYS:
            store = self._get_store()
            if store is not None:
                try:
                    store.append_audit(
                        "config_change", {"setting": setting.key, "value": shown}
                    )
                except Exception:
                    pass

    # ------------------------------------------------------------------
    # Thread-safe setters (called from orchestrator thread)
    # ------------------------------------------------------------------

    def set_plan(self, markup: str) -> None:
        self.call_from_thread(self._apply_plan, markup)

    def _apply_plan(self, markup: str) -> None:
        self._plan_markup = markup
        self._base().query_one("#plan-band", Static).update(markup)

    def set_status(self, markup: str) -> None:
        self.call_from_thread(self._apply_status, markup)

    def _apply_status(self, markup: str) -> None:
        self._status_markup = markup
        self._base().query_one("#status-bar", Static).update(markup)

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
        self._base().query_one("#transcript", Transcript).write(markup)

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
            bar = self._base().query_one("#menu-bar", Static)
        except Exception:
            return
        if self._mode == "confirm":
            bar.update(_CONFIRM_MENUS.get(self._confirm_kind, CONFIRM_ROLLBACK))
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
            queued = {
                "p": "  ·  [yellow]⏸ pause queued[/yellow]",
                "rollback_confirmed": "  ·  [yellow]↶ discard queued[/yellow]",
            }.get(self._queued_decision or "", "")
            bar.update(
                f"  [dim]⏳ working — {escape(self._busy_op)}  ({elapsed}s)[/dim]"
                f"{queued}  ·  "
                f"[dim][c] settings · \\[/] command · [?] help[/dim]"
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
        queued = self.take_queued_decision()
        if queued is not None:
            return queued
        self._decision = None
        self._event.clear()
        self._waiting = True
        self.call_from_thread(self._show_menu_state)
        self._event.wait()
        return self._decision or ""

    def queue_decision(self, decision: str) -> None:
        """Hold a decision typed mid-turn until the turn reaches its gate."""
        with self._queue_lock:
            self._queued_decision = decision

    def take_queued_decision(self) -> Optional[str]:
        """Claim the queued decision, announcing it. Orchestrator thread.

        approvals.request_approval calls this in auto mode too: an auto-mode
        turn never waits for a key, so without it a queued /pause would sit
        there while the run went on approving turns.
        """
        with self._queue_lock:
            decision, self._queued_decision = self._queued_decision, None
        if decision is not None:
            message = {
                "p": "  [magenta]⏸ pausing — as you asked during the turn; "
                "its changes are left unapproved[/magenta]",
                "rollback_confirmed": "  [red]↶ discarding this turn — as you "
                "asked during it[/red]",
            }.get(decision, f"  [dim]queued decision: {escape(decision)}[/dim]")
            try:
                self.call_from_thread(self._append_transcript, message)
                self.call_from_thread(self._refresh_menu)
            except Exception:
                pass
        return decision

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

    def _confirm_yes(self) -> None:
        kind = self._confirm_kind
        if kind == "rollback_queued":
            self._mode = "menu"
            if self._waiting:
                # The gate opened while the question was on screen.
                self._decide("rollback_confirmed")
                return
            self.queue_decision("rollback_confirmed")
            self.transcript(
                "  [yellow]↶ discard queued[/yellow] [dim]— this turn's changes "
                "are undone when it finishes[/dim]"
            )
            self._refresh_menu()
        elif kind == "rollback_last":
            self._mode = "menu"
            self._rollback_last_approved()
            self._refresh_menu()
        else:
            self._decide("rollback_confirmed")

    def _rollback_last_approved(self) -> None:
        """Undo the most recent approved turn. Only offered once the run has
        stopped, when nothing else is writing the plan store — the same state
        `aimandshoot rollback` runs in from the shell."""
        store = self._get_store()
        if store is None:
            self.transcript("  [red]✖ no plan store attached[/red]")
            return
        try:
            from ..state.snapshots import RollbackError, rollback_last

            result = rollback_last(store)
        except RollbackError as exc:
            self.transcript(f"  [red]✖ rollback: {escape(str(exc))}[/red]")
            return
        except Exception as exc:  # noqa: BLE001 — shown, not raised
            self.transcript(
                f"  [red]✖ rollback failed: {escape(type(exc).__name__)}: "
                f"{escape(str(exc))}[/red]"
            )
            return
        try:
            store.append_audit(
                "human_command",
                {"command": "/rollback", "target_turn": result.target_turn},
            )
        except Exception:
            pass
        self.transcript(
            f"  [red]↶ rolled back to turn {result.target_turn}[/red] "
            f"[dim]— {len(result.files_restored)} file(s) restored[/dim]"
        )

    def _toggle_plan_band(self) -> None:
        band = self._base().query_one("#plan-band", Static)
        band.display = not band.display

    def open_settings(self) -> None:
        """Open the settings screen, or say why it cannot open."""
        if self._session_config is None:
            self.transcript("  [red]✖ no session config attached[/red]")
            return
        self.push_screen(SettingsScreen(self._session_config))

    def on_click(self, event: events.Click) -> None:
        """A click on the config band opens the full settings screen.

        The band is a summary, and a summary you can see but not act on is
        exactly the thing that made the old panel feel like a label.
        """
        widget = getattr(event, "widget", None)
        if widget is not None and widget.id == "config-bar":
            self.open_settings()
            event.stop()

    # ------------------------------------------------------------------
    # Hotkey dispatch (prompt box closed, or focus elsewhere)
    # ------------------------------------------------------------------

    def _handle_hotkey(self, key: str, character: Optional[str] = None) -> bool:
        """Single-key actions. Returns True when the key was consumed."""
        if isinstance(self.screen, (PagerScreen, SettingsScreen)):
            return False

        if key == "question_mark" or character == "?":
            self._open_help()
            return True

        if self._mode == "confirm":
            if key == "y":
                self._confirm_yes()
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

        # Workspace keys work whether or not a decision is pending: reading
        # the plan and changing a setting are not answers to the question on
        # screen, and having to approve a turn first to reach them is how the
        # config panel ended up being read-only in practice.
        if self._input_mode == "closed":
            if key == "c":
                self.open_settings()
                return True
            if character == "P":
                self._toggle_plan_band()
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
        if isinstance(self.screen, (PagerScreen, SettingsScreen)):
            return
        if self.query_one("#prompt-input", PromptInput).has_focus:
            return  # PromptInput dispatches its own hotkeys
        if event.key in ("pageup", "pagedown"):
            log = self.query_one("#transcript", Transcript)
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
                    palette.add_option(f"{cmd:<12} [dim]{desc}[/dim]")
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

        if cmd == "/settings":
            self._close_prompt()
            self.open_settings()
            return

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
            if self._waiting:
                self._enter_confirm("rollback")
            elif self._ended:
                self._enter_confirm("rollback_last")
            else:
                self._enter_confirm("rollback_queued")

        elif cmd == "/pause":
            if self._waiting:
                self._decide("p")
            elif self._ended:
                self.transcript("  [dim]the run is already stopped[/dim]")
            else:
                self.queue_decision("p")
                self.transcript(
                    "  [magenta]⏸ pause queued[/magenta] [dim]— the run stops "
                    "when this turn finishes, before it is approved[/dim]"
                )
                self._refresh_menu()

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
            self._persist_slash("effort", value)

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
            self._persist_slash("approval_mode", cfg.approval_mode)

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
            self._persist_slash("context_depth", depth)

        self._render_config()

    def _persist_model_choice(self, cfg) -> None:
        """Write the switched models through to the project config.yaml."""
        self._persist_slash("architect_model", cfg.architect_model)

    def _persist_slash(self, key: str, value) -> None:
        """Persist a slash-command change the same way the settings screen
        does. They used to disagree: the screen saved effort, autonomy and
        context, `/effort`, `/auto` and `/context` did not, so the same change
        survived a restart or not depending on how it was typed."""
        cfg = self._session_config
        if cfg is None:
            return
        error = persist_setting(cfg, _setting(key), value)
        if error:
            self.transcript(
                f"  [yellow]⚠ applied for this session, but not saved to "
                f"config.yaml — {escape(error)}[/yellow]"
            )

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
