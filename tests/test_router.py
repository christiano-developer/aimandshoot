"""
test_router.py — Tests for cost calculation, provider resolution,
prompt caching content builder, and model routing logic.

Cost accuracy is critical for production — these tests validate the
pricing math against published list prices as of 2026-12.
"""

from __future__ import annotations

import os
from unittest.mock import MagicMock, patch

import pytest

from aimandshoot.providers.router import (
    CACHE_MIN_TOKENS,
    GEMINI_3_1_PRO,
    GEMINI_3_5_FLASH,
    GEMINI_4_CARBON,
    GEMINI_4_HYDROGEN,
    OPUS,
    SONNET,
    SONNET_4_6,
    VALID_MODELS,
    RouterConfig,
    RouterError,
    RouterResponse,
    _build_content,
    _calculate_cost,
    _resolve_provider,
    calculate_cost,
)


# ======================================================================
# Cost Calculation
# ======================================================================


class TestCostCalculation:
    """Validates pricing math against Anthropic's published rates (2026-12)."""

    # (model, input, output, cache_write, cache_read) in USD per 1M tokens
    RATES = [
        (SONNET, 2.00, 10.00, 2.50, 0.10),  # Sonnet 5.5
        (SONNET_4_6, 3.00, 15.00, 3.75, 0.30),
        (OPUS, 5.00, 25.00, 6.25, 0.50),  # Opus 4.6
    ]

    @pytest.mark.parametrize("model,inp,out,write,read", RATES)
    def test_per_million_rates(self, model, inp, out, write, read):
        m = 1_000_000
        assert abs(_calculate_cost(model, m, 0) - inp) < 0.001
        assert abs(_calculate_cost(model, 0, m) - out) < 0.001
        assert abs(_calculate_cost(model, 0, 0, cache_write_tokens=m) - write) < 0.001
        assert abs(_calculate_cost(model, 0, 0, cache_read_tokens=m) - read) < 0.001

    def test_combined_sonnet_cost(self):
        # Typical turn: 4000 input, 2000 output
        cost = _calculate_cost(SONNET, 4000, 2000)
        expected = (4000 / 1_000_000) * 2.00 + (2000 / 1_000_000) * 10.00
        assert abs(cost - expected) < 1e-6

    def test_combined_opus_cost(self):
        cost = _calculate_cost(OPUS, 4000, 2000)
        expected = (4000 / 1_000_000) * 5.00 + (2000 / 1_000_000) * 25.00
        assert abs(cost - expected) < 1e-6

    def test_unknown_model_returns_zero(self):
        cost = _calculate_cost("unknown-model-v99", 1000, 1000)
        assert cost == 0.0

    def test_zero_tokens_zero_cost(self):
        assert _calculate_cost(SONNET, 0, 0) == 0.0
        assert _calculate_cost(OPUS, 0, 0) == 0.0


class TestCacheSavings:
    """Validates that caching produces real savings vs. normal input."""

    def test_sonnet_cache_read_is_95_pct_cheaper(self):
        # Sonnet 5.5 cache reads are 0.05x input
        normal = _calculate_cost(SONNET, 10_000, 0)
        cached = _calculate_cost(SONNET, 0, 0, cache_read_tokens=10_000)
        savings_pct = (1 - cached / normal) * 100
        assert savings_pct >= 94, f"Cache savings only {savings_pct:.1f}%"

    def test_opus_cache_read_is_90_pct_cheaper(self):
        normal = _calculate_cost(OPUS, 10_000, 0)
        cached = _calculate_cost(OPUS, 0, 0, cache_read_tokens=10_000)
        savings_pct = (1 - cached / normal) * 100
        assert savings_pct >= 89, f"Cache savings only {savings_pct:.1f}%"

    def test_cache_write_is_25_pct_more_expensive(self):
        """Cache write should cost 25% more than normal input (one-time cost)."""
        for model in (SONNET, SONNET_4_6, OPUS):
            normal = _calculate_cost(model, 10_000, 0)
            write = _calculate_cost(model, 0, 0, cache_write_tokens=10_000)
            ratio = write / normal
            assert abs(ratio - 1.25) < 0.01, f"{model}: cache_write/normal = {ratio:.2f}"

    def test_multi_turn_caching_is_cost_effective(self):
        """After 2+ turns, caching should save money vs. no caching."""
        cache_tokens = 4000  # stable block size

        # No caching: pay full input rate every turn
        turns = 5
        no_cache_cost = sum(
            _calculate_cost(SONNET, cache_tokens + 1000, 2000)  # +1000 dynamic
            for _ in range(turns)
        )

        # With caching: pay write on turn 1, read on turns 2-5
        cache_cost = (
            _calculate_cost(SONNET, 1000, 2000, cache_write_tokens=cache_tokens)  # turn 1
            + sum(
                _calculate_cost(SONNET, 1000, 2000, cache_read_tokens=cache_tokens)  # turns 2-5
                for _ in range(turns - 1)
            )
        )

        savings = no_cache_cost - cache_cost
        assert savings > 0, f"Caching lost money: {savings:.6f}"
        savings_pct = (savings / no_cache_cost) * 100
        assert savings_pct > 15, f"Only {savings_pct:.1f}% savings over {turns} turns"


