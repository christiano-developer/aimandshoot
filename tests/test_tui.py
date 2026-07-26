"""
test_tui.py — Headless Textual pilot tests for the workspace TUI.

Uses App.run_test() (Textual's built-in headless harness) driven with a
plain asyncio.run() wrapper so no pytest-asyncio dependency is needed.

Covers: two-pane composition, decision hotkeys through the always-active
prompt box, typing precedence, reject/confirm modes, steering notes and
slash commands, the transcript, the d/t/? modal pagers, and the busy menu.
"""

from __future__ import annotations

import asyncio

from textual.geometry import Offset
from textual.selection import Selection
from textual.widgets import Input, OptionList, RichLog

from aimandshoot.ui.approvals import TurnSummary, make_file_diff
from aimandshoot.ui.tui import (
    MENU_WAITING,
    SETTINGS,
    AimandshootApp,
    PagerScreen,
    SettingsScreen,
    Transcript,
    _render_diffs_markup,
    coerce_setting,
)


def run(coro):
    """Drive an async test body without pytest-asyncio."""
    return asyncio.run(coro)


def _make_summary(**overrides) -> TurnSummary:
    defaults = dict(
        turn=3,
        what_was_done="Added the widget module",
        next_task="Wire the widget into main",
        file_diffs=[
            make_file_diff("widget.py", "", "def widget():\n    return 1\n"),
            make_file_diff(
                "main.py", "print('hi')\n", "print('hi')\nprint('bye')\n"
            ),
        ],
        test_result="2 passed in 0.01s",
        tests_passed=True,
        plan_diff_text="",
    )
    defaults.update(overrides)
    return TurnSummary(**defaults)


async def _type(pilot, text: str) -> None:
    """Type `text` into the prompt box, opening it if it is closed.

    "/" is the opener now: the box is off screen until something wants text.
    Pilot needs key *names*, so punctuation is mapped here.
    """
    names = {"/": "slash", " ": "space", "-": "minus", ".": "full_stop"}
    for ch in text:
        await pilot.press(names.get(ch, ch))


class _Store:
    """Sentinel plan store recording note/command writes."""

    def __init__(self):
        self.notes = []
        self.cleared = False
        self.tasks = []
        self.human_tasks = []
        self.audits = []
        self.skipped = []

    def write_human_note(self, note):
        self.notes.append(note)

    def clear_human_note(self):
        self.cleared = True

    def write_current_task(self, task):
        self.tasks.append(task)

    def write_human_task(self, task):
        self.human_tasks.append(task)

    def read_session(self):
        return {"active_phase": 1}

    def read_current_task(self):
        return "the task\n"

    def clear_current_task(self):
        self.tasks.append("")

    def update_subplan_task_status(self, phase, task, status):
        self.skipped.append((phase, task, status))

    def append_audit(self, event, data):
        self.audits.append((event, data))


# ---------------------------------------------------------------------------
# Composition
# ---------------------------------------------------------------------------


def test_workspace_composes():
    async def inner():
        app = AimandshootApp()
        async with app.run_test():
            for panel_id in (
                "#status-bar",
                "#transcript",
                "#plan-band",
                "#config-bar",
                "#menu-bar",
                "#prompt-input",
            ):
                assert app.query_one(panel_id) is not None
            # The prompt box exists but is off screen: a decision point offers
            # options, not a text field.
            assert app.query_one("#prompt-input").display is False
            assert app.focused is None

    run(inner())


# ---------------------------------------------------------------------------
# Decision hotkeys through the prompt box
# ---------------------------------------------------------------------------


def test_approve_edit_pause_keys_set_decision():
    async def inner():
        for key in ("a", "e", "p"):
            app = AimandshootApp()
            async with app.run_test() as pilot:
                app._waiting = True
                await pilot.press(key)
                assert app._decision == key
                assert app._event.is_set()
                assert app._waiting is False

    run(inner())


def test_letters_are_decisions_while_the_box_is_closed():
    """No box on screen, so a letter can only mean a decision. It used to be
    ambiguous: the same keystroke was text or a decision depending on whether
    the always-active box happened to be empty."""

    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            app._waiting = True
            await pilot.press("x")           # not a decision key
            assert app._decision is None
            assert app.query_one("#prompt-input").display is False
            await pilot.press("a")
            assert app._decision == "a"

    run(inner())


def test_slash_opens_the_box():
    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            app._waiting = True
            await pilot.press("slash")
            prompt = app.query_one("#prompt-input")
            assert prompt.display is True
            assert prompt.value == "/"
            assert app._input_mode == "command"
            assert app._decision is None      # opening it decides nothing

    run(inner())


def test_escape_closes_the_box_and_leaves_the_decision_pending():
    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            app._waiting = True
            await pilot.press("slash")
            await pilot.press("escape")
            assert app.query_one("#prompt-input").display is False
            assert app._input_mode == "closed"
            assert app._waiting is True
            assert app._decision is None
            # …and the keys work again straight away.
            await pilot.press("a")
            assert app._decision == "a"

    run(inner())


def test_keys_ignored_when_not_waiting():
    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            app._waiting = False
            await pilot.press("a")
            assert app._decision is None
            assert not app._event.is_set()

    run(inner())


# ---------------------------------------------------------------------------
# Reject mode
# ---------------------------------------------------------------------------


