"""
test_claude_cli.py — PROVIDER=claude-cli, against a fake `claude` binary.

The fake is a real executable on PATH, so argv, stdin, environment, cwd, exit
codes and process handling are all exercised for real. No login, no network.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from aimandshoot.cli import load_config
from aimandshoot.engine.orchestrator import Orchestrator
from aimandshoot.providers import claude_cli
from aimandshoot.providers.router import (
    OPUS,
    OPUS_5_6,
    AuthError,
    ModelConversation,
    ProviderUnavailableError,
    RouterConfig,
    RouterError,
    ToolResultMessage,
    UsageLimitError,
    _resolve_provider,
    call_model,
)
from aimandshoot.state.audit import format_cost_report, get_session_cost, record_turn_cost
from aimandshoot.tools.schemas import builder_tool_schemas
from aimandshoot.ui.dashboard import DashboardState, render_status_plain

FAKE = '''#!{python} -IS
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
if reply.get("child"):  # a grandchild that outlives us unless the group is killed
    import subprocess
    p = subprocess.Popen(["sleep", "60"])
    (home / "child.pid").write_text(str(p.pid))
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


def reply(text="", *calls, **over) -> dict:
    """A structured reply: text plus (name, input) tool calls."""
    calls = [{"name": n, "input": i} for n, i in calls]
    return result(structured_output={"text": text, "tool_calls": calls}, **over)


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
    monkeypatch.setattr(claude_cli.ClaudeCLIClient, "_plan_full", None)
    monkeypatch.setattr("aimandshoot.providers.router._backoff", lambda *a, **k: None)
    monkeypatch.setattr(claude_cli, "_backoff", lambda *a, **k: None)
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
# ModelConversation
# ---------------------------------------------------------------------------


@pytest.fixture
def convo(fake) -> ModelConversation:
    return ModelConversation(OPUS_5_6, config=RouterConfig(tools=builder_tool_schemas()))


class TestConversation:
    def test_tool_calls_then_final_text(self, fake, convo):
        fake.replies(
            reply("Reading.", ("read_file", {"path": "a.py"}), ("list_files", {})),
            reply("<task_result>done</task_result>"),
        )
        r1 = convo.start("the task", cached_blocks=["stable "])
        assert [(c.id, c.name, c.input) for c in r1.tool_calls] == [
            ("call_1", "read_file", {"path": "a.py"}),
            ("call_2", "list_files", {}),
        ]
        assert r1.stop_reason == "tool_use"

        r2 = convo.send_tool_results(
            [
                ToolResultMessage("call_1", "read_file", 'x = "é"\n\ty'),
                ToolResultMessage("call_2", "list_files", "nope", is_error=True),
            ]
        )
        assert (r2.text, r2.tool_calls, r2.stop_reason) == (
            "<task_result>done</task_result>",
            [],
            "end_turn",
        )

        first, second = (c["stdin"] for c in fake.calls)
        assert first == "stable the task"
        assert second.startswith("stable the task")
        # Replayed in order, with file content verbatim so str_replace can match it.
        order = [
            '"name": "read_file"',
            "tool result: call_1 read_file (ok)\nx = \"é\"\n\ty",
            "tool result: call_2 list_files (error)\nnope",
            "end of transcript",
        ]
        positions = [second.index(part) for part in order]
        assert positions == sorted(positions)

    def test_call_ids_stay_unique_across_steps(self, fake, convo):
        fake.replies(reply("", ("list_files", {})))
        first = convo.start("t").tool_calls[0].id
        second = convo.send_tool_results([ToolResultMessage(first, "list_files", "-")])
        assert (first, second.tool_calls[0].id) == ("call_1", "call_2")

    def test_marker_differs_per_conversation(self, fake):
        marks = {ModelConversation(OPUS_5_6)._cli._mark for _ in range(5)}
        assert len(marks) == 5

    def test_sends_the_tool_schemas(self, fake, convo):
        fake.replies(reply("hi"))
        convo.start("t")
        (call,) = fake.calls
        schema = json.loads(flag(call, "--json-schema"))
        names = [a["properties"]["name"]["const"] for a in schema["properties"]["tool_calls"]["items"]["anyOf"]]
        assert names == [t["name"] for t in builder_tool_schemas()]
        assert "DENY BY DEFAULT" in flag(call, "--system-prompt")
        assert flag(call, "--tools") == ""  # the CLI itself still has none

    @pytest.mark.parametrize(
        "bad,why",
        [
            (result("I will now read it"), "not valid JSON"),
            (result("[]"), "not a JSON object"),
            (reply(""), "neither text nor tool calls"),
            (result(structured_output={"text": "", "tool_calls": [{"name": "x"}]}), "name and an input"),
            (result(structured_output={"text": 1, "tool_calls": []}), "text must be a string"),
            (result("{", stop_reason="max_tokens"), "cut off"),
            (
                {**result("", is_error=True, subtype="error_max_structured_output_retries"), "exit": 1},
                "not valid JSON",
            ),
        ],
    )
    def test_asks_again_after_a_bad_reply(self, fake, convo, bad, why):
        fake.replies(bad, reply("fine"))
        r = convo.start("t")
        assert (r.text, r.retries) == ("fine", 1)
        assert (r.output_tokens, r.cost) == (80, 0.025)  # both attempts counted
        assert why in fake.calls[1]["stdin"]

        # The discarded reply is gone from the transcript afterwards.
        convo.send_tool_results([])
        assert why not in fake.calls[2]["stdin"]

    def test_accepts_json_returned_as_text(self, fake, convo):
        fake.replies(result(json.dumps({"text": "hi", "tool_calls": []})))
        assert convo.start("t").text == "hi"

    def test_gives_up_after_repeated_bad_replies(self, fake, convo):
        fake.replies(result("not json"))
        with pytest.raises(RouterError, match="3 unusable replies"):
            convo.start("t")
        assert len(fake.calls) == 3


# ---------------------------------------------------------------------------
# Timeouts and retries
# ---------------------------------------------------------------------------


def gone(pid: int) -> bool:
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


class TestRetries:
    @pytest.mark.parametrize("status", [500, 529, None])
    def test_transient_errors_are_retried(self, fake, status):
        fake.replies(error("Overloaded", status), result("ok"))
        r = call_model("x", OPUS_5_6)
        assert (r.text, r.retries) == ("ok", 1)

    def test_a_crash_is_retried_then_reported(self, fake):
        fake.replies({"stdout": "", "stderr": "segfault", "exit": 139})
        with pytest.raises(RouterError, match="after 3 attempts.*139.*segfault"):
            call_model("x", OPUS_5_6, config=RouterConfig(max_retries=2))
        assert len(fake.calls) == 3

    def test_a_rejected_request_is_not_retried(self, fake):
        fake.replies(error("prompt is too long", 400))
        with pytest.raises(RouterError, match="too long"):
            call_model("x", OPUS_5_6)
        assert len(fake.calls) == 1

    def test_timeout_kills_the_process_group_and_retries_once(self, fake):
        fake.replies({**result(), "sleep": 60, "child": True})
        with pytest.raises(RouterError, match="after 2 attempts.*no answer within"):
            call_model("x", OPUS_5_6, config=RouterConfig(cli_timeout=1.5))
        assert len(fake.calls) == 2
        assert all(gone(c["pid"]) for c in fake.calls)
        assert gone(int((fake.home / "child.pid").read_text()))
        assert not claude_cli._running


# ---------------------------------------------------------------------------
# Plan limits
# ---------------------------------------------------------------------------


def limits(reply_: dict, five_hour=0.1, overage="allowed", using=False, resets=None) -> dict:
    """Add the CLI's rate_limit_event to a reply."""
    resets = resets or time.time() + 3600
    event = {
        "type": "rate_limit_event",
        "rate_limit_info": {
            "status": "allowed",
            "resetsAt": resets,
            "overageStatus": overage,
            "isUsingOverage": using,
            "unifiedWindows": {"five_hour": {"utilization": five_hour, "resetsAt": resets}},
        },
    }
    return {**reply_, "stdout": json.dumps([event, *json.loads(reply_["stdout"])])}