# ======================================================================
# Provider Resolution
# ======================================================================


class TestProviderResolution:
    def test_explicit_anthropic(self):
        assert _resolve_provider("anthropic") == "anthropic"

    def test_explicit_vertex(self):
        assert _resolve_provider("vertex") == "vertex"

    def test_explicit_mock(self):
        assert _resolve_provider("mock") == "mock"

    def test_explicit_unknown_raises(self):
        with pytest.raises(RouterError, match="Unknown provider"):
            _resolve_provider("openai")

    @patch.dict(os.environ, {"PROVIDER": "mock"}, clear=False)
    def test_env_mock(self):
        assert _resolve_provider(None) == "mock"

    @patch.dict(os.environ, {"PROVIDER": "anthropic", "ANTHROPIC_API_KEY": "sk-test"}, clear=False)
    def test_env_anthropic(self):
        assert _resolve_provider(None) == "anthropic"

    @patch.dict(os.environ, {"PROVIDER": "", "ANTHROPIC_API_KEY": "sk-test"}, clear=False)
    def test_fallback_to_api_key(self):
        assert _resolve_provider(None) == "anthropic"

    @patch.dict(os.environ, {"PROVIDER": "", "ANTHROPIC_API_KEY": "", "VERTEX_PROJECT_ID": "my-proj", "GEMINI_API_KEY": "", "GOOGLE_API_KEY": ""}, clear=False)
    def test_fallback_to_vertex(self):
        assert _resolve_provider(None) == "vertex"

    def test_explicit_google(self):
        assert _resolve_provider("google") == "google"

    def test_explicit_vertex_gemini(self):
        assert _resolve_provider("vertex-gemini") == "vertex-gemini"

    @patch.dict(os.environ, {"PROVIDER": "", "ANTHROPIC_API_KEY": "", "GEMINI_API_KEY": "g-key", "GOOGLE_API_KEY": ""}, clear=False)
    def test_fallback_to_gemini_api_key(self):
        # GEMINI_API_KEY is the docs-standard variable
        assert _resolve_provider(None) == "google"

    @patch.dict(os.environ, {"PROVIDER": "", "ANTHROPIC_API_KEY": "", "GEMINI_API_KEY": "", "GOOGLE_API_KEY": "g-key"}, clear=False)
    def test_fallback_to_google_api_key_back_compat(self):
        assert _resolve_provider(None) == "google"

    @patch.dict(os.environ, {"PROVIDER": "", "ANTHROPIC_API_KEY": "sk-test", "GEMINI_API_KEY": "g-key"}, clear=False)
    def test_anthropic_key_wins_over_gemini_key(self):
        # Documented resolution order: Anthropic key first
        assert _resolve_provider(None) == "anthropic"


# ======================================================================
# Prompt Cache Content Builder
# ======================================================================