def test_reject_flow_captures_note():
    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            app._waiting = True
            await pilot.press("r")
            assert app._input_mode == "reject"
            assert app.query_one("#prompt-input").display is True
            bar = str(app.query_one("#menu-bar").render())
            assert "why are you rejecting" in bar
            await pilot.press("b", "a", "d", "enter")
            assert app._decision == "reject:bad"
            assert app._event.is_set()
            # Box closes again once the decision is made.
            assert app._input_mode == "closed"
            assert app.query_one("#prompt-input").display is False

    run(inner())


def test_reject_escape_returns_to_menu_still_waiting():
    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            app._waiting = True
            await pilot.press("r")
            await pilot.press("h", "m")
            await pilot.press("escape")
            assert app._input_mode == "closed"
            assert app._waiting is True
            assert app.query_one("#prompt-input").value == ""
            bar = str(app.query_one("#menu-bar").render())
            assert "Approve" in bar

    run(inner())


# ---------------------------------------------------------------------------
# Replan — the box asks what to change
# ---------------------------------------------------------------------------


def test_replan_asks_for_a_reason():
    """A replan with no reason reaches the architect as 'the builder failed',
    which once replanned a run straight back onto the stack the human was
    trying to get rid of."""

    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            app._waiting = True
            await pilot.press("o")
            assert app._input_mode == "replan"
            bar = str(app.query_one("#menu-bar").render())
            assert "architect" in bar.lower()

            prompt = app.query_one("#prompt-input")
            prompt.value = "plain html/css/js, no build step"
            await pilot.press("enter")
            assert app._decision == "replan:plain html/css/js, no build step"
            assert app._event.is_set()

    run(inner())


def test_replan_with_no_reason_is_refused():
    """A reason is the whole point: without one the architect is told only
    that the builder failed, and rebuilds the plan it already had."""

    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            app._waiting = True
            await pilot.press("o")
            await pilot.press("enter")
            assert app._decision is None
            assert app._waiting is True
            assert app._input_mode == "replan"       # box stays open
            assert app.query_one("#prompt-input").display is True

    run(inner())


def test_reject_with_no_reason_is_refused():
    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            app._waiting = True
            await pilot.press("r")
            await pilot.press("enter")
            assert app._decision is None
            assert app._input_mode == "reject"

    run(inner())


def test_replan_reason_can_be_cancelled():
    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            app._waiting = True
            await pilot.press("o")
            await pilot.press("escape")
            assert app._input_mode == "closed"
            assert app._waiting is True
            assert app._decision is None

    run(inner())


def test_typing_in_replan_mode_does_not_fire_hotkeys():
    """The reason is prose — 'a' in the middle of it must not approve."""

    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            app._waiting = True
            await pilot.press("o")
            await pilot.press("a")
            assert app._decision is None
            assert app.query_one("#prompt-input").value == "a"

    run(inner())


# ---------------------------------------------------------------------------
# Steering notes + slash commands
# ---------------------------------------------------------------------------


def test_steering_note_saved_via_prompt():
    """Plain text in the command box is still a steering note — the box just
    has to be opened first."""

    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            store = _Store()
            app.set_store(store)
            await pilot.press("slash")
            prompt = app.query_one("#prompt-input")
            prompt.value = "use plain css"
            await pilot.press("enter")
            assert store.notes == ["use plain css"]
            # …and the box closes behind it.
            assert prompt.display is False
            assert prompt.value == ""

    run(inner())


def test_escape_clears_draft_without_clearing_store():
    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            store = _Store()
            app.set_store(store)
            await pilot.press("h", "i")
            await pilot.press("escape")
            assert app.query_one("#prompt-input").value == ""  # draft discarded
            assert store.cleared is False  # saved note untouched

    run(inner())


def test_slash_do_queues_the_task_without_touching_current_task():
    """/do writes the pending-task file, never current_task.md.

    Both are written by different threads; `_finalise_turn` rewrites the
    current task at the end of every turn, so a /do that wrote there directly
    was destroyed whenever it arrived mid-turn.
    """

    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            store = _Store()
            app.set_store(store)
            await _type(pilot, "/do fix")
            await pilot.press("enter")
            assert store.human_tasks == ["fix"]
            assert store.tasks == []
            assert ("human_command", {"command": "/do", "args": "fix"}) in store.audits

    run(inner())


def test_bare_command_keeps_its_text_for_the_argument():
    """The palette completes on Enter, so a second Enter submits the command
    with no argument. Keep the text — the user only has to finish the line."""

    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            store = _Store()
            app.set_store(store)
            await _type(pilot, "/do ")
            await pilot.press("enter")
            assert store.human_tasks == []
            assert app.query_one("#prompt-input").value == "/do "

    run(inner())


def test_slash_pause_resolves_decision():
    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            store = _Store()
            app.set_store(store)
            app._waiting = True
            await _type(pilot, "/pause")
            await pilot.press("enter")
            assert app._decision == "p"
            assert app._event.is_set()

    run(inner())


def test_command_palette_shows_on_slash():
    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            await pilot.press("slash")
            palette = app.query_one("#command-palette")
            assert palette.display

    run(inner())


def test_palette_completion_uses_filtered_matches():
    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            # "/cons" filters to /constraint only; completing must not pick /do
            # (index 0 of the full list) — the filtered list is what shows.
            await _type(pilot, "/cons")
            palette = app.query_one("#command-palette")
            assert palette.display
            palette.highlighted = 0
            await pilot.press("enter")
            # Trailing space: the command takes an argument, so completing it
            # leaves the cursor ready for one rather than running it.
            assert app.query_one("#prompt-input").value == "/constraint "

    run(inner())