class TestPlanLimits:
    @pytest.mark.parametrize(
        "reply_",
        [
            error("You've hit your limit · resets 3pm", 429),
            error("You've hit your session limit"),
            {"stdout": "", "stderr": "Claude usage limit reached", "exit": 1},
        ],
    )
    def test_a_limit_stops_without_retrying(self, fake, reply_):
        fake.replies(reply_)
        with pytest.raises(UsageLimitError, match="plan usage limit.*rather than use paid"):
            call_model("x", OPUS_5_6)
        assert len(fake.calls) == 1

    def test_stops_before_paid_extra_usage_starts(self, fake):
        fake.replies(limits(result("last answer"), five_hour=0.96))
        assert call_model("x", OPUS_5_6).text == "last answer"
        with pytest.raises(UsageLimitError, match="five-hour window is 96% used.*resets"):
            ModelConversation(OPUS_5_6).start("x")  # a different client, same plan
        assert len(fake.calls) == 1

    def test_stops_when_extra_usage_is_already_in_use(self, fake):
        fake.replies(limits(result(), five_hour=1.0, using=True))
        call_model("x", OPUS_5_6)
        with pytest.raises(UsageLimitError, match="paid extra usage"):
            call_model("x", OPUS_5_6)
        assert len(fake.calls) == 1

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"five_hour": 0.9},  # room left
            {"five_hour": 0.99, "overage": "rejected"},  # the CLI stops by itself
            {"five_hour": 0.99, "resets": time.time() - 5},  # already reset
        ],
    )
    def test_carries_on_when_safe(self, fake, kwargs):
        fake.replies(limits(result(), **kwargs))
        call_model("x", OPUS_5_6)
        call_model("x", OPUS_5_6)
        assert len(fake.calls) == 2

    @pytest.mark.parametrize("windows", [None, [], {"five_hour": None}, {"five_hour": {}}])
    def test_tolerates_an_unfamiliar_usage_report(self, fake, windows):
        info = {"overageStatus": "allowed", "unifiedWindows": windows}
        claude_cli.ClaudeCLIClient()._watch_plan(
            [{"type": "rate_limit_event", "rate_limit_info": info}, {"type": "rate_limit_event"}]
        )
        assert claude_cli.ClaudeCLIClient._plan_full is None

    def test_run_stops_instead_of_spending_task_retries(self, fake, seeded_store):
        fake.replies(error("You've hit your limit", 429))
        cfg = load_config(seeded_store.root, {})
        seeded_store.write_current_task("do it")
        orch = Orchestrator(cfg)
        orch.dashboard = MagicMock()
        assert orch._execute_turn() is False
        session = seeded_store.read_session()
        assert session["status"] == "error"
        assert not session.get("retry_counts")
        assert "usage limit" in orch.dashboard.session_ended.call_args[0][0]


class TestEstimatedCost:
    def test_marked_everywhere_it_is_shown(self, plan_store):
        record_turn_cost(plan_store, 1, OPUS_5_6, 2, 40, 0.0125, estimated=True)
        report = format_cost_report(get_session_cost(plan_store))
        assert "≈$0.0125" in report and "not billed" in report
        state = DashboardState(session_cost=0.0125, cost_estimated=True)
        assert "≈$0.0125" in render_status_plain(state)

    def test_real_costs_are_not_marked(self, plan_store):
        record_turn_cost(plan_store, 1, OPUS, 2, 40, 0.0125)
        report = format_cost_report(get_session_cost(plan_store))
        assert "$0.0125" in report and "≈" not in report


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