class TestBuildContent:
    def test_no_cache_returns_plain_string(self):
        result = _build_content("hello world", None)
        assert result == "hello world"

    def test_empty_cache_blocks_returns_plain_string(self):
        result = _build_content("hello world", [])
        assert result == "hello world"

    def test_cache_blocks_produce_list_with_cache_control(self):
        big_text = "x" * (CACHE_MIN_TOKENS * 4 + 100)  # definitely over 1024 tokens
        result = _build_content("dynamic part", [big_text])
        assert isinstance(result, list)
        assert len(result) == 2  # 1 cached + 1 dynamic
        assert result[0]["cache_control"] == {"type": "ephemeral"}
        assert "cache_control" not in result[1]

    def test_small_cache_block_no_cache_control(self):
        """Blocks under CACHE_MIN_TOKENS should be included but without cache_control."""
        small = "short text"  # way under 1024 tokens
        result = _build_content("dynamic", [small])
        assert isinstance(result, list)
        assert "cache_control" not in result[0]

    def test_multiple_cache_blocks(self):
        big = "x" * (CACHE_MIN_TOKENS * 4 + 100)
        result = _build_content("dynamic", [big, big])
        assert isinstance(result, list)
        assert len(result) == 3  # 2 cached + 1 dynamic
        assert all("cache_control" in b for b in result[:2])

    def test_threshold_is_judged_on_the_cumulative_prefix(self):
        """A breakpoint caches everything before it, so a small block that
        follows a big one is still worth a breakpoint."""
        half = "x" * (CACHE_MIN_TOKENS * 2)  # ~half the minimum each
        result = _build_content("dynamic", [half, half])
        assert "cache_control" not in result[0]
        assert result[1]["cache_control"] == {"type": "ephemeral"}

    def test_minimum_is_per_model(self):
        """Sonnet 5.5 caches from 512 tokens; Opus 4.6 needs 4096."""
        block = "x" * (600 * 4)  # ~600 tokens
        assert "cache_control" in _build_content("d", [block], model=SONNET)[0]
        assert "cache_control" not in _build_content("d", [block], model=OPUS)[0]
        assert "cache_control" not in _build_content("d", [block], model=SONNET_4_6)[0]

    def test_at_most_three_explicit_breakpoints(self):
        """4 slots per request; one is kept for automatic caching."""
        big = "x" * (CACHE_MIN_TOKENS * 4 + 100)
        result = _build_content("dynamic", [big] * 5)
        assert sum("cache_control" in b for b in result) == 3

    def test_empty_cache_block_text_skipped(self):
        big = "x" * (CACHE_MIN_TOKENS * 4 + 100)
        result = _build_content("dynamic", [big, "", "  "])
        assert isinstance(result, list)
        assert len(result) == 2  # only 1 valid cached + 1 dynamic


# ======================================================================
# RouterConfig
# ======================================================================


class TestRouterConfig:
    def test_defaults(self):
        cfg = RouterConfig()
        assert cfg.max_tokens == 4096
        assert cfg.max_retries == 4
        assert cfg.timeout == 120.0

    def test_timeout_is_configurable(self):
        cfg = RouterConfig(timeout=300.0)
        assert cfg.timeout == 300.0


# ======================================================================
# Gemini Catalog & Pricing (rates per ai.google.dev docs, 2026-07)
# ======================================================================


class TestGeminiCatalog:
    def test_model_ids_match_current_docs(self):
        assert GEMINI_4_CARBON == "gemini-4-carbon"
        assert GEMINI_4_HYDROGEN == "gemini-4-hydrogen"
        # Previous pair, kept valid for existing configs.
        assert GEMINI_3_5_FLASH == "gemini-3.5-flash"
        assert GEMINI_3_1_PRO == "gemini-3.1-pro-preview"

    def test_gemini_models_are_valid(self):
        for model in (GEMINI_4_CARBON, GEMINI_4_HYDROGEN, GEMINI_3_5_FLASH, GEMINI_3_1_PRO):
            assert model in VALID_MODELS

    def test_claude_ids_are_valid(self):
        assert SONNET == "claude-sonnet-5-5"
        for model in (SONNET, SONNET_4_6, OPUS):
            assert model in VALID_MODELS

    def test_default_pairs(self):
        from aimandshoot.providers.router import PROVIDER_MODELS

        for provider in ("anthropic", "vertex"):
            assert PROVIDER_MODELS[provider]["builder"] == SONNET
            assert PROVIDER_MODELS[provider]["architect"] == OPUS
        for provider in ("google", "vertex-gemini"):
            assert PROVIDER_MODELS[provider]["architect"] == GEMINI_4_CARBON
            assert PROVIDER_MODELS[provider]["builder"] == GEMINI_4_HYDROGEN