def test_palette_enter_runs_an_argumentless_command():
    """/skip needs no argument, so one Enter runs it. Completing and demanding
    a second Enter is what produced '✖ /do requires a task description'."""

    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            store = _Store()
            app.set_store(store)
            await pilot.press("slash", "s")
            palette = app.query_one("#command-palette")
            assert palette.display
            palette.highlighted = 0
            await pilot.press("enter")
            assert store.skipped == [(1, "the task", "complete")]
            assert app.query_one("#prompt-input").value == ""

    run(inner())


# ---------------------------------------------------------------------------
# Transcript
# ---------------------------------------------------------------------------


def test_transcript_receives_summary_events():
    async def inner():
        app = AimandshootApp()
        async with app.run_test():
            log = app.query_one("#transcript", RichLog)
            before = len(log.lines)
            app.set_summary("  [bold]TURN 1[/bold]\n  did things")
            app.transcript("  [dim]note[/dim]")
            assert len(log.lines) > before

    run(inner())


# ---------------------------------------------------------------------------
# Modal pagers (d / t / ?)
# ---------------------------------------------------------------------------


def test_diff_pager_opens_and_closes():
    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            app.set_turn_data(_make_summary())
            app._waiting = True
            await pilot.press("d")
            assert isinstance(app.screen, PagerScreen)
            # Decision keys must not leak through the modal
            await pilot.press("a")
            assert app._decision is None
            await pilot.press("escape")
            assert not isinstance(app.screen, PagerScreen)
            # Still waiting — decision keys work again
            await pilot.press("a")
            assert app._decision == "a"

    run(inner())


def test_test_output_pager_opens():
    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            app.set_turn_data(_make_summary())
            app._waiting = True
            await pilot.press("t")
            assert isinstance(app.screen, PagerScreen)
            body = str(app.screen.query_one("#pager-body").render())
            assert "2 passed" in body

    run(inner())


def test_help_pager_available_while_busy():
    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            app._waiting = False  # agent working — help must still open
            await pilot.press("question_mark")
            assert isinstance(app.screen, PagerScreen)
            await pilot.press("q")  # q also closes
            assert not isinstance(app.screen, PagerScreen)

    run(inner())


# ---------------------------------------------------------------------------
# Busy-state menu bar + state/config panels
# ---------------------------------------------------------------------------


def test_menu_bar_shows_busy_then_menu():
    async def inner():
        app = AimandshootApp()
        async with app.run_test():
            app._waiting = False
            app._apply_busy("calling builder")
            bar = str(app.query_one("#menu-bar").render())
            assert "working" in bar and "calling builder" in bar
            # Decision pending → bright menu restored
            app._waiting = True
            app._show_menu_state()
            bar = str(app.query_one("#menu-bar").render())
            assert "Approve" in bar and "Diff" in bar

    run(inner())


def test_menu_waiting_lists_keys():
    assert "[d]" in MENU_WAITING and "[t]" in MENU_WAITING and "[e]" in MENU_WAITING
    assert "[s]" not in MENU_WAITING  # sandbox key removed
    # Both forms of approval are offered up front — the note is a decision the
    # human makes at the diff, not something to remember a key for.
    assert "[a]" in MENU_WAITING and "[A]" in MENU_WAITING


def test_status_and_plan_are_separate_bands():
    async def inner():
        app = AimandshootApp()
        async with app.run_test():
            app._apply_status("  status running")
            app._apply_plan("  Phase 1: setup")
            assert "running" in str(app.query_one("#status-bar").render())
            assert "Phase 1" in str(app.query_one("#plan-band").render())

    run(inner())


def test_bands_stack_vertically_across_the_full_width():
    """The layout is horizontal bands, not a left/right split: the content
    bands are as wide as the screen and sit one above the other."""

    async def inner():
        app = AimandshootApp()
        async with app.run_test(size=(100, 40)):
            widths = set()
            tops = []
            for band_id in ("#top-row", "#transcript", "#plan-band"):
                region = app.query_one(band_id).region
                widths.add(region.width)
                tops.append(region.y)
            assert widths == {100}
            assert tops == sorted(tops)

    run(inner())


def test_status_and_config_share_the_top_row():
    """Two full-width bands would spend 7 rows of border and padding on ten
    short numbers and six short settings; side by side they cost 4."""

    async def inner():
        app = AimandshootApp()
        async with app.run_test(size=(100, 40)):
            status = app.query_one("#status-bar").region
            config = app.query_one("#config-bar").region
            transcript = app.query_one("#transcript").region

            assert status.y == config.y  # the same band
            assert status.height == config.height == 4
            assert status.right == config.x  # flush, no gap
            assert status.x + status.width + config.width == 100
            assert status.width > config.width  # 3fr / 2fr — status is longer
            assert transcript.y == status.y + status.height

    run(inner())


def test_config_bar_stays_within_its_two_content_rows():
    """The config summary is two lines because the band is two lines: a third
    would be pushed out of a fixed-height band and never seen."""

    async def inner():
        class Cfg:
            architect_model = "gemini-3.1-pro-preview"
            builder_model = "gemini-3.5-flash"
            approval_mode = "auto"
            effort = "medium"
            context_depth = 1
            bash_sandbox = "auto"

        app = AimandshootApp()
        app.set_session_config(Cfg())
        async with app.run_test(size=(100, 40)):
            bar = app.query_one("#config-bar")
            assert bar.styles.text_wrap == "nowrap"
            assert bar.styles.text_overflow == "ellipsis"
            assert str(bar.render()).count("\n") == 1

    run(inner())


