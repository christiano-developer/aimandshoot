"""
test_tui.py — Headless Textual pilot tests for the TUI.

Uses App.run_test() (Textual's built-in headless harness) driven with a
plain asyncio.run() wrapper so no pytest-asyncio dependency is needed.

Covers: panel composition, decision keys, the d/t/? modal pagers, the
busy-state menu bar, and Escape semantics on the note field.
"""

from __future__ import annotations

import asyncio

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


# ---------------------------------------------------------------------------
# Composition
# ---------------------------------------------------------------------------


def test_panels_compose():
    async def inner():
        app = AimandshootApp()
        async with app.run_test():
            for panel_id in (
                "#plan-panel",
                "#status-panel",
                "#task-queue-panel",
                "#summary-panel",
                "#menu-bar",
                "#note-input",
            ):
                assert app.query_one(panel_id) is not None

    run(inner())


# ---------------------------------------------------------------------------
# Decision keys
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


def test_reject_flow_captures_note():
    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            app._waiting = True
            await pilot.press("r")
            assert app.query_one("#action-row").display  # note input shown
            await pilot.press("b", "a", "d", "enter")
            assert app._decision == "reject:bad"
            assert app._event.is_set()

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
# Busy-state menu bar
# ---------------------------------------------------------------------------


def test_menu_bar_shows_busy_then_menu():
    async def inner():
        app = AimandshootApp()
        async with app.run_test():
            app._waiting = False
            app._apply_busy("calling sonnet")
            bar = str(app.query_one("#menu-bar").render())
            assert "working" in bar and "calling sonnet" in bar
            # Decision pending → bright menu restored
            app._waiting = True
            app._show_menu_state()
            bar = str(app.query_one("#menu-bar").render())
            assert "Approve" in bar and "Diff" in bar

    run(inner())


def test_menu_waiting_lists_new_keys():
    assert "[d]" in MENU_WAITING and "[t]" in MENU_WAITING and "[e]" in MENU_WAITING
    assert "[s]" not in MENU_WAITING  # sandbox key fully removed (roadmap step 9)


# ---------------------------------------------------------------------------
# Note field Escape semantics
# ---------------------------------------------------------------------------


def test_note_escape_cancels_edit_without_clearing_store():
    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            app._waiting = True

            # Sentinel store: fails the test if Escape clears the saved note.
            class Store:
                cleared = False

                def clear_human_note(self):
                    Store.cleared = True

            app.set_store(Store())
            await pilot.press("n")  # focus note field
            await pilot.press("h", "i")
            await pilot.press("escape")
            assert app.query_one("#note-input").value == ""  # draft discarded
            assert Store.cleared is False  # saved note untouched
            assert not app.query_one("#note-input").has_focus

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
