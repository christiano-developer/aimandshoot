"""
test_claude_cli.py — PROVIDER=claude-cli, against a fake `claude` binary.

The fake is a real executable on PATH, so argv, stdin, environment, cwd, exit
codes and process handling are all exercised for real. No login, no network.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from aimandshoot.cli import load_config
from aimandshoot.providers import claude_cli
from aimandshoot.providers.router import (
    OPUS,
    OPUS_5_6,
    AuthError,
    ProviderUnavailableError,
    RouterConfig,
    RouterError,
    _resolve_provider,
    call_model,
)

FAKE = '''#!{python}
import json, os, sys, time
from pathlib import Path
home = Path({home!r})
if sys.argv[1:3] == ["auth", "status"]:
    print((home / "auth.json").read_text())
    sys.exit(0)
stdin = sys.stdin.read()
with (home / "calls.jsonl").open("a") as f:
    f.write(json.dumps({{"argv": sys.argv[1:], "stdin": stdin, "env": dict(os.environ),
                        "cwd": os.getcwd(), "pid": os.getpid()}}) + "\\n")
replies = json.loads((home / "replies.json").read_text())
n = len((home / "calls.jsonl").read_text().splitlines()) - 1
reply = replies[min(n, len(replies) - 1)]
time.sleep(reply.get("sleep", 0))
sys.stdout.write(reply["stdout"])
sys.stderr.write(reply.get("stderr", ""))
sys.exit(reply.get("exit", 0))
'''

SIGNED_IN = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty"}


def result(text="ok", **over) -> dict:
    """A successful reply, in the CLI's real event shape."""
    event = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": text,
        "stop_reason": "end_turn",
        "total_cost_usd": 0.0125,
        "usage": {
            "input_tokens": 2,
            "output_tokens": 40,
            "cache_creation_input_tokens": 600,
            "cache_read_input_tokens": 100,
        },
        **over,
    }
    return {"stdout": json.dumps([{"type": "system", "subtype": "init"}, event])}


def error(message, status=None, **over) -> dict:
    reply = result(message, is_error=True, api_error_status=status, **over)
    return {**reply, "exit": 1}


class FakeClaude:
    def __init__(self, home: Path):
        self.home = home

    def auth(self, **status):
        (self.home / "auth.json").write_text(json.dumps(status))

    def replies(self, *replies):
        (self.home / "replies.json").write_text(json.dumps(replies))

    @property
    def calls(self) -> list[dict]:
        log = self.home / "calls.jsonl"
        return [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []


@pytest.fixture
def fake(tmp_path, monkeypatch) -> FakeClaude:
    home = tmp_path / "fake"
    home.mkdir()
    binary = home / "claude"
    binary.write_text(FAKE.format(python=sys.executable, home=str(home)))
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", str(home) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PROVIDER", "claude-cli")
    monkeypatch.setattr(claude_cli.ClaudeCLIClient, "_signed_in", set())
    monkeypatch.setattr("aimandshoot.providers.router.time.sleep", lambda s: None)
    f = FakeClaude(home)
    f.auth(**SIGNED_IN)
    f.replies(result())
    return f


def flag(call: dict, name: str) -> str:
    return call["argv"][call["argv"].index(name) + 1]


# ---------------------------------------------------------------------------
# call_model
# ---------------------------------------------------------------------------


class TestCallModel:
    def test_maps_the_result(self, fake):
        fake.replies(result("the plan"))
        r = call_model("make a plan", OPUS_5_6)
        assert r.text == "the plan"
        assert (r.input_tokens, r.output_tokens) == (2, 40)
        assert (r.cache_write_tokens, r.cache_read_tokens) == (600, 100)
        assert r.cost == 0.0125
        assert r.cost_is_estimate
        assert (r.provider, r.stop_reason) == ("claude-cli", "end_turn")

    def test_prices_the_tokens_when_the_cli_does_not(self, fake):
        fake.replies(result(total_cost_usd=None))
        expected = (2 * 4 + 40 * 20 + 600 * 8 + 100 * 0.20) / 1_000_000
        assert call_model("x", OPUS_5_6).cost == pytest.approx(expected)

    def test_prompt_goes_on_stdin_not_argv(self, fake):
        call_model("dynamic é", OPUS_5_6, cached_blocks=["stable-one ", "stable-two "])
        (call,) = fake.calls
        assert call["stdin"] == "stable-one stable-two dynamic é"
        assert not any("stable-one" in a for a in call["argv"])

    def test_runs_as_a_bare_model(self, fake):
        call_model("x", OPUS_5_6, config=RouterConfig(effort="medium"))
        (call,) = fake.calls
        assert flag(call, "--tools") == ""
        assert flag(call, "--model") == OPUS_5_6
        assert flag(call, "--effort") == "medium"
        assert {"-p", "--safe-mode", "--strict-mcp-config", "--no-session-persistence"} <= set(
            call["argv"]
        )
        assert "--bare" not in call["argv"]  # cannot use the plan sign-in

    def test_effort_defaults_to_high(self, fake):
        call_model("x", OPUS_5_6)
        assert flag(fake.calls[0], "--effort") == "high"

    def test_paid_credentials_never_reach_the_child(self, fake, monkeypatch):
        for name in (
            "ANTHROPIC_API_KEY",
            "ANTHROPIC_AUTH_TOKEN",
            "ANTHROPIC_BASE_URL",
            "CLAUDE_CODE_USE_BEDROCK",
            "CLAUDE_CODE_USE_VERTEX",
        ):
            monkeypatch.setenv(name, "leak")
        call_model("x", OPUS_5_6, api_key="leak")
        (call,) = fake.calls
        assert "leak" not in call["env"].values()
        assert "leak" not in call["argv"]
        assert os.environ["ANTHROPIC_API_KEY"] == "leak"  # ours is untouched

    def test_runs_outside_the_project(self, fake, tmp_path, monkeypatch):
        project = tmp_path / "project"
        project.mkdir()
        monkeypatch.chdir(project)
        call_model("x", OPUS_5_6)
        cwd = Path(fake.calls[0]["cwd"])
        assert cwd != project.resolve()
        assert list(cwd.iterdir()) == []