def test_status_bar_is_two_lines_and_does_not_wrap():
    """A wrapped status line would push content out of the band's fixed
    height, so a narrow terminal must truncate instead."""

    async def inner():
        app = AimandshootApp()
        async with app.run_test(size=(60, 30)):
            bar = app.query_one("#status-bar")
            assert bar.styles.text_wrap == "nowrap"
            assert bar.styles.text_overflow == "ellipsis"
            assert bar.region.height == 4  # 2 content rows + the border

    run(inner())


def test_config_bar_summarises_the_session_config():
    async def inner():
        class Cfg:
            architect_model = "claude-opus-4-6"
            builder_model = "claude-sonnet-4-6"
            approval_mode = "manual"
            effort = "medium"
            context_depth = 1
            bash_sandbox = "auto"

        app = AimandshootApp()
        app.set_session_config(Cfg())
        async with app.run_test():
            widget = app.query_one("#config-bar")
            bar = str(widget.render())
            assert "claude-opus-4-6" in bar
            assert "manual" in bar
            # The band says how to change it — in the border title, where it
            # cannot be ellipsised away by a long model id.
            assert "settings" in str(widget.border_title)

    run(inner())


def test_plan_band_toggles_with_capital_p():
    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            band = app.query_one("#plan-band")
            assert band.display is True
            await pilot.press("P")
            assert band.display is False
            await pilot.press("P")
            assert band.display is True

    run(inner())


# ---------------------------------------------------------------------------
# Diff markup rendering
# ---------------------------------------------------------------------------


def test_render_diffs_markup_colorizes_and_escapes():
    diffs = [
        make_file_diff("a.py", 'x = "[red]"\n', 'x = "[blue]"\n'),
        make_file_diff("new.py", "", "print('n')\n"),
    ]
    markup = _render_diffs_markup(diffs)
    assert "a.py" in markup and "new.py" in markup
    assert "[green]" in markup and "[red]" in markup  # diff colors
    assert "modified" in markup and "new file" in markup
    # Markup-like sequences in code must be escaped, not parsed as tags
    assert r"\[red]" in markup and r"\[blue]" in markup


# ---------------------------------------------------------------------------
# Live session-config commands
# ---------------------------------------------------------------------------


class _Cfg:
    """Stand-in for OrchestratorConfig with the live-tunable fields.

    root must be a throwaway directory — the /model command persists the
    choice to <root>/config.yaml."""

    def __init__(self, root):
        self.root = root
        self.architect_model = "claude-opus-4-6"
        self.builder_model = "claude-sonnet-4-6"
        self.approval_mode = "manual"
        self.effort = "medium"
        self.context_depth = 1


async def _type_command(pilot, text):
    for ch in text:
        await pilot.press("space" if ch == " " else ch)
    await pilot.press("enter")


def test_effort_command_mutates_config(tmp_path):
    async def inner():
        app = AimandshootApp()
        cfg = _Cfg(tmp_path)
        app.set_session_config(cfg)
        async with app.run_test() as pilot:
            await _type_command(pilot, "/effort high")
            assert cfg.effort == "high"
            assert "high" in str(app.query_one("#config-bar").render())

    run(inner())


def test_effort_command_rejects_invalid(tmp_path):
    async def inner():
        app = AimandshootApp()
        cfg = _Cfg(tmp_path)
        app.set_session_config(cfg)
        async with app.run_test() as pilot:
            await _type_command(pilot, "/effort turbo")
            assert cfg.effort == "medium"  # unchanged

    run(inner())


def test_auto_command_toggles_approval_mode(tmp_path):
    async def inner():
        app = AimandshootApp()
        cfg = _Cfg(tmp_path)
        app.set_session_config(cfg)
        async with app.run_test() as pilot:
            await _type_command(pilot, "/auto on")
            assert cfg.approval_mode == "auto"
            await _type_command(pilot, "/auto off")
            assert cfg.approval_mode == "manual"

    run(inner())


def test_context_command_sets_depth_within_bounds(tmp_path):
    async def inner():
        app = AimandshootApp()
        cfg = _Cfg(tmp_path)
        app.set_session_config(cfg)
        async with app.run_test() as pilot:
            await _type_command(pilot, "/context 3")
            assert cfg.context_depth == 3
            await _type_command(pilot, "/context 9")
            assert cfg.context_depth == 3  # out of range → unchanged

    run(inner())


def test_model_command_validates_against_provider(monkeypatch, tmp_path):
    async def inner():
        monkeypatch.setenv("PROVIDER", "anthropic")
        app = AimandshootApp()
        cfg = _Cfg(tmp_path)
        app.set_session_config(cfg)
        async with app.run_test() as pilot:
            # A Gemini ID is invalid while the session provider is anthropic.
            await _type_command(pilot, "/model builder gemini-3.5-flash")
            assert cfg.builder_model == "claude-sonnet-4-6"
            await _type_command(pilot, "/model builder claude-opus-4-6")
            assert cfg.builder_model == "claude-opus-4-6"

    run(inner())


def test_config_command_without_config_reports_error():
    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            await _type_command(pilot, "/effort high")  # no config attached
            # must not crash; transcript carries the error
            log = app.query_one("#transcript", RichLog)
            assert len(log.lines) > 0

    run(inner())


# ---------------------------------------------------------------------------
# Visual style — flat, terminal-native
# ---------------------------------------------------------------------------


