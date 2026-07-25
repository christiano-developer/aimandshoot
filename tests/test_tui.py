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

from textual.widgets import RichLog

from aimandshoot.ui.approvals import TurnSummary, make_file_diff
from aimandshoot.ui.tui import (
    MENU_WAITING,
    AimandshootApp,
    PagerScreen,
    _render_diffs_markup,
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
                "#workspace",
                "#left-pane",
                "#transcript",
                "#menu-bar",
                "#prompt-input",
                "#right-pane",
                "#state-panel",
                "#config-panel",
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


def test_state_panel_merges_status_and_plan():
    async def inner():
        app = AimandshootApp()
        async with app.run_test():
            app._apply_status("  Status: running")
            app._apply_plan("  Phase 1: setup")
            panel = str(app.query_one("#state-panel").render())
            assert "running" in panel and "Phase 1" in panel

    run(inner())


def test_config_panel_renders_session_config():
    async def inner():
        class Cfg:
            architect_model = "claude-opus-4-6"
            builder_model = "claude-sonnet-4-6"
            approval_mode = "manual"

        app = AimandshootApp()
        app.set_session_config(Cfg())
        async with app.run_test():
            panel = str(app.query_one("#config-panel").render())
            assert "claude-opus-4-6" in panel
            assert "manual" in panel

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
            panel = str(app.query_one("#config-panel").render())
            assert "high" in panel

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
    declaration allowed is `transparent`, plus the modal pager which has to
    occlude what is under it."""
    import re

    css = AimandshootApp.CSS
    values = [
        v.strip() for v in re.findall(r"background:\s*([^;]+);", css)
    ]
    assert values, "expected explicit background declarations"
    allowed = {"transparent", "$background"}
    assert set(values) <= allowed, f"opaque fills found: {set(values) - allowed}"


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