# ---------------------------------------------------------------------------
# Setup errors
# ---------------------------------------------------------------------------


class TestSetupErrors:
    def test_missing_cli(self, fake, monkeypatch):
        monkeypatch.setenv("PATH", "/nonexistent")
        with pytest.raises(ProviderUnavailableError, match="not on your PATH.*claude auth login"):
            call_model("x", OPUS_5_6)

    def test_not_signed_in(self, fake):
        fake.auth(loggedIn=False, authMethod="none", apiProvider="firstParty")
        with pytest.raises(AuthError, match="not signed in.*claude auth login"):
            call_model("x", OPUS_5_6)
        assert fake.calls == []

    @pytest.mark.parametrize(
        "method,provider",
        [
            ("api_key", "firstParty"),
            ("api_key_helper", "firstParty"),
            ("claude.ai", "bedrock"),
            ("something-new", "firstParty"),
        ],
    )
    def test_refuses_sign_ins_billed_as_api_usage(self, fake, method, provider):
        fake.auth(loggedIn=True, authMethod=method, apiProvider=provider)
        with pytest.raises(AuthError, match="billed as API usage"):
            call_model("x", OPUS_5_6)
        assert fake.calls == []

    def test_account_details_stay_out_of_errors(self, fake):
        fake.auth(loggedIn=False, email="someone@example.com", orgName="Acme")
        with pytest.raises(AuthError) as e:
            call_model("x", OPUS_5_6)
        assert "someone" not in str(e.value) and "Acme" not in str(e.value)

    def test_unreadable_auth_status(self, fake):
        (fake.home / "auth.json").write_text("unknown command")
        with pytest.raises(ProviderUnavailableError, match="claude update"):
            call_model("x", OPUS_5_6)

    def test_sign_in_expiring_mid_run(self, fake):
        fake.replies(error("Not logged in", api_error="no_credential"))
        with pytest.raises(AuthError, match="claude auth login"):
            call_model("x", OPUS_5_6)

    def test_model_from_another_provider(self, fake):
        with pytest.raises(ProviderUnavailableError, match=f"cannot run '{OPUS}'.*{OPUS_5_6}"):
            call_model("x", OPUS)
        assert fake.calls == []

    def test_crash_without_json(self, fake):
        fake.replies({"stdout": "", "stderr": "segfault", "exit": 139})
        with pytest.raises(RouterError, match="139.*segfault"):
            call_model("x", OPUS_5_6)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


class TestConfig:
    def test_provider_is_opt_in_only(self, monkeypatch):
        monkeypatch.setenv("PROVIDER", "claude-cli")
        assert _resolve_provider(None) == "claude-cli"
        assert _resolve_provider("claude-cli") == "claude-cli"

    def test_defaults_to_opus_5_6_at_high_effort(self, monkeypatch, tmp_path):
        monkeypatch.setenv("PROVIDER", "claude-cli")
        cfg = load_config(tmp_path, {})
        assert (cfg.architect_model, cfg.builder_model) == (OPUS_5_6, OPUS_5_6)
        assert cfg.effort == "high"

    def test_project_effort_wins(self, monkeypatch, tmp_path):
        monkeypatch.setenv("PROVIDER", "claude-cli")
        (tmp_path / "config.yaml").write_text("effort: low\n")
        assert load_config(tmp_path, {}).effort == "low"

    def test_other_providers_keep_their_effort(self, monkeypatch, tmp_path):
        monkeypatch.setenv("PROVIDER", "anthropic")
        assert load_config(tmp_path, {}).effort == "medium"