def test_no_opaque_background_fills():
    """The terminal's own background must show through: the only background
    declaration allowed on a panel is `transparent`, plus the modal overlays
    which have to occlude what is under them.

    Cursor and hover fills are exempt by selector, not by colour: a cursor is
    a fill by definition, and one drawn in `transparent` is not a cursor.
    """
    import re

    css = AimandshootApp.CSS
    offenders = set()
    found_any = False
    for block in re.finditer(r"([^{}]+)\{([^}]*)\}", css):
        selector, body = block.group(1).strip(), block.group(2)
        values = [v.strip() for v in re.findall(r"background:\s*([^;]+);", body)]
        found_any = found_any or bool(values)
        if "option-list--option" in selector:
            continue  # the cursor / hover row
        offenders |= set(values) - {"transparent", "$background"}
    assert found_any, "expected explicit background declarations"
    assert not offenders, f"opaque fills found: {offenders}"


def test_borders_are_square():
    import re

    styles = set(re.findall(r"border:\s*(\w+)", AimandshootApp.CSS))
    assert styles, "expected explicit border declarations"
    assert styles <= {"solid", "none"}, f"non-square borders: {styles}"


# ---------------------------------------------------------------------------
# Session end state — the run's reason must survive the run
# ---------------------------------------------------------------------------


def test_session_ended_keeps_app_alive_and_shows_reason():
    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            app._apply_ended("Run stopped — Authentication failed (401)")
            await pilot.pause()
            assert app._ended is True
            assert app.is_running  # did NOT exit
            log = app.query_one("#transcript", RichLog)
            text = "\n".join(
                seg.text for line in log.lines for seg in line._segments
            )
            assert "Authentication failed" in text
            assert "q exits" in text

    run(inner())


def test_do_on_a_finished_run_requests_a_restart(tmp_path):
    """A finished run used to be a dead end: /do wrote current_task.md and
    nothing was left reading it."""

    async def inner():
        from aimandshoot.state.plan_store import PlanStore

        store = PlanStore(tmp_path)
        store.initialise()

        app = AimandshootApp()
        async with app.run_test() as pilot:
            app.set_store(store)
            app._apply_ended("Session ended")
            await pilot.pause()

            app._handle_slash_command("/do redesign the UI", store)
            await pilot.pause()

            assert app._restart_requested is True
            assert app._ended is False  # back to a live run
            assert app._restart_event.is_set()
            # Queued, not current: the restarted loop promotes it.
            assert "redesign the UI" in store.read_human_task()
            assert store.read_current_task().strip() == ""

    run(inner())


def test_wait_for_restart_unblocks_on_exit():
    """The runner thread parks in wait_for_restart(); quitting must free it."""

    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            app._apply_ended("Session ended")
            await pilot.pause()
            await pilot.press("q")
            await pilot.pause()
            assert app.wait_for_restart() is False

    run(inner())


def test_q_exits_once_ended():
    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            app._apply_ended("Session ended")
            await pilot.pause()
            await pilot.press("q")
            await pilot.pause()
            assert not app.is_running

    run(inner())


def test_q_does_nothing_while_running():
    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            await pilot.press("q")
            await pilot.pause()
            # 'q' only means "quit" once the run has ended; while it is live
            # the key is simply ignored.
            assert app.is_running
            assert app.query_one("#prompt-input").display is False

    run(inner())


# ---------------------------------------------------------------------------
# The runner loop — a finished run can be continued
# ---------------------------------------------------------------------------


def test_runner_loop_restarts_on_do(tmp_path):
    """End to end over the real threading handshake: the loop finishes, /do
    wakes it, it runs again, and q lets the thread exit."""

    async def inner():
        import threading

        from aimandshoot.cli import run_orchestrator_loop
        from aimandshoot.engine.orchestrator import Orchestrator
        from aimandshoot.state.plan_store import PlanStore

        store = PlanStore(tmp_path)
        store.initialise()

        runs = []
        run_gate = threading.Event()

        class _NullDashboard:
            def print(self, *_args, **_kwargs):
                pass

        class FakeOrch:
            """Stands in for the engine, but promotes a queued task with the
            real `_promote_human_task` so the handshake is tested end to end."""

            def __init__(self):
                self.store = store
                self.dashboard = _NullDashboard()

            def run(self):
                Orchestrator._promote_human_task(self)
                runs.append(store.read_current_task())
                run_gate.set()

        orch = FakeOrch()
        app = AimandshootApp()
        async with app.run_test() as pilot:
            app.set_store(store)
            t = threading.Thread(
                target=run_orchestrator_loop, args=(orch, app), daemon=True
            )
            t.start()

            run_gate.wait(timeout=5)  # first run completed
            await pilot.pause()
            assert app._ended is True

            run_gate.clear()
            app._handle_slash_command("/do redesign the UI", store)
            assert run_gate.wait(timeout=5), "the loop never restarted"
            assert "redesign the UI" in runs[-1]
            assert len(runs) == 2

            await pilot.pause()
            await pilot.press("q")
            await pilot.pause()
            t.join(timeout=5)
            assert not t.is_alive(), "runner thread outlived the app"

    run(inner())


# ---------------------------------------------------------------------------
# Approve + note — steering at the moment the diff has just been read
# ---------------------------------------------------------------------------


def test_approve_with_note_captures_and_approves():
    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            app._waiting = True
            await pilot.press("A")
            assert app._input_mode == "approve_note"
            assert app.query_one("#prompt-input").display is True
            assert app._decision is None  # not approved until the note is sent

            app.query_one("#prompt-input").value = "keep the CSS in one file"
            await pilot.press("enter")
            assert app._decision == "approve:keep the CSS in one file"
            assert app._event.is_set()
            assert app._input_mode == "closed"

    run(inner())