class TestGeminiCostCalculation:
    def test_gemini_4_rates(self):
        m = 1_000_000
        # Carbon: $4.00 / $20.00 / $0.20 cached; Hydrogen: $1.50 / $7.50 / $0.075
        assert abs(_calculate_cost(GEMINI_4_CARBON, m, m) - 24.00) < 0.001
        assert abs(_calculate_cost(GEMINI_4_CARBON, 0, 0, cache_read_tokens=m) - 0.20) < 0.001
        assert abs(_calculate_cost(GEMINI_4_HYDROGEN, m, m) - 9.00) < 0.001
        assert abs(
            _calculate_cost(GEMINI_4_HYDROGEN, 0, 0, cache_read_tokens=m) - 0.075
        ) < 0.0001

    def test_flash_input_only(self):
        # 3.5 Flash: $1.50 per million input tokens
        assert abs(_calculate_cost(GEMINI_3_5_FLASH, 1_000_000, 0) - 1.50) < 0.001

    def test_flash_output_only(self):
        # 3.5 Flash: $9.00 per million output tokens
        assert abs(_calculate_cost(GEMINI_3_5_FLASH, 0, 1_000_000) - 9.00) < 0.001

    def test_pro_input_only(self):
        # 3.1 Pro Preview: $2.00 per million input tokens (≤200k tier)
        assert abs(_calculate_cost(GEMINI_3_1_PRO, 1_000_000, 0) - 2.00) < 0.001

    def test_pro_output_only(self):
        # 3.1 Pro Preview: $12.00 per million output tokens
        assert abs(_calculate_cost(GEMINI_3_1_PRO, 0, 1_000_000) - 12.00) < 0.001

    def test_flash_cached_read(self):
        # Cached prefix tokens: $0.15 per million (90% off input)
        cost = _calculate_cost(GEMINI_3_5_FLASH, 0, 0, cache_read_tokens=1_000_000)
        assert abs(cost - 0.15) < 0.001

    def test_pro_cached_read(self):
        # Cached prefix tokens: $0.20 per million (90% off input)
        cost = _calculate_cost(GEMINI_3_1_PRO, 0, 0, cache_read_tokens=1_000_000)
        assert abs(cost - 0.20) < 0.001

    def test_no_cache_write_premium(self):
        # Gemini implicit caching has no write cost — unlike Anthropic
        cost = _calculate_cost(GEMINI_3_5_FLASH, 0, 0, cache_write_tokens=1_000_000)
        assert cost == 0.0

    def test_cache_hit_turn_cheaper_than_cold_turn(self):
        # A 6k-token prompt with a 4.5k cached prefix must cost less
        cold = _calculate_cost(GEMINI_3_5_FLASH, 6_000, 2_000)
        warm = _calculate_cost(
            GEMINI_3_5_FLASH, 1_500, 2_000, cache_read_tokens=4_500
        )
        assert warm < cold


# ======================================================================
# Effort presets + extended-thinking wiring
# ======================================================================


class TestEffortPresets:
    def test_presets(self):
        from aimandshoot.providers.router import effort_params

        assert effort_params("low") == {"max_tokens": 2048, "thinking_budget": None}
        assert effort_params("medium") == {"max_tokens": 8192, "thinking_budget": None}
        high = effort_params("high")
        assert high["max_tokens"] == 16384
        assert high["thinking_budget"] == 4096
        # thinking budget must stay under the output cap (API requirement)
        assert high["thinking_budget"] < high["max_tokens"]

    def test_unknown_falls_back_to_medium(self):
        from aimandshoot.providers.router import effort_params

        assert effort_params("turbo") == effort_params("medium")

    def test_returns_a_copy(self):
        from aimandshoot.providers.router import EFFORT_PRESETS, effort_params

        params = effort_params("low")
        params["max_tokens"] = 1
        assert EFFORT_PRESETS["low"]["max_tokens"] == 2048

    def test_router_config_default_no_thinking(self):
        assert RouterConfig().thinking_budget is None


def _fake_anthropic_client():
    from types import SimpleNamespace

    client = MagicMock()
    client.messages.create.return_value = SimpleNamespace(
        content=[SimpleNamespace(type="text", text="ok")],
        usage=SimpleNamespace(
            input_tokens=10,
            output_tokens=5,
            cache_creation_input_tokens=0,
            cache_read_input_tokens=0,
        ),
        stop_reason="end_turn",
    )
    return client


