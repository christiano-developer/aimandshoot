"""
test_router.py — Tests for cost calculation, provider resolution,
prompt caching content builder, and model routing logic.

Cost accuracy is critical for production — these tests validate the
pricing math against known Anthropic pricing as of 2026-03.
"""

from __future__ import annotations

import os
from unittest.mock import MagicMock, patch

import pytest

from aimandshoot.providers.router import (
    CACHE_MIN_TOKENS,
    OPUS,
    SONNET,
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
    """Validates pricing math against Anthropic's published rates."""

    def test_sonnet_input_only(self):
        # Sonnet: $3.00 per million input tokens
        cost = _calculate_cost(SONNET, 1_000_000, 0)
        assert abs(cost - 3.00) < 0.001

    def test_sonnet_output_only(self):
        # Sonnet: $15.00 per million output tokens
        cost = _calculate_cost(SONNET, 0, 1_000_000)
        assert abs(cost - 15.00) < 0.001

    def test_opus_input_only(self):
        # Opus: $15.00 per million input tokens
        cost = _calculate_cost(OPUS, 1_000_000, 0)
        assert abs(cost - 15.00) < 0.001

    def test_opus_output_only(self):
        # Opus: $75.00 per million output tokens
        cost = _calculate_cost(OPUS, 0, 1_000_000)
        assert abs(cost - 75.00) < 0.001

    def test_combined_sonnet_cost(self):
        # Typical turn: 4000 input, 2000 output
        cost = _calculate_cost(SONNET, 4000, 2000)
        expected = (4000 / 1_000_000) * 3.00 + (2000 / 1_000_000) * 15.00
        assert abs(cost - expected) < 1e-6

    def test_combined_opus_cost(self):
        cost = _calculate_cost(OPUS, 4000, 2000)
        expected = (4000 / 1_000_000) * 15.00 + (2000 / 1_000_000) * 75.00
        assert abs(cost - expected) < 1e-6

    def test_sonnet_cache_write_cost(self):
        # Cache write: $3.75 per million tokens for Sonnet
        cost = _calculate_cost(SONNET, 0, 0, cache_write_tokens=1_000_000)
        assert abs(cost - 3.75) < 0.001

    def test_sonnet_cache_read_cost(self):
        # Cache read: $0.30 per million tokens for Sonnet (90% savings)
        cost = _calculate_cost(SONNET, 0, 0, cache_read_tokens=1_000_000)
        assert abs(cost - 0.30) < 0.001

    def test_opus_cache_write_cost(self):
        cost = _calculate_cost(OPUS, 0, 0, cache_write_tokens=1_000_000)
        assert abs(cost - 18.75) < 0.001

    def test_opus_cache_read_cost(self):
        cost = _calculate_cost(OPUS, 0, 0, cache_read_tokens=1_000_000)
        assert abs(cost - 1.50) < 0.001

    def test_unknown_model_returns_zero(self):
        cost = _calculate_cost("unknown-model-v99", 1000, 1000)
        assert cost == 0.0

    def test_zero_tokens_zero_cost(self):
        assert _calculate_cost(SONNET, 0, 0) == 0.0
        assert _calculate_cost(OPUS, 0, 0) == 0.0


class TestCacheSavings:
    """Validates that caching produces real savings vs. normal input."""

    def test_sonnet_cache_read_is_90_pct_cheaper(self):
        normal = _calculate_cost(SONNET, 10_000, 0)
        cached = _calculate_cost(SONNET, 0, 0, cache_read_tokens=10_000)
        savings_pct = (1 - cached / normal) * 100
        assert savings_pct >= 89, f"Cache savings only {savings_pct:.1f}%"

    def test_opus_cache_read_is_90_pct_cheaper(self):
        normal = _calculate_cost(OPUS, 10_000, 0)
        cached = _calculate_cost(OPUS, 0, 0, cache_read_tokens=10_000)
        savings_pct = (1 - cached / normal) * 100
        assert savings_pct >= 89, f"Cache savings only {savings_pct:.1f}%"

    def test_cache_write_is_25_pct_more_expensive(self):
        """Cache write should cost 25% more than normal input (one-time cost)."""
        for model in (SONNET, OPUS):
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

    @patch.dict(os.environ, {"PROVIDER": "", "ANTHROPIC_API_KEY": "", "VERTEX_PROJECT_ID": "my-proj"}, clear=False)
    def test_fallback_to_vertex(self):
        assert _resolve_provider(None) == "vertex"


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