def test_approve_with_an_empty_note_is_refused():
    """'Approve + note' with no note is just 'approve' — and `a` already does
    that without a detour through the box."""

    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            app._waiting = True
            await pilot.press("A")
            await pilot.press("enter")
            assert app._decision is None
            assert app._input_mode == "approve_note"

    run(inner())


def test_plain_a_approves_without_opening_the_box():
    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            app._waiting = True
            await pilot.press("a")
            assert app._decision == "a"
            assert app.query_one("#prompt-input").display is False

    run(inner())


def test_scrollbars_are_one_cell():
    """Textual's default is 2 cells, which reads as a widget toolkit's
    furniture rather than a terminal tool."""
    assert "scrollbar-size: 1 1;" in AimandshootApp.CSS


def test_scrollbars_are_hairlines_on_the_real_widgets():
    """The CSS rule is not the guarantee — a later rule, or a widget the
    selector misses, silently restores the 2-cell default."""

    async def inner():
        app = AimandshootApp()
        async with app.run_test(size=(100, 40)):
            for widget_id in ("#transcript", "#plan-band"):
                styles = app.query_one(widget_id).styles
                assert styles.scrollbar_size_vertical == 1
                assert styles.scrollbar_size_horizontal == 1

    run(inner())


def test_transcript_has_no_horizontal_scrollbar():
    """The transcript wraps, so a horizontal bar is furniture that costs a
    row of the thing it is decorating."""

    async def inner():
        app = AimandshootApp()
        async with app.run_test(size=(60, 30)) as pilot:
            log = app.query_one("#transcript", Transcript)
            log.write("x" * 500)
            await pilot.pause()
            assert log.styles.overflow_x == "hidden"
            assert log.show_horizontal_scrollbar is False

    run(inner())


# ---------------------------------------------------------------------------
# Selectable text
# ---------------------------------------------------------------------------


def test_transcript_text_can_be_extracted_for_copying():
    """Textual selects by asking the widget for the text under the selection.
    RichLog does not implement that, so without Transcript.get_selection the
    one widget holding every error message is the one you cannot copy from."""

    async def inner():
        app = AimandshootApp()
        async with app.run_test(size=(80, 24)) as pilot:
            log = app.query_one("#transcript", Transcript)
            log.write("  [red]Authentication failed (401)[/red]")
            await pilot.pause()
            selection = Selection(Offset(2, 0), Offset(23, 0))
            extracted = log.get_selection(selection)
            assert extracted is not None
            assert extracted[0] == "Authentication failed"

    run(inner())


def test_selected_transcript_text_reaches_the_clipboard_path():
    """The whole chain: the screen holds the selection, asks the widget for
    the text, and hands it to ctrl+c's copy action."""

    async def inner():
        app = AimandshootApp()
        async with app.run_test(size=(80, 24)) as pilot:
            log = app.query_one("#transcript", Transcript)
            log.write("  copy me please")
            await pilot.pause()
            app.screen.selections = {log: Selection(Offset(2, 0), Offset(14, 0))}
            assert app.screen.get_selected_text() == "copy me plea"

    run(inner())


def test_a_plain_richlog_could_not_be_copied_from():
    """Guards the reason Transcript exists: if a future refactor drops the
    subclass for a bare RichLog, selection silently returns nothing."""
    assert RichLog.get_selection is not Transcript.get_selection

    async def inner():
        app = AimandshootApp()
        async with app.run_test(size=(80, 24)) as pilot:
            plain = RichLog(markup=True, wrap=True)
            await app.mount(plain)
            plain.write("  copy me please")
            await pilot.pause()
            assert plain.get_selection(Selection(Offset(2, 0), Offset(14, 0))) is None

    run(inner())


# ---------------------------------------------------------------------------
# Settings screen
# ---------------------------------------------------------------------------


def _full_cfg(root):
    """A stand-in carrying every field the settings screen edits."""

    class Cfg:
        def __init__(self):
            self.root = root
            self.architect_model = "claude-opus-4-6"
            self.builder_model = "claude-sonnet-4-6"
            self.approval_mode = "manual"
            self.effort = "medium"
            self.context_depth = 1
            self.budget_limit = 10.0
            self.alert_threshold = 7.0
            self.max_retries = 3
            self.max_output_tokens = None
            self.test_command = "pytest -q"
            self.test_timeout = 120
            self.test_required = False
            self.sandbox = False
            self.bash_sandbox = "auto"
            self.bash_network = False
            self.bash_allow = None
            self.whitelist = []
            self.max_file_bytes = 1_000_000

    return Cfg()


async def _open_settings(app, pilot):
    await pilot.press("c")
    await pilot.pause()
    assert isinstance(app.screen, SettingsScreen)
    return app.screen


def _index_of(key: str) -> int:
    return [s.key for s in SETTINGS].index(key)


def test_settings_opens_with_c_and_lists_every_setting(tmp_path):
    async def inner():
        app = AimandshootApp()
        app.set_session_config(_full_cfg(tmp_path))
        async with app.run_test() as pilot:
            screen = await _open_settings(app, pilot)
            options = screen.query_one("#settings-list", OptionList)
            assert options.option_count == len(SETTINGS)
            assert len(SETTINGS) >= 15  # "all the configs", not the four with commands

    run(inner())