class TestThinkingWiring:
    def test_sonnet_5_5_uses_effort_not_budget(self):
        """Sonnet 5.5 rejects budget_tokens and disabled thinking with a 400:
        the effort preset is sent as output_config.effort instead."""
        from aimandshoot.providers.router import call_model

        client = _fake_anthropic_client()
        with patch("aimandshoot.providers.router._build_client", return_value=client):
            call_model(
                "prompt",
                SONNET,
                config=RouterConfig(max_tokens=8192, thinking_budget=4096),
                provider="anthropic",
            )
        kwargs = client.messages.create.call_args.kwargs
        assert "thinking" not in kwargs
        assert kwargs["extra_body"]["output_config"] == {"effort": "high"}
        assert kwargs["max_tokens"] == 8192

    def test_sonnet_5_5_low_effort_without_budget(self):
        from aimandshoot.providers.router import call_model

        client = _fake_anthropic_client()
        with patch("aimandshoot.providers.router._build_client", return_value=client):
            call_model("prompt", SONNET, provider="anthropic")
        kwargs = client.messages.create.call_args.kwargs
        assert "thinking" not in kwargs
        assert kwargs["extra_body"]["output_config"] == {"effort": "low"}

    def test_explicit_effort_wins(self):
        from aimandshoot.providers.router import call_model

        client = _fake_anthropic_client()
        with patch("aimandshoot.providers.router._build_client", return_value=client):
            call_model("prompt", SONNET, config=RouterConfig(effort="medium"),
                       provider="anthropic")
        kwargs = client.messages.create.call_args.kwargs
        assert kwargs["extra_body"]["output_config"] == {"effort": "medium"}

    def test_4_6_models_get_adaptive_thinking_when_budgeted(self):
        from aimandshoot.providers.router import call_model

        for model in (OPUS, SONNET_4_6):
            client = _fake_anthropic_client()
            with patch("aimandshoot.providers.router._build_client", return_value=client):
                call_model("prompt", model, config=RouterConfig(thinking_budget=4096),
                           provider="anthropic")
            kwargs = client.messages.create.call_args.kwargs
            assert kwargs["thinking"] == {"type": "adaptive"}
            assert "extra_body" not in kwargs

    def test_4_6_models_no_thinking_by_default(self):
        from aimandshoot.providers.router import call_model

        client = _fake_anthropic_client()
        with patch("aimandshoot.providers.router._build_client", return_value=client):
            call_model("prompt", OPUS, provider="anthropic")
        kwargs = client.messages.create.call_args.kwargs
        assert "thinking" not in kwargs
        assert "extra_body" not in kwargs

    def test_no_legacy_prompt_caching_beta_header(self):
        """Prompt caching is GA; the 2024 beta header must not be sent."""
        from aimandshoot.providers.router import call_model

        big = "x" * 20_000
        for provider in ("anthropic", "vertex"):
            client = _fake_anthropic_client()
            with patch("aimandshoot.providers.router._build_client", return_value=client):
                call_model("prompt", SONNET, provider=provider, cached_blocks=[big])
            assert "extra_headers" not in client.messages.create.call_args.kwargs

    def test_vertex_call_model_sends_cache_breakpoints(self):
        """Claude on Vertex takes the same cache_control blocks as the
        Anthropic API; a single call adds no automatic caching."""
        from aimandshoot.providers.router import call_model

        big = "x" * 20_000
        client = _fake_anthropic_client()
        with patch("aimandshoot.providers.router._build_client", return_value=client):
            call_model("dynamic", SONNET, provider="vertex", cached_blocks=[big])
        kwargs = client.messages.create.call_args.kwargs
        content = kwargs["messages"][0]["content"]
        assert content[0]["cache_control"] == {"type": "ephemeral"}
        assert "cache_control" not in content[1]
        assert "cache_control" not in kwargs.get("extra_body", {})

    def test_anthropic_thinking_blocks_excluded_from_text(self):
        from types import SimpleNamespace

        from aimandshoot.providers.router import call_model

        client = _fake_anthropic_client()
        client.messages.create.return_value.content = [
            SimpleNamespace(type="thinking", thinking="internal reasoning"),
            SimpleNamespace(type="text", text="the answer"),
        ]
        with patch("aimandshoot.providers.router._build_client", return_value=client):
            resp = call_model(
                "prompt",
                SONNET,
                config=RouterConfig(thinking_budget=1024),
                provider="anthropic",
            )
        assert resp.text == "the answer"

    @staticmethod
    def _gemini_env(monkeypatch, response=None):
        """Install a fake google.genai and return (captured_config, client)."""
        import sys
        import types as pytypes
        from types import SimpleNamespace

        captured: dict = {}

        def _generate_content_config(**kw):
            captured.update(kw)
            return SimpleNamespace(**kw)

        fake_genai = pytypes.ModuleType("google.genai")
        fake_genai.types = SimpleNamespace(
            GenerateContentConfig=_generate_content_config,
            ThinkingConfig=lambda **kw: ("thinking_config", kw),
        )
        fake_google = pytypes.ModuleType("google")
        fake_google.genai = fake_genai
        monkeypatch.setitem(sys.modules, "google", fake_google)
        monkeypatch.setitem(sys.modules, "google.genai", fake_genai)

        if response is None:
            response = SimpleNamespace(
                text="ok",
                candidates=[],
                usage_metadata=SimpleNamespace(
                    prompt_token_count=10,
                    candidates_token_count=5,
                    cached_content_token_count=0,
                ),
            )
        client = MagicMock()
        client.models.generate_content.return_value = response
        return captured, client

    def test_gemini_thinking_config_sent_when_budgeted(self, monkeypatch):
        from aimandshoot.providers.router import call_model

        captured, client = self._gemini_env(monkeypatch)
        with patch("aimandshoot.providers.router._build_client", return_value=client):
            call_model(
                "prompt",
                GEMINI_3_5_FLASH,
                config=RouterConfig(max_tokens=8192, thinking_budget=4096),
                provider="google",
            )
        assert captured["thinking_config"] == (
            "thinking_config",
            {"thinking_budget": 4096},
        )
        assert captured["max_output_tokens"] == 8192

    def test_gemini_thinking_disabled_by_default(self, monkeypatch):
        """Gemini defaults to dynamic thinking that eats the output cap —
        no budget must mean an explicit thinking_budget=0."""
        from aimandshoot.providers.router import call_model

        captured, client = self._gemini_env(monkeypatch)
        with patch("aimandshoot.providers.router._build_client", return_value=client):
            call_model("prompt", GEMINI_3_5_FLASH, provider="google")
        assert captured["thinking_config"] == (
            "thinking_config",
            {"thinking_budget": 0},
        )

    def test_gemini_pro_gets_thinking_floor(self, monkeypatch):
        """Pro-class models cannot fully disable thinking — floor of 128."""
        from aimandshoot.providers.router import call_model

        captured, client = self._gemini_env(monkeypatch)
        with patch("aimandshoot.providers.router._build_client", return_value=client):
            call_model("prompt", GEMINI_3_1_PRO, provider="google")
        assert captured["thinking_config"] == (
            "thinking_config",
            {"thinking_budget": 128},
        )

    def test_gemini_4_uses_thinking_level_and_no_temperature(self, monkeypatch):
        from aimandshoot.providers.router import call_model

        for model in (GEMINI_4_CARBON, GEMINI_4_HYDROGEN):
            for budget, level in ((None, "low"), (4096, "high")):
                captured, client = self._gemini_env(monkeypatch)
                with patch(
                    "aimandshoot.providers.router._build_client", return_value=client
                ):
                    call_model(
                        "prompt",
                        model,
                        config=RouterConfig(thinking_budget=budget),
                        provider="google",
                    )
                assert captured["thinking_config"] == (
                    "thinking_config",
                    {"thinking_level": level},
                )
                assert "temperature" not in captured

    def test_gemini_thought_tokens_counted_in_output(self, monkeypatch):
        """thoughts_token_count is billed at the output rate — it must be
        summed into output_tokens or usage/cost go under-reported."""
        from types import SimpleNamespace

        from aimandshoot.providers.router import call_model

        response = SimpleNamespace(
            text="short answer",
            candidates=[],
            usage_metadata=SimpleNamespace(
                prompt_token_count=1170,
                candidates_token_count=161,
                thoughts_token_count=3935,
                cached_content_token_count=0,
            ),
        )
        captured, client = self._gemini_env(monkeypatch, response)
        with patch("aimandshoot.providers.router._build_client", return_value=client):
            resp = call_model("prompt", GEMINI_3_5_FLASH, provider="google")
        assert resp.output_tokens == 161 + 3935


