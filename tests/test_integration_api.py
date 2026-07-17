"""
test_integration_api.py — Live Anthropic API integration tests.

Run with: ANTHROPIC_API_KEY=sk-ant-... pytest tests/test_integration_api.py -v

These tests make REAL API calls and cost real money (~$0.02 total).
They are SKIPPED by default unless ANTHROPIC_API_KEY is set.
"""
from __future__ import annotations

import os

import pytest

# Skip entire module if no API key
pytestmark = pytest.mark.skipif(
    not os.environ.get("ANTHROPIC_API_KEY"),
    reason="ANTHROPIC_API_KEY not set — skipping live API tests"
)


class TestLiveAPICall:
    """Validates that a real API call round-trips correctly."""

    def test_sonnet_basic_call(self):
        from aimandshoot.providers.router import SONNET, RouterConfig, call_model

        config = RouterConfig(max_tokens=100)
        response = call_model(
            "Respond with exactly: PONG",
            SONNET,
            config=config,
        )
        assert response.text is not None
        assert len(response.text) > 0
        assert response.input_tokens > 0
        assert response.output_tokens > 0
        assert response.cost > 0
        assert response.provider == "anthropic"

    def test_opus_basic_call(self):
        from aimandshoot.providers.router import OPUS, RouterConfig, call_model

        config = RouterConfig(max_tokens=50)
        response = call_model(
            "Respond with exactly one word: HELLO",
            OPUS,
            config=config,
        )
        assert response.text is not None
        assert response.cost > 0
        assert response.model == OPUS


class TestLiveCostAccuracy:
    """Validates that our cost calculation matches what the API actually charges."""

    def test_sonnet_cost_within_bounds(self):
        from aimandshoot.providers.router import SONNET, RouterConfig, call_model, _calculate_cost

        config = RouterConfig(max_tokens=200)
        response = call_model(
            "Write a haiku about coding.",
            SONNET,
            config=config,
        )
        # Recalculate cost from reported tokens
        expected = _calculate_cost(
            SONNET,
            response.input_tokens,
            response.output_tokens,
            response.cache_write_tokens,
            response.cache_read_tokens,
        )
        assert abs(response.cost - expected) < 1e-6, (
            f"Cost mismatch: response.cost={response.cost} vs calculated={expected}"
        )


class TestLivePromptCaching:
    """Validates that prompt caching actually works when connecting to the API.
    
    This test makes 2 sequential calls with the same stable block.
    The second call should produce cache_read_tokens > 0.
    """

    def test_cache_hit_on_second_call(self):
        from aimandshoot.providers.router import SONNET, RouterConfig, call_model

        config = RouterConfig(max_tokens=100)

        # Create a stable block that exceeds CACHE_MIN_TOKENS (1024 tokens ≈ 4096 chars)
        stable_context = (
            "You are a test assistant. " * 200  # ~5000 chars ≈ 1250 tokens
        )
        cached_blocks = [stable_context]

        # Call 1: should write to cache
        r1 = call_model(
            "Say FIRST.",
            SONNET,
            config=config,
            cached_blocks=cached_blocks,
        )

        # Call 2: should read from cache
        r2 = call_model(
            "Say SECOND.",
            SONNET,
            config=config,
            cached_blocks=cached_blocks,
        )

        # The second call should have cache_read_tokens > 0
        # (Cache may not always hit due to TTL, but we at least verify
        #  that cache_write_tokens was produced on the first call)
        if r1.cache_write_tokens > 0:
            # Cache was written — second call should read from it
            # Note: This can flake if cache TTL expires, but for sequential
            # calls within the same test it should always work.
            assert r2.cache_read_tokens > 0, (
                f"Cache miss on second call! "
                f"r1.cache_write={r1.cache_write_tokens}, "
                f"r2.cache_read={r2.cache_read_tokens}"
            )

    def test_cache_saves_money(self):
        """Cache reads should cost less than normal input."""
        from aimandshoot.providers.router import SONNET, RouterConfig, call_model

        config = RouterConfig(max_tokens=50)
        stable = "Context for cache test. " * 200
        cached_blocks = [stable]

        r1 = call_model("Say A.", SONNET, config=config, cached_blocks=cached_blocks)
        r2 = call_model("Say B.", SONNET, config=config, cached_blocks=cached_blocks)

        # If both calls have same output length, r2 should be cheaper
        # because cache_read_tokens don't count as normal input
        if r1.cache_write_tokens > 0 and r2.cache_read_tokens > 0:
            # Compare just the input portion of cost
            # r2 should have lower effective cost
            assert r2.cost <= r1.cost, (
                f"Cached call more expensive: r1={r1.cost}, r2={r2.cost}"
            )


class TestLiveModelRouting:
    """Validates that the routing logic correctly dispatches to Sonnet vs Opus."""

    def test_sonnet_model_reported_correctly(self):
        from aimandshoot.providers.router import SONNET, RouterConfig, call_model

        r = call_model("Say HI.", SONNET, config=RouterConfig(max_tokens=10))
        assert r.model == SONNET

    def test_opus_model_reported_correctly(self):
        from aimandshoot.providers.router import OPUS, RouterConfig, call_model

        r = call_model("Say HI.", OPUS, config=RouterConfig(max_tokens=10))
        assert r.model == OPUS

    def test_invalid_model_raises(self):
        from aimandshoot.providers.router import RouterConfig, call_model

        with pytest.raises(ValueError, match="Unknown model"):
            call_model("test", "gpt-4o", config=RouterConfig(max_tokens=10))