def test_every_setting_names_a_real_config_field(tmp_path):
    """`setattr` on a typo'd key succeeds and creates a junk attribute: the
    row would render, the change would look applied, and the engine would go
    on reading the field that actually exists."""
    from aimandshoot.engine.orchestrator import OrchestratorConfig

    cfg = OrchestratorConfig(root=tmp_path)
    missing = [s.key for s in SETTINGS if not hasattr(cfg, s.key)]
    assert not missing, f"settings with no config field: {missing}"


def test_settings_without_a_config_says_so_instead_of_opening():
    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            await pilot.press("c")
            await pilot.pause()
            assert not isinstance(app.screen, SettingsScreen)
            log = app.query_one("#transcript", Transcript)
            assert any("no session config" in s.text for s in log.lines)

    run(inner())


def test_enter_cycles_a_choice_and_mutates_the_live_config(tmp_path):
    async def inner():
        app = AimandshootApp()
        cfg = _full_cfg(tmp_path)
        app.set_session_config(cfg)
        async with app.run_test() as pilot:
            screen = await _open_settings(app, pilot)
            screen.query_one("#settings-list", OptionList).highlighted = _index_of(
                "approval_mode"
            )
            await pilot.press("enter")
            await pilot.pause()
            assert cfg.approval_mode == "auto"

    run(inner())


def test_arrow_keys_cycle_without_selecting(tmp_path):
    async def inner():
        app = AimandshootApp()
        cfg = _full_cfg(tmp_path)
        app.set_session_config(cfg)
        async with app.run_test() as pilot:
            screen = await _open_settings(app, pilot)
            screen.query_one("#settings-list", OptionList).highlighted = _index_of(
                "effort"
            )
            await pilot.press("right")
            await pilot.pause()
            assert cfg.effort == "high"
            await pilot.press("left")
            await pilot.pause()
            assert cfg.effort == "medium"

    run(inner())


def test_a_bool_setting_toggles(tmp_path):
    async def inner():
        app = AimandshootApp()
        cfg = _full_cfg(tmp_path)
        app.set_session_config(cfg)
        async with app.run_test() as pilot:
            screen = await _open_settings(app, pilot)
            screen.query_one("#settings-list", OptionList).highlighted = _index_of(
                "test_required"
            )
            await pilot.press("enter")
            await pilot.pause()
            assert cfg.test_required is True

    run(inner())


def test_a_text_setting_opens_an_editor_and_applies_it(tmp_path):
    async def inner():
        app = AimandshootApp()
        cfg = _full_cfg(tmp_path)
        app.set_session_config(cfg)
        async with app.run_test() as pilot:
            screen = await _open_settings(app, pilot)
            screen.query_one("#settings-list", OptionList).highlighted = _index_of(
                "test_command"
            )
            await pilot.press("enter")
            await pilot.pause()
            editor = screen.query_one("#settings-edit", Input)
            assert editor.display is True
            assert editor.value == "pytest -q"  # starts from what is set
            editor.value = "npm test"
            await pilot.press("enter")
            await pilot.pause()
            assert cfg.test_command == "npm test"
            assert editor.display is False

    run(inner())


def test_an_unparseable_number_is_refused_and_nothing_changes(tmp_path):
    """Rejecting here rather than at the next turn matters: a bad budget
    would otherwise surface as a crash inside the orchestrator thread."""

    async def inner():
        app = AimandshootApp()
        cfg = _full_cfg(tmp_path)
        app.set_session_config(cfg)
        async with app.run_test() as pilot:
            screen = await _open_settings(app, pilot)
            screen.query_one("#settings-list", OptionList).highlighted = _index_of(
                "budget_limit"
            )
            await pilot.press("enter")
            await pilot.pause()
            screen.query_one("#settings-edit", Input).value = "lots"
            await pilot.press("enter")
            await pilot.pause()
            assert cfg.budget_limit == 10.0
            status = str(screen.query_one("#settings-status").render())
            assert "expected a number" in status
            # still editing — the box stays open so the value can be fixed
            assert screen.query_one("#settings-edit", Input).display is True

    run(inner())


def test_shell_allowlist_distinguishes_blank_from_off(tmp_path):
    """`run_bash` reads None as "take the built-in default" and [] as "no
    shell at all"; an empty text box cannot express two different things."""
    blank, err = coerce_setting(SETTINGS[_index_of("bash_allow")], "")
    assert blank is None and err is None
    off, err = coerce_setting(SETTINGS[_index_of("bash_allow")], "off")
    assert off == [] and err is None
    listed, err = coerce_setting(SETTINGS[_index_of("bash_allow")], "npm test, pytest")
    assert listed == ["npm test", "pytest"] and err is None


def test_a_change_persists_to_the_project_config(tmp_path):
    """The difference between a settings screen and a set of slash commands
    is that the setting is still set next time."""

    async def inner():
        app = AimandshootApp()
        cfg = _full_cfg(tmp_path)
        app.set_session_config(cfg)
        async with app.run_test() as pilot:
            screen = await _open_settings(app, pilot)
            screen.query_one("#settings-list", OptionList).highlighted = _index_of(
                "effort"
            )
            await pilot.press("enter")
            await pilot.pause()
            written = (tmp_path / "config.yaml").read_text()
            assert 'effort: "high"' in written

    run(inner())