# ======================================================================
# ModelConversation — native tool-use loop
# ======================================================================


class TestModelConversationAnthropic:
    @staticmethod
    def _tool_use_response():
        from types import SimpleNamespace

        return SimpleNamespace(
            content=[
                SimpleNamespace(
                    type="tool_use",
                    id="tu_1",
                    name="read_file",
                    input={"path": "app.js"},
                )
            ],
            usage=SimpleNamespace(
                input_tokens=100,
                output_tokens=20,
                cache_creation_input_tokens=0,
                cache_read_input_tokens=0,
            ),
            stop_reason="tool_use",
        )

    @staticmethod
    def _final_response():
        from types import SimpleNamespace

        return SimpleNamespace(
            content=[
                SimpleNamespace(type="text", text="<task_result>done</task_result>")
            ],
            usage=SimpleNamespace(
                input_tokens=150,
                output_tokens=40,
                cache_creation_input_tokens=0,
                cache_read_input_tokens=0,
            ),
            stop_reason="end_turn",
        )

    def _convo(self, responses, tools=None):
        from aimandshoot.providers.router import ModelConversation

        client = MagicMock()
        client.messages.create.side_effect = responses
        with patch("aimandshoot.providers.router._build_client", return_value=client):
            convo = ModelConversation(
                SONNET,
                config=RouterConfig(tools=tools),
                provider="anthropic",
                api_key="k",
            )
        return convo, client

    def test_tool_round_trip(self):
        from aimandshoot.providers.router import ToolResultMessage
        from aimandshoot.tools.schemas import BUILDER_TOOL_SCHEMAS

        convo, client = self._convo(
            [self._tool_use_response(), self._final_response()],
            tools=BUILDER_TOOL_SCHEMAS,
        )

        r1 = convo.start("prompt")
        assert len(r1.tool_calls) == 1
        assert r1.tool_calls[0].name == "read_file"
        assert r1.tool_calls[0].id == "tu_1"
        assert r1.tool_calls[0].input == {"path": "app.js"}
        first_kwargs = client.messages.create.call_args.kwargs
        assert first_kwargs["tools"] == BUILDER_TOOL_SCHEMAS
        assert len(first_kwargs["messages"]) == 1

        r2 = convo.send_tool_results(
            [ToolResultMessage("tu_1", "read_file", "file content")]
        )
        assert r2.text == "<task_result>done</task_result>"
        assert r2.tool_calls == []
        # History: user prompt, assistant tool_use, user tool_result.
        second_kwargs = client.messages.create.call_args.kwargs
        messages = second_kwargs["messages"]
        assert [m["role"] for m in messages] == ["user", "assistant", "user"]
        result_block = messages[2]["content"][0]
        assert result_block == {
            "type": "tool_result",
            "tool_use_id": "tu_1",
            "content": "file content",
            "is_error": False,
        }

    def test_error_result_marked(self):
        from aimandshoot.providers.router import ToolResultMessage

        convo, client = self._convo(
            [self._tool_use_response(), self._final_response()],
            tools=[{"name": "read_file"}],
        )
        convo.start("prompt")
        convo.send_tool_results(
            [ToolResultMessage("tu_1", "read_file", "old_str not found", is_error=True)]
        )
        block = client.messages.create.call_args.kwargs["messages"][2]["content"][0]
        assert block["is_error"] is True

    def test_no_tools_kwarg_without_tools(self):
        convo, client = self._convo([self._final_response()])
        convo.start("prompt")
        assert "tools" not in client.messages.create.call_args.kwargs


