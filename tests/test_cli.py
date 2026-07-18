"""
test_cli.py — CLI setup-flow helpers: credential loading precedence,
model persistence into config.yaml, and the .gitignore guard.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from aimandshoot.cli import (
    _ensure_gitignored,
    _load_credentials,
    _persist_models,
    _prompt_models,
)
from aimandshoot.providers.router import GEMINI_3_1_PRO, GEMINI_3_5_FLASH, OPUS, SONNET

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
            f"single — {GEMINI_3_5_FLASH} for everything (cheapest)"
        )
        assert _prompt_models("google") == (GEMINI_3_5_FLASH, GEMINI_3_5_FLASH)

    def test_custom_two_selects(self, mocker):
        select = mocker.patch("aimandshoot.cli.questionary.select")
        select.return_value.ask.side_effect = ["custom", GEMINI_3_5_FLASH, GEMINI_3_1_PRO]
        assert _prompt_models("google") == (GEMINI_3_5_FLASH, GEMINI_3_1_PRO)

    def test_cancel_returns_none(self, mocker):
        select = mocker.patch("aimandshoot.cli.questionary.select")
        select.return_value.ask.return_value = None
        assert _prompt_models("anthropic") is None