def test_persisted_settings_survive_a_reload(tmp_path):
    """Writing a value that YAML reads back as something else is the failure
    mode a settings screen invites: the row said `off`, the file said the
    string "false"."""
    from aimandshoot.cli import _persist_config
    from aimandshoot.ui.tui import _yaml_value

    cases = {
        "effort": "high",
        "test_required": True,
        "bash_network": False,
        "max_retries": 5,
        "budget_limit": 2.5,
        "test_command": "npm test",
        "bash_allow": ["npm test", "pytest"],
        "whitelist": [],
        "max_output_tokens": None,
    }
    for key, value in cases.items():
        setting = SETTINGS[_index_of(key)]
        _persist_config(tmp_path, **{key: _yaml_value(setting, value)})

    import yaml

    loaded = yaml.safe_load((tmp_path / "config.yaml").read_text())
    for key, value in cases.items():
        assert loaded[key] == value, f"{key}: {loaded[key]!r} != {value!r}"


def test_dry_run_is_not_persisted(tmp_path):
    """Dry run is a thing you switch on to look at a turn, not a property of
    the project — persisting it would silently disarm the next session."""

    async def inner():
        app = AimandshootApp()
        cfg = _full_cfg(tmp_path)
        app.set_session_config(cfg)
        async with app.run_test() as pilot:
            screen = await _open_settings(app, pilot)
            screen.query_one("#settings-list", OptionList).highlighted = _index_of(
                "sandbox"
            )
            await pilot.press("enter")
            await pilot.pause()
            assert cfg.sandbox is True
            assert not (tmp_path / "config.yaml").exists()

    run(inner())


def test_a_security_setting_change_is_audited(tmp_path):
    """The allowlist and the confinement mode are what stand between the
    builder and the machine; turning one off leaves a record."""

    async def inner():
        app = AimandshootApp()
        cfg = _full_cfg(tmp_path)
        app.set_session_config(cfg)
        store = _Store()
        app.set_store(store)
        async with app.run_test() as pilot:
            screen = await _open_settings(app, pilot)
            screen.query_one("#settings-list", OptionList).highlighted = _index_of(
                "bash_sandbox"
            )
            await pilot.press("enter")
            await pilot.pause()
            assert cfg.bash_sandbox == "require"
            assert ("config_change", {"setting": "bash_sandbox", "value": "require"}) in [
                (kind, payload) for kind, payload in store.audits
            ]

    run(inner())


def test_a_settings_change_still_reaches_the_transcript(tmp_path):
    """App.query_one searches the *current* screen, so a change made while
    the settings overlay is up must ask the workspace screen by name — or the
    confirmation is silently dropped."""

    async def inner():
        app = AimandshootApp()
        cfg = _full_cfg(tmp_path)
        app.set_session_config(cfg)
        async with app.run_test() as pilot:
            screen = await _open_settings(app, pilot)
            screen.query_one("#settings-list", OptionList).highlighted = _index_of(
                "effort"
            )
            await pilot.press("enter")
            await pilot.pause()
            log = app._base().query_one("#transcript", Transcript)
            assert any("effort" in s.text for s in log.lines)

    run(inner())


def test_clicking_the_config_band_opens_settings(tmp_path):
    """A summary you can see but not act on is what made the old panel feel
    like a label."""

    async def inner():
        app = AimandshootApp()
        app.set_session_config(_full_cfg(tmp_path))
        async with app.run_test(size=(100, 40)) as pilot:
            await pilot.click("#config-bar")
            await pilot.pause()
            assert isinstance(app.screen, SettingsScreen)

    run(inner())


def test_clicking_a_settings_row_changes_it(tmp_path):
    async def inner():
        app = AimandshootApp()
        cfg = _full_cfg(tmp_path)
        app.set_session_config(cfg)
        async with app.run_test(size=(100, 40)) as pilot:
            screen = await _open_settings(app, pilot)
            row = _index_of("approval_mode")
            await pilot.click(screen.query_one("#settings-list"), offset=(4, row))
            await pilot.pause()
            assert cfg.approval_mode == "auto"

    run(inner())


def test_escape_closes_settings(tmp_path):
    async def inner():
        app = AimandshootApp()
        app.set_session_config(_full_cfg(tmp_path))
        async with app.run_test() as pilot:
            await _open_settings(app, pilot)
            await pilot.press("escape")
            await pilot.pause()
            assert not isinstance(app.screen, SettingsScreen)

    run(inner())


def test_settings_reachable_while_a_decision_is_pending(tmp_path):
    """Reading the plan and changing a setting are not answers to the
    question on screen; having to approve a turn first is how the old config
    panel ended up read-only in practice."""

    async def inner():
        app = AimandshootApp()
        app.set_session_config(_full_cfg(tmp_path))
        async with app.run_test() as pilot:
            app._waiting = True
            await pilot.press("c")
            await pilot.pause()
            assert isinstance(app.screen, SettingsScreen)
            assert app._decision is None  # the decision is still pending

    run(inner())


def test_budget_change_updates_the_status_bar_budget(tmp_path):
    """The dashboard copies budget_limit at construction; without the
    injection the bar keeps measuring against the old ceiling."""

    async def inner():
        from aimandshoot.ui.dashboard import Dashboard

        app = AimandshootApp()
        cfg = _full_cfg(tmp_path)
        app.set_session_config(cfg)
        dashboard = Dashboard(budget_limit=10.0)
        app.set_dashboard(dashboard)
        async with app.run_test() as pilot:
            screen = await _open_settings(app, pilot)
            screen.query_one("#settings-list", OptionList).highlighted = _index_of(
                "budget_limit"
            )
            await pilot.press("enter")
            await pilot.pause()
            screen.query_one("#settings-edit", Input).value = "3"
            await pilot.press("enter")
            await pilot.pause()
            assert cfg.budget_limit == 3.0
            assert dashboard.state.budget_limit == 3.0

    run(inner())
