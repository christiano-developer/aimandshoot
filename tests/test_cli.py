"""
test_cli.py — CLI setup-flow helpers: credential loading precedence,
model persistence into config.yaml, and the .gitignore guard.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from aimandshoot.state.plan_store import PlanStore
from aimandshoot.cli import (
    _ensure_gitignored,
    _load_credentials,
    _persist_models,
    _prompt_models,
    detect_project_state,
    _describe_session,
    _validate_goal,
    _persist_config,
    load_config,
)
from aimandshoot.providers.router import (
    GEMINI_3_1_PRO,
    GEMINI_3_5_FLASH,
    GEMINI_4_CARBON,
    GEMINI_4_HYDROGEN,
    OPUS,
    SONNET,
    SONNET_4_6,
)

_CRED_VARS = [
    "PROVIDER",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "VERTEX_PROJECT_ID",
]


@pytest.fixture
def clean_env(monkeypatch, tmp_path):
    """Clear credential vars and point HOME away from the real global config."""
    for var in _CRED_VARS:
        monkeypatch.delenv(var, raising=False)
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    return fake_home


class TestLoadCredentials:
    def test_env_aas_loaded_from_root(self, clean_env, tmp_path):
        root = tmp_path / "proj"
        root.mkdir()
        (root / ".env.aas").write_text("PROVIDER=google\nGEMINI_API_KEY=aas-key\n")
        _load_credentials(root)
        assert os.environ["PROVIDER"] == "google"
        assert os.environ["GEMINI_API_KEY"] == "aas-key"

    def test_env_aas_wins_over_legacy_env(self, clean_env, tmp_path):
        root = tmp_path / "proj"
        root.mkdir()
        (root / ".env.aas").write_text("PROVIDER=google\n")
        (root / ".env").write_text("PROVIDER=anthropic\nANTHROPIC_API_KEY=legacy\n")
        _load_credentials(root)
        assert os.environ["PROVIDER"] == "google"
        # keys absent from .env.aas still fill in from legacy .env
        assert os.environ["ANTHROPIC_API_KEY"] == "legacy"

    def test_real_env_wins_over_files(self, clean_env, tmp_path, monkeypatch):
        root = tmp_path / "proj"
        root.mkdir()
        (root / ".env.aas").write_text("PROVIDER=google\n")
        monkeypatch.setenv("PROVIDER", "mock")
        _load_credentials(root)
        assert os.environ["PROVIDER"] == "mock"

    def test_legacy_global_is_last_fallback(self, clean_env, tmp_path):
        global_dir = clean_env / ".config" / "aimandshoot"
        global_dir.mkdir(parents=True)
        (global_dir / ".env").write_text("PROVIDER=vertex\nVERTEX_PROJECT_ID=gp\n")
        root = tmp_path / "proj"
        root.mkdir()
        (root / ".env.aas").write_text("PROVIDER=google\n")
        _load_credentials(root)
        assert os.environ["PROVIDER"] == "google"
        assert os.environ["VERTEX_PROJECT_ID"] == "gp"  # filled from global


class TestPersistModels:
    def test_creates_config_when_absent(self, tmp_path):
        _persist_models(tmp_path, GEMINI_3_1_PRO, GEMINI_3_5_FLASH)
        text = (tmp_path / "config.yaml").read_text()
        assert f"architect_model: {GEMINI_3_1_PRO}" in text
        assert f"builder_model: {GEMINI_3_5_FLASH}" in text

    def test_replaces_existing_keys_preserving_comments(self, tmp_path):
        (tmp_path / "config.yaml").write_text(
            "# my hand-written config\n"
            f"architect_model: {OPUS}\n"
            "budget_limit: 5.0\n"
        )
        _persist_models(tmp_path, SONNET, SONNET)
        text = (tmp_path / "config.yaml").read_text()
        assert "# my hand-written config" in text
        assert "budget_limit: 5.0" in text
        assert f"architect_model: {SONNET}" in text
        assert f"builder_model: {SONNET}" in text
        assert OPUS not in text

    def test_appends_missing_key(self, tmp_path):
        (tmp_path / "config.yaml").write_text("budget_limit: 5.0\n")
        _persist_models(tmp_path, OPUS, SONNET)
        text = (tmp_path / "config.yaml").read_text()
        assert f"architect_model: {OPUS}" in text
        assert f"builder_model: {SONNET}" in text


class TestEnsureGitignored:
    def test_creates_gitignore(self, tmp_path):
        _ensure_gitignored(tmp_path)
        assert ".env.aas" in (tmp_path / ".gitignore").read_text().splitlines()

    def test_appends_once(self, tmp_path):
        (tmp_path / ".gitignore").write_text("node_modules/\n")
        _ensure_gitignored(tmp_path)
        _ensure_gitignored(tmp_path)  # idempotent
        lines = (tmp_path / ".gitignore").read_text().splitlines()
        assert lines.count(".env.aas") == 1
        assert "node_modules/" in lines


class TestPromptModels:
    def test_mock_provider_skips(self):
        assert _prompt_models("mock") is None

    def test_recommended_pair(self, mocker):
        select = mocker.patch("aimandshoot.cli.questionary.select")
        select.return_value.ask.return_value = (
            f"recommended — {OPUS} plans, {SONNET} builds"
        )
        assert _prompt_models("anthropic") == (OPUS, SONNET)

    def test_single_cheapest(self, mocker):
        select = mocker.patch("aimandshoot.cli.questionary.select")
        select.return_value.ask.return_value = (
            f"single — {GEMINI_4_HYDROGEN} for everything (cheapest)"
        )
        assert _prompt_models("google") == (GEMINI_4_HYDROGEN, GEMINI_4_HYDROGEN)

    def test_recommended_gemini_pair(self, mocker):
        select = mocker.patch("aimandshoot.cli.questionary.select")
        select.return_value.ask.return_value = (
            f"recommended — {GEMINI_4_CARBON} plans, {GEMINI_4_HYDROGEN} builds"
        )
        assert _prompt_models("google") == (GEMINI_4_CARBON, GEMINI_4_HYDROGEN)

    def test_custom_two_selects(self, mocker):
        select = mocker.patch("aimandshoot.cli.questionary.select")
        select.return_value.ask.side_effect = ["custom", GEMINI_3_5_FLASH, GEMINI_3_1_PRO]
        assert _prompt_models("google") == (GEMINI_3_5_FLASH, GEMINI_3_1_PRO)

    def test_cancel_returns_none(self, mocker):
        select = mocker.patch("aimandshoot.cli.questionary.select")
        select.return_value.ask.return_value = None
        assert _prompt_models("anthropic") is None


# ---------------------------------------------------------------------------
# Project-state detection — the wizard must not ask what disk already knows
# ---------------------------------------------------------------------------


class TestDetectProjectState:
    def test_empty_directory(self, tmp_path):
        assert detect_project_state(tmp_path) == "empty"

    def test_dotfiles_alone_are_still_empty(self, tmp_path):
        (tmp_path / ".gitignore").write_text("x\n")
        (tmp_path / ".env.aas").write_text("PROVIDER=mock\n")
        assert detect_project_state(tmp_path) == "empty"

    def test_source_files_mean_code(self, tmp_path):
        (tmp_path / "main.py").write_text("print(1)\n")
        assert detect_project_state(tmp_path) == "code"

    def test_initialised_with_a_plan_is_a_session(self, tmp_path):
        store = PlanStore(tmp_path)
        store.initialise()
        store.write_master_plan("# Build a todo app")
        assert detect_project_state(tmp_path) == "session"

    def test_initialised_without_a_plan_is_not_a_session(self, tmp_path):
        """`init` creates the directories before the architect answers — a
        half-initialised project must not offer to resume nothing."""
        PlanStore(tmp_path).initialise()
        (tmp_path / "main.py").write_text("print(1)\n")
        assert detect_project_state(tmp_path) == "code"


class TestSessionCard:
    def test_reports_goal_progress_and_turn(self, tmp_path):
        store = PlanStore(tmp_path)
        store.initialise()
        store.write_master_plan("# Master Plan: Todo Application\n\nbody")
        store.write_subplan(1, "# P1\n\n- [x] a\n- [x] b\n")
        store.write_subplan(2, "# P2\n\n- [ ] c\n")
        store.update_session(turn=7, active_phase=2, status="idle")

        card = _describe_session(tmp_path)
        assert "Todo Application" in card
        assert "turn 7" in card
        assert "2/3 tasks done" in card
        assert "phase 2 of 2" in card

    def test_unset_phase_pointer_renders_as_one(self, tmp_path):
        store = PlanStore(tmp_path)
        store.initialise()
        store.write_master_plan("# Goal")
        store.write_subplan(1, "# P1\n\n- [ ] a\n")
        store.update_session(active_phase=None)
        assert "phase 1 of 1" in _describe_session(tmp_path)


class TestGoalValidation:
    def test_single_character_goal_rejected(self):
        assert _validate_goal("k") is not True

    def test_blank_goal_rejected(self):
        assert _validate_goal("   ") is not True

    def test_real_goal_accepted(self):
        assert _validate_goal("add a settings page") is True


class TestGeminiModelCoercion:
    """A Gemini provider can't serve Claude IDs: load_config swaps every
    Claude model for the Gemini pair, including IDs from configs written
    before the defaults moved."""

    @pytest.fixture
    def gemini_env(self, monkeypatch):
        for var in ("ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setenv("PROVIDER", "google")

    def test_defaults_become_gemini_pair(self, tmp_path, gemini_env):
        cfg = load_config(tmp_path, {})
        assert (cfg.architect_model, cfg.builder_model) == (
            GEMINI_4_CARBON,
            GEMINI_4_HYDROGEN,
        )

    def test_older_claude_ids_are_coerced(self, tmp_path, gemini_env):
        (tmp_path / "config.yaml").write_text(
            f"architect_model: {OPUS}\nbuilder_model: {SONNET_4_6}\n"
        )
        cfg = load_config(tmp_path, {})
        assert (cfg.architect_model, cfg.builder_model) == (
            GEMINI_4_CARBON,
            GEMINI_4_HYDROGEN,
        )

    def test_explicit_gemini_ids_are_kept(self, tmp_path, gemini_env):
        (tmp_path / "config.yaml").write_text(
            f"architect_model: {GEMINI_3_1_PRO}\nbuilder_model: {GEMINI_3_5_FLASH}\n"
        )
        cfg = load_config(tmp_path, {})
        assert (cfg.architect_model, cfg.builder_model) == (
            GEMINI_3_1_PRO,
            GEMINI_3_5_FLASH,
        )


class TestPersistConfig:
    def test_round_trips_budget_and_approval(self, tmp_path):
        _persist_config(tmp_path, budget_limit=3.0, approval_mode="auto")
        cfg = load_config(tmp_path, {})
        assert cfg.budget_limit == 3.0
        assert cfg.approval_mode == "auto"

    def test_does_not_clobber_other_keys(self, tmp_path):
        _persist_config(tmp_path, architect_model="m1", builder_model="m2")
        _persist_config(tmp_path, approval_mode="auto")
        text = (tmp_path / "config.yaml").read_text()
        assert "architect_model: m1" in text
        assert "approval_mode: auto" in text