class TestModelConversationGemini:
    @staticmethod
    def _gemini_env(monkeypatch, responses):
        """Install a fake google.genai rich enough for the conversation API
        (Content/Part/Tool/FunctionDeclaration) and return (captured, client)."""
        import sys
        import types as pytypes
        from types import SimpleNamespace

        captured: dict = {}

        def _generate_content_config(**kw):
            captured.update(kw)
            return SimpleNamespace(**kw)

        fake_genai = pytypes.ModuleType("google.genai")
        fake_genai.types = SimpleNamespace(
            GenerateContentConfig=_generate_content_config,
            ThinkingConfig=lambda **kw: ("thinking_config", kw),
            Content=lambda **kw: SimpleNamespace(**kw),
            Part=lambda **kw: SimpleNamespace(**kw),
            FunctionResponse=lambda **kw: dict(kw),
            Tool=lambda **kw: SimpleNamespace(**kw),
            FunctionDeclaration=lambda **kw: SimpleNamespace(**kw),
        )
        fake_google = pytypes.ModuleType("google")
        fake_google.genai = fake_genai
        monkeypatch.setitem(sys.modules, "google", fake_google)
        monkeypatch.setitem(sys.modules, "google.genai", fake_genai)

        client = MagicMock()
        client.models.generate_content.side_effect = responses
        return captured, client

    @staticmethod
    def _fc_response():
        from types import SimpleNamespace

        return SimpleNamespace(
            text=None,
            candidates=[
                SimpleNamespace(
                    content=SimpleNamespace(
                        role="model",
                        parts=[
                            SimpleNamespace(
                                function_call=SimpleNamespace(
                                    name="read_file",
                                    args={"path": "app.js"},
                                    id=None,
                                )
                            )
                        ],
                    ),
                    finish_reason=SimpleNamespace(name="STOP"),
                )
            ],
            usage_metadata=SimpleNamespace(
                prompt_token_count=100,
                candidates_token_count=10,
                cached_content_token_count=0,
            ),
        )

    @staticmethod
    def _final_response():
        from types import SimpleNamespace

        return SimpleNamespace(
            text="<task_result>done</task_result>",
            candidates=[
                SimpleNamespace(
                    content=SimpleNamespace(
                        role="model",
                        parts=[
                            SimpleNamespace(
                                text="<task_result>done</task_result>",
                                function_call=None,
                            )
                        ],
                    ),
                    finish_reason=SimpleNamespace(name="STOP"),
                )
            ],
            usage_metadata=SimpleNamespace(
                prompt_token_count=150,
                candidates_token_count=40,
                cached_content_token_count=0,
            ),
        )

    def test_function_call_round_trip(self, monkeypatch):
        from aimandshoot.providers.router import (
            ModelConversation,
            ToolResultMessage,
        )
        from aimandshoot.tools.schemas import BUILDER_TOOL_SCHEMAS

        captured, client = self._gemini_env(
            monkeypatch, [self._fc_response(), self._final_response()]
        )
        with patch("aimandshoot.providers.router._build_client", return_value=client):
            convo = ModelConversation(
                GEMINI_3_5_FLASH,
                config=RouterConfig(tools=BUILDER_TOOL_SCHEMAS),
                provider="google",
            )

        r1 = convo.start("prompt", cached_blocks=["stable "])
        assert len(r1.tool_calls) == 1
        assert r1.tool_calls[0].name == "read_file"
        assert r1.tool_calls[0].input == {"path": "app.js"}
        # Tool declarations converted from the neutral schemas.
        decls = captured["tools"][0].function_declarations
        assert [d.name for d in decls] == [t["name"] for t in BUILDER_TOOL_SCHEMAS]
        # Cached prefix joined ahead of the dynamic text.
        first_contents = client.models.generate_content.call_args.kwargs["contents"]
        assert first_contents[0].parts[0].text == "stable prompt"

        r2 = convo.send_tool_results(
            [ToolResultMessage("", "read_file", "file content")]
        )
        assert r2.text == "<task_result>done</task_result>"
        assert r2.tool_calls == []
        # History: user prompt, model function_call turn, function response.
        contents = client.models.generate_content.call_args.kwargs["contents"]
        assert len(contents) == 3
        assert contents[1].role == "model"
        fr = contents[2].parts[0].function_response
        assert fr == {"name": "read_file", "response": {"output": "file content"}}

    def test_error_result_sent_as_error(self, monkeypatch):
        from aimandshoot.providers.router import (
            ModelConversation,
            ToolResultMessage,
        )

        captured, client = self._gemini_env(
            monkeypatch, [self._fc_response(), self._final_response()]
        )
        with patch("aimandshoot.providers.router._build_client", return_value=client):
            convo = ModelConversation(
                GEMINI_3_5_FLASH,
                config=RouterConfig(tools=[{"name": "read_file"}]),
                provider="google",
            )
        convo.start("prompt")
        convo.send_tool_results(
            [ToolResultMessage("", "read_file", "not found", is_error=True)]
        )
        contents = client.models.generate_content.call_args.kwargs["contents"]
        fr = contents[2].parts[0].function_response
        assert fr == {"name": "read_file", "response": {"error": "not found"}}


