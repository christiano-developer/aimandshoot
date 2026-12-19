"""
test_tui_gaps.py — Regression tests for the interface gaps found by the
roadmap check: settings persistence, /pause and /rollback typed mid-turn, the
task queue in the plan band, markup escaping in summaries, and the mock
provider's setup loop.

Same harness as test_tui.py: App.run_test() under a plain asyncio.run().
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
import yaml
from textual.widgets import Input, OptionList, Static

from aimandshoot.cli import _needs_configure, _persist_config, load_config
from aimandshoot.ui.approvals import Decision, TurnSummary, request_approval
from aimandshoot.ui.dashboard import render_task_queue
from aimandshoot.ui.tui import (
    CONFIRM_ROLLBACK_LAST,
    SETTINGS,
    AimandshootApp,
    SettingsScreen,
    _yaml_value,
    budget_warning,
    coerce_setting,
)

from .test_tui import _full_cfg, _Store, _type


def run(coro):
    return asyncio.run(coro)


def _setting(key):
    return next(s for s in SETTINGS if s.key == key)


def _index_of(key):
    return [s.key for s in SETTINGS].index(key)


# ---------------------------------------------------------------------------
# Settings persistence
# ---------------------------------------------------------------------------

AWKWARD_TEXT = [
    'pytest -k "not slow"',
    r"pytest tests\unit -q",
    'say "hi" \\ bye',
    "npm test # with a hash",
    "café ✓",
    "key: value",
    "",
]


@pytest.mark.parametrize("text", AWKWARD_TEXT)
def test_text_values_round_trip_through_config_yaml(tmp_path, text):
    """Quotes and backslashes used to be written unescaped, so the file no
    longer parsed and the next launch crashed in load_config."""
    _persist_config(tmp_path, test_command=_yaml_value(_setting("test_command"), text))
    loaded = yaml.safe_load((tmp_path / "config.yaml").read_text())
    assert loaded["test_command"] == text


def test_list_values_round_trip_through_config_yaml(tmp_path):
    commands = ['pytest -k "a or b"', r"python tools\run.py", "npm run build"]
    _persist_config(tmp_path, bash_allow=_yaml_value(_setting("bash_allow"), commands))
    loaded = yaml.safe_load((tmp_path / "config.yaml").read_text())
    assert loaded["bash_allow"] == commands


def test_load_config_survives_a_quoted_test_command(tmp_path):
    """The crash the user saw: the session after the edit would not start."""
    text = 'pytest -k "not slow" tests\\'
    _persist_config(tmp_path, test_command=_yaml_value(_setting("test_command"), text))
    cfg = load_config(tmp_path, {})
    assert cfg.test_command == text


def test_replacing_a_block_list_leaves_no_orphaned_lines(tmp_path):
    (tmp_path / "config.yaml").write_text(
        "effort: medium\n"
        "bash_allow:\n"
        '  - "npm test"\n'
        '  - "pytest"\n'
        "max_retries: 3\n"
    )
    _persist_config(
        tmp_path, bash_allow=_yaml_value(_setting("bash_allow"), ["make test"])
    )
    loaded = yaml.safe_load((tmp_path / "config.yaml").read_text())
    assert loaded == {"effort": "medium", "bash_allow": ["make test"], "max_retries": 3}


def test_indented_keys_are_not_mistaken_for_top_level_ones(tmp_path):
    (tmp_path / "config.yaml").write_text("nested:\n  effort: low\neffort: medium\n")
    _persist_config(tmp_path, effort=_yaml_value(_setting("effort"), "high"))
    loaded = yaml.safe_load((tmp_path / "config.yaml").read_text())
    assert loaded == {"nested": {"effort": "low"}, "effort": "high"}


def test_settings_screen_writes_a_quoted_test_command_safely(tmp_path):
    async def inner():
        app = AimandshootApp()
        cfg = _full_cfg(tmp_path)
        app.set_session_config(cfg)
        async with app.run_test() as pilot:
            await pilot.press("c")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, SettingsScreen)
            screen.query_one("#settings-list", OptionList).highlighted = _index_of(
                "test_command"
            )
            await pilot.press("enter")
            await pilot.pause()
            editor = screen.query_one("#settings-edit", Input)
            editor.value = 'pytest -k "not slow"'
            await pilot.press("enter")
            await pilot.pause()
            assert cfg.test_command == 'pytest -k "not slow"'

    run(inner())
    loaded = yaml.safe_load((tmp_path / "config.yaml").read_text())
    assert loaded["test_command"] == 'pytest -k "not slow"'


def test_a_failed_save_is_shown_not_swallowed(tmp_path):
    """The change still applies to the session, but the user is told it
    will not survive a restart."""
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("")

    async def inner():
        app = AimandshootApp()
        cfg = _full_cfg(blocker)  # config.yaml cannot be created inside a file
        app.set_session_config(cfg)
        async with app.run_test() as pilot:
            await pilot.press("c")
            await pilot.pause()
            screen = app.screen
            screen.query_one("#settings-list", OptionList).highlighted = _index_of(
                "effort"
            )
            await pilot.press("enter")
            await pilot.pause()
            assert cfg.effort == "high"
            status = str(screen.query_one("#settings-status", Static).render())
            assert "not saved to config.yaml" in status

    run(inner())


@pytest.mark.parametrize(
    "command, key, expected",
    [
        ("/effort high", "effort", "high"),
        ("/auto on", "approval_mode", "auto"),
        ("/context 3", "context_depth", 3),
    ],
)
def test_slash_config_commands_persist_like_the_settings_screen(
    tmp_path, command, key, expected
):
    """The screen saved these and the commands did not, so the same change
    survived a restart or not depending on how it was made."""

    async def inner():
        app = AimandshootApp()
        app.set_session_config(_full_cfg(tmp_path))
        async with app.run_test() as pilot:
            await _type(pilot, command)
            await pilot.press("enter")
            await pilot.pause()

    run(inner())
    loaded = yaml.safe_load((tmp_path / "config.yaml").read_text())
    assert loaded[key] == expected


def test_zero_budget_is_refused():
    value, error = coerce_setting(_setting("budget_limit"), "0")
    assert value is None and "greater than 0" in error
    value, error = coerce_setting(_setting("alert_threshold"), "0")
    assert value == 0.0 and error is None


def test_alert_at_or_above_budget_is_flagged():
    assert budget_warning(SimpleNamespace(budget_limit=5.0, alert_threshold=7.0))
    assert budget_warning(SimpleNamespace(budget_limit=5.0, alert_threshold=5.0))
    assert budget_warning(SimpleNamespace(budget_limit=10.0, alert_threshold=7.0)) is None


def test_settings_screen_warns_when_budget_drops_below_the_alert(tmp_path):
    async def inner():
        app = AimandshootApp()
        cfg = _full_cfg(tmp_path)  # alert 7.00
        app.set_session_config(cfg)
        async with app.run_test() as pilot:
            await pilot.press("c")
            await pilot.pause()
            screen = app.screen
            screen.query_one("#settings-list", OptionList).highlighted = _index_of(
                "budget_limit"
            )
            await pilot.press("enter")
            await pilot.pause()
            screen.query_one("#settings-edit", Input).value = "5"
            await pilot.press("enter")
            await pilot.pause()
            assert cfg.budget_limit == 5.0
            status = str(screen.query_one("#settings-status", Static).render())
            assert "not below the budget" in status

    run(inner())


# ---------------------------------------------------------------------------
# /pause and /rollback while a turn is running
# ---------------------------------------------------------------------------


def test_pause_typed_mid_turn_is_queued_and_answers_the_next_gate():
    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            app.set_store(_Store())
            assert app._waiting is False  # a turn is running
            await _type(pilot, "/pause")
            await pilot.press("enter")
            await pilot.pause()
            assert app._queued_decision == "p"
            assert "pause queued" in str(app.query_one("#menu-bar").render())
            # The orchestrator reaches the gate: it gets the pause at once,
            # without waiting for a key.
            decision = await asyncio.wait_for(
                asyncio.to_thread(app.wait_for_decision), timeout=5
            )
            assert decision == "p"
            assert app._queued_decision is None

    run(inner())


def test_queued_pause_stops_an_auto_mode_run():
    """Auto mode never waits for a key, so the queue is read in
    request_approval itself."""

    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            app.set_store(_Store())
            await _type(pilot, "/pause")
            await pilot.press("enter")
            await pilot.pause()
            summary = TurnSummary(
                turn=2, what_was_done="x", next_task=None, file_diffs=[],
                test_result=None, tests_passed=True, plan_diff_text="",
            )
            result = await asyncio.wait_for(
                asyncio.to_thread(request_approval, summary, "auto"), timeout=5
            )
            assert result.decision == Decision.PAUSE

    run(inner())


def test_pause_while_a_decision_is_pending_still_decides_at_once():
    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            app.set_store(_Store())
            app._waiting = True
            await _type(pilot, "/pause")
            await pilot.press("enter")
            assert app._decision == "p"
            assert app._queued_decision is None

    run(inner())


def test_pause_after_the_run_has_ended_queues_nothing():
    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            app.set_store(_Store())
            app._apply_ended("done")
            await _type(pilot, "/pause")
            await pilot.press("enter")
            await pilot.pause()
            assert app._queued_decision is None

    run(inner())


def test_rollback_typed_mid_turn_asks_then_queues_a_discard():
    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            app.set_store(_Store())
            await _type(pilot, "/rollback")
            await pilot.press("enter")
            await pilot.pause()
            assert app._mode == "confirm"
            assert app._confirm_kind == "rollback_queued"
            assert "Discard the turn in progress" in str(
                app.query_one("#menu-bar").render()
            )
            await pilot.press("y")
            await pilot.pause()
            assert app._queued_decision == "rollback_confirmed"
            decision = await asyncio.wait_for(
                asyncio.to_thread(app.wait_for_decision), timeout=5
            )
            assert decision == "rollback_confirmed"

    run(inner())


def test_rollback_mid_turn_can_be_cancelled():
    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            app.set_store(_Store())
            await _type(pilot, "/rollback")
            await pilot.press("enter")
            await pilot.pause()
            await pilot.press("n")
            await pilot.pause()
            assert app._mode == "menu"
            assert app._queued_decision is None

    run(inner())


def test_rollback_after_the_run_ends_undoes_the_last_approved_turn(monkeypatch):
    calls = []

    def fake_rollback_last(store):
        calls.append(store)
        return SimpleNamespace(target_turn=4, files_restored=["a.py", "b.py"])

    monkeypatch.setattr(
        "aimandshoot.state.snapshots.rollback_last", fake_rollback_last
    )

    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            store = _Store()
            app.set_store(store)
            app._apply_ended("done")
            await _type(pilot, "/rollback")
            await pilot.press("enter")
            await pilot.pause()
            assert app._confirm_kind == "rollback_last"
            assert "last approved turn" in CONFIRM_ROLLBACK_LAST
            await pilot.press("y")
            await pilot.pause()
            assert calls == [store]
            assert app._queued_decision is None
            assert app._mode == "menu"

    run(inner())


def test_rollback_with_nothing_to_undo_says_so(monkeypatch):
    from aimandshoot.state.snapshots import RollbackError

    def nothing(store):
        raise RollbackError("Nothing to roll back — no turns have completed.")

    monkeypatch.setattr("aimandshoot.state.snapshots.rollback_last", nothing)
    shown = []

    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            app.set_store(_Store())
            app._apply_ended("done")
            original = app.transcript
            app.transcript = lambda m: (shown.append(m), original(m))
            await _type(pilot, "/rollback")
            await pilot.press("enter")
            await pilot.pause()
            await pilot.press("y")
            await pilot.pause()

    run(inner())
    assert any("Nothing to roll back" in m for m in shown)


def test_rollback_with_a_decision_pending_keeps_its_old_meaning():
    async def inner():
        app = AimandshootApp()
        async with app.run_test() as pilot:
            app.set_store(_Store())
            app._waiting = True
            await _type(pilot, "/rollback")
            await pilot.press("enter")
            await pilot.pause()
            assert app._confirm_kind == "rollback"
            await pilot.press("y")
            assert app._decision == "rollback_confirmed"

    run(inner())


# ---------------------------------------------------------------------------
# Task queue (roadmap step 8)
# ---------------------------------------------------------------------------


def _phase(num, title, done, pending, active=None):
    tasks = [{"name": f"done {i}", "status": "complete"} for i in range(done)]
    tasks += [{"name": f"todo {i}", "status": "pending"} for i in range(pending)]
    if active is not None:
        tasks[active]["status"] = "active"
    return {"number": num, "title": title, "tasks": tasks}


def test_queue_keeps_the_current_task_in_view_on_a_long_phase():
    phases = [_phase(1, "Build", done=12, pending=10)]
    out = render_task_queue(phases, active_phase=1, active_task="todo 0")
    lines = out.splitlines()
    assert len(lines) <= 7  # fits inside the band's border
    assert "todo 0" in out and "← now" in out
    assert "done 10" in out and "done 11" in out  # two before
    assert "todo 1" in out and "todo 2" in out  # two after
    assert "done 9" not in out and "todo 3" not in out
    assert "10 earlier" in out and "7 later" in out


def test_queue_styles_done_current_and_next_differently():
    out = render_task_queue(
        [_phase(1, "Build", done=3, pending=3)], active_phase=1, active_task="todo 0"
    )
    lines = {line.strip(): line for line in out.splitlines()}
    assert any("[dim]  ✓ done 2[/dim]" in l for l in lines.values())
    assert any("[bold yellow]" in l and "todo 0" in l for l in lines.values())
    assert any(l.strip() == "○ todo 1" for l in lines.values())


def test_queue_window_shifts_at_the_start_of_a_phase():
    out = render_task_queue(
        [_phase(1, "Build", done=0, pending=9)], active_phase=1, active_task="todo 0"
    )
    for name in ("todo 0", "todo 1", "todo 2", "todo 3", "todo 4"):
        assert name in out
    assert "todo 5" not in out and "4 later" in out


def test_queue_follows_a_bracket_marker_without_an_engine_task_name():
    """A `[>]` task used to be parsed as active but drawn as pending."""
    phase = _phase(1, "Build", done=1, pending=4, active=3)
    out = render_task_queue([phase], active_phase=1, active_task=None)
    assert "● todo 2" in out


def test_queue_falls_back_to_the_first_open_task():
    out = render_task_queue(
        [_phase(1, "Build", done=2, pending=2)], active_phase=1, active_task="gone"
    )
    assert "● todo 0" in out


def test_queue_folds_other_phases_into_the_summary_line():
    phases = [
        _phase(1, "Setup", done=4, pending=0),
        _phase(2, "API", done=1, pending=3),
        _phase(3, "UI", done=0, pending=5),
    ]
    out = render_task_queue(phases, active_phase=2, active_task="todo 0")
    first = out.splitlines()[0]
    assert "Overall: 5/13" in first and "✓[/green] phase 1" in first
    assert "later: phase 3" in first
    assert "Phase 2: API" in out and "Phase 3: UI" not in out


def test_queue_moves_on_when_the_active_phase_is_finished():
    phases = [_phase(1, "Setup", done=4, pending=0), _phase(2, "API", done=0, pending=2)]
    out = render_task_queue(phases, active_phase=1, active_task=None)
    assert "Phase 2: API" in out and "● todo 0" in out


def test_queue_escapes_task_names():
    phase = {"number": 1, "title": "Types [core]", "tasks": [
        {"name": "Return list[int] from parse", "status": "pending"},
        {"name": "Close [/bold] tags", "status": "pending"},
    ]}
    out = render_task_queue([phase], active_phase=1, active_task=None)
    from rich.text import Text

    plain = Text.from_markup(out).plain  # would raise on a stray closing tag
    assert "list[int]" in plain and "[/bold]" in plain and "[core]" in plain


def test_empty_plan_says_so():
    assert "No plan loaded yet" in render_task_queue([])


# ---------------------------------------------------------------------------
# Summary markup, setup loop
# ---------------------------------------------------------------------------


def test_turn_summary_escapes_model_text():
    from aimandshoot.ui.approvals import _push_summary, make_file_diff

    pushed = []
    fake_app = SimpleNamespace(set_summary=pushed.append)
    summary = TurnSummary(
        turn=1,
        what_was_done="Typed parse() as list[int]",
        next_task="Remove the stray [/b] tag",
        file_diffs=[make_file_diff("src/[id].py", "", "x\n")],
        test_result=None,
        tests_passed=None,
        plan_diff_text="",
    )
    _push_summary(fake_app, summary)
    from rich.text import Text

    plain = Text.from_markup(pushed[0]).plain
    assert "list[int]" in plain and "[/b]" in plain and "src/[id].py" in plain


def test_architect_updates_are_not_labelled_opus():
    from aimandshoot.ui.approvals import _push_summary

    pushed = []
    summary = TurnSummary(
        turn=1, what_was_done="", next_task=None, file_diffs=[],
        test_result=None, tests_passed=None, plan_diff_text="", is_opus_update=True,
    )
    _push_summary(SimpleNamespace(set_summary=pushed.append), summary)
    assert "ARCHITECT PLAN UPDATE" in pushed[0] and "OPUS" not in pushed[0]


@pytest.mark.parametrize(
    "env, needed",
    [
        ({}, True),
        ({"PROVIDER": "mock"}, False),
        ({"PROVIDER": "MOCK", "MOCK_MODE": "realistic"}, False),
        ({"PROVIDER": "anthropic"}, True),
        ({"ANTHROPIC_API_KEY": "x"}, False),
        ({"GEMINI_API_KEY": "x"}, False),
        ({"VERTEX_PROJECT_ID": "p"}, False),
    ],
)
def test_mock_provider_is_a_complete_setup(env, needed):
    assert _needs_configure(env) is needed


# ---------------------------------------------------------------------------
# End to end with the mock provider (no network, no API spend)
# ---------------------------------------------------------------------------


def _mock_orchestrator(tmp_path, monkeypatch, approval_mode):
    import time

    from aimandshoot.engine.orchestrator import Orchestrator, OrchestratorConfig

    monkeypatch.setattr(time, "sleep", lambda s: None)  # skip fake latency
    monkeypatch.setenv("PROVIDER", "mock")
    monkeypatch.setenv("MOCK_MODE", "realistic")
    monkeypatch.setenv("MOCK_PROJECT_ROOT", str(tmp_path))
    cfg = OrchestratorConfig(
        root=tmp_path, api_key="test-key", approval_mode=approval_mode
    )
    orch = Orchestrator(cfg)
    orch.store.initialise()
    orch.store.write_master_plan("# Todo app")
    orch.store.write_subplan(
        1,
        "# Phase 1: Core\n\n- [ ] create Todo model\n- [ ] implement storage\n"
        "- [ ] build API\n- [ ] write tests\n- [ ] add CLI\n- [ ] add docs\n",
    )
    orch.store.update_session(active_phase=1, status="idle")
    orch.store.write_current_task("create Todo model")
    return orch


@pytest.mark.parametrize("approval_mode", ["manual", "auto"])
def test_mock_run_stops_at_the_gate_when_paused_mid_turn(
    tmp_path, monkeypatch, approval_mode
):
    """The whole path: a /pause typed while the turn runs reaches the
    engine at the turn's gate, and the run stops with nothing approved."""
    import threading

    from aimandshoot.cli import run_orchestrator_loop

    orch = _mock_orchestrator(tmp_path, monkeypatch, approval_mode)

    async def inner():
        app = AimandshootApp()
        app.set_session_config(orch.config)
        app.set_dashboard(orch.dashboard)
        async with app.run_test() as pilot:
            app.set_store(orch.store)
            await _type(pilot, "/pause")  # the turn has not reached its gate
            await pilot.press("enter")
            await pilot.pause()
            assert app._queued_decision == "p"
            runner = threading.Thread(
                target=run_orchestrator_loop, args=(orch, app), daemon=True
            )
            runner.start()
            for _ in range(200):
                await pilot.pause(0.05)
                if app._ended:
                    break
            assert app._ended, "run did not stop at the gate"
            plan = str(app.query_one("#plan-band").render())
            assert "Phase 1: Core" in plan and "← now" in plan
            app.exit()
            runner.join(timeout=5)

    run(inner())
    session = orch.store.read_session()
    assert session.get("status") == "paused"
    assert (tmp_path / "src" / "models.py").exists()  # the turn did run
    assert not orch.store.read_completed().strip()  # but was never approved