# ======================================================================
# Provider model menus
# ======================================================================


class TestProviderModels:
    def test_every_menu_id_is_valid(self):
        from aimandshoot.providers.router import PROVIDER_MODELS

        for provider, menu in PROVIDER_MODELS.items():
            for model_id in menu["all"]:
                assert model_id in VALID_MODELS, (provider, model_id)
            assert menu["architect"] in menu["all"]
            assert menu["builder"] in menu["all"]

    def test_gemini_menu_stays_within_provider(self):
        from aimandshoot.providers.router import PROVIDER_MODELS

        assert OPUS not in PROVIDER_MODELS["google"]["all"]
        assert GEMINI_3_1_PRO not in PROVIDER_MODELS["anthropic"]["all"]


# ======================================================================
# Auth errors are their own class — a rejected credential is not a
# transient failure and must not be retried or replanned around.
# ======================================================================


class TestAuthErrorClassification:
    @staticmethod
    def _status_error(code: int):
        """An anthropic.APIStatusError-shaped double."""
        import anthropic

        err = anthropic.APIStatusError.__new__(anthropic.APIStatusError)
        err.status_code = code
        err.message = "nope"
        return err

    def _call(self, code: int):
        from aimandshoot.providers.router import call_model

        client = MagicMock()
        client.messages.create.side_effect = self._status_error(code)
        with patch("aimandshoot.providers.router._build_client", return_value=client):
            call_model(
                "p",
                SONNET,
                config=RouterConfig(max_retries=1),
                api_key="k",
                provider="anthropic",
            )

    def test_401_raises_auth_error(self):
        from aimandshoot.providers.router import AuthError

        with pytest.raises(AuthError):
            self._call(401)

    def test_403_raises_auth_error(self):
        from aimandshoot.providers.router import AuthError

        with pytest.raises(AuthError):
            self._call(403)

    def test_400_stays_a_plain_router_error(self):
        from aimandshoot.providers.router import AuthError, RouterError

        with pytest.raises(RouterError) as exc:
            self._call(400)
        assert not isinstance(exc.value, AuthError)

    def test_auth_error_is_a_router_error(self):
        """Callers that only catch RouterError must still stop the run."""
        from aimandshoot.providers.router import AuthError, RouterError

        assert issubclass(AuthError, RouterError)

    def test_message_carries_a_provider_specific_hint(self):
        from aimandshoot.providers.router import AuthError

        with pytest.raises(AuthError) as exc:
            self._call(401)
        assert "ANTHROPIC_API_KEY" in str(exc.value)

    def test_conversation_path_also_raises_auth_error(self):
        from aimandshoot.providers.router import AuthError, ModelConversation

        client = MagicMock()
        client.messages.create.side_effect = self._status_error(401)
        with patch("aimandshoot.providers.router._build_client", return_value=client):
            convo = ModelConversation(
                SONNET, config=RouterConfig(max_retries=1),
                provider="anthropic", api_key="k",
            )
            with pytest.raises(AuthError):
                convo.start("prompt")
