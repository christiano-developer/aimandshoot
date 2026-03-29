"""
router.py — Sends assembled prompts to Opus or Sonnet.

Supports two providers, configured via .env or config.yaml:

  PROVIDER=anthropic   → uses AnthropicVertex (default if ANTHROPIC_API_KEY set)
  PROVIDER=vertex      → uses AnthropicVertex with GCP project + region

Vertex AI auth uses Google Application Default Credentials (ADC).
Run once on your machine: gcloud auth application-default login
No API key needed for Vertex.

Models (same IDs on both providers):
    SONNET = "claude-sonnet-4-6"
    OPUS   = "claude-opus-4-6"

Pricing per million tokens (Anthropic direct / Vertex global — same price):
    Sonnet: $3.00 input  / $15.00 output
    Opus:   $15.00 input / $75.00 output

Prompt caching (Anthropic only):
    Cache write: 25% more than normal input (one-time cost to store)
    Cache read:  90% less than normal input (paid on each cache hit)
    Minimum cacheable block: 1024 tokens
    Cache TTL: 5 minutes, reset on each hit
    Max cache breakpoints: 4 per request
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Optional

import anthropic

from .log import get_logger

log = get_logger(__name__)

# ---------------------------------------------------------------------------
# Model identifiers (same on both providers)
# ---------------------------------------------------------------------------

SONNET = "claude-sonnet-4-6"
OPUS = "claude-opus-4-6"

VALID_MODELS = {SONNET, OPUS}

# ---------------------------------------------------------------------------
# Pricing (USD per million tokens)
# ---------------------------------------------------------------------------

_PRICING: dict[str, dict[str, float]] = {
    SONNET: {"input": 3.00, "output": 15.00, "cache_write": 3.75, "cache_read": 0.30},
    OPUS: {"input": 15.00, "output": 75.00, "cache_write": 18.75, "cache_read": 1.50},
}

# Minimum tokens for a block to be eligible for caching
CACHE_MIN_TOKENS = 1024

# ---------------------------------------------------------------------------
# Retry configuration
# ---------------------------------------------------------------------------

MAX_RETRIES = 4
BASE_BACKOFF = 2.0
MAX_BACKOFF = 60.0

_RETRYABLE_STATUS = {429, 500, 502, 503, 529}

# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


@dataclass
class RouterResponse:
    """Result of one model call."""

    text: str
    model: str
    input_tokens: int
    output_tokens: int
    cost: float
    retries: int
    stop_reason: str
    provider: str  # "anthropic" | "vertex"
    cache_write_tokens: int = 0  # tokens written to cache this request
    cache_read_tokens: int = 0  # tokens read from cache this request


@dataclass
class RouterConfig:
    """Optional overrides."""

    max_tokens: int = 4096
    temperature: float = 1.0
    max_retries: int = MAX_RETRIES
    base_backoff: float = BASE_BACKOFF
    timeout: float = 120.0
    system_prompt: Optional[str] = None
    # Prompt caching (Anthropic only).
    # List of text strings to mark as cached breakpoints, in order.
    # Each string is sent as a separate content block with cache_control.
    # The final string (dynamic part) is sent without cache_control.
    # Example: cached_blocks=["stable prefix", "semi-stable middle"]
    #          dynamic_text is sent as the last uncached block.
    cached_blocks: Optional[list] = None


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class RouterError(Exception):
    """Raised when all retries are exhausted or an unrecoverable error occurs."""


class BudgetExceededError(RouterError):
    """Raised when session cost would exceed the configured budget."""


# _MockClient replaced by SmartMockClient in mock_runner.py


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def call_model(
    prompt_text: str,
    model: str,
    config: Optional[RouterConfig] = None,
    # Anthropic direct
    api_key: Optional[str] = None,
    # Vertex AI
    provider: Optional[str] = None,
    vertex_project_id: Optional[str] = None,
    vertex_region: Optional[str] = None,
    # Prompt caching — Anthropic only
    cached_blocks: Optional[list] = None,
) -> RouterResponse:
    """
    Send a prompt to the specified model and return the response.

    Provider resolution order:
      1. Explicit `provider` argument
      2. PROVIDER env var
      3. If ANTHROPIC_API_KEY is set → "anthropic"
      4. If VERTEX_PROJECT_ID is set → "vertex"
      5. Raises RouterError

    Args:
        prompt_text:   The dynamic (uncached) portion of the prompt.
        model:         One of SONNET or OPUS.
        config:        Optional router configuration overrides.
        api_key:       Anthropic API key (provider=anthropic only).
        provider:      "anthropic", "vertex", or "mock".
        cached_blocks: List of stable text strings to send as cached content
                       blocks before prompt_text. Each block gets a
                       cache_control breakpoint. Anthropic only — ignored
                       for other providers. Blocks under CACHE_MIN_TOKENS
                       are sent without cache_control silently.

    Returns:
        RouterResponse with response text, billing metadata, and cache stats.

    Raises:
        RouterError: If all retries exhausted or config is invalid.
        ValueError:  If model is not recognised.
    """
    if model not in VALID_MODELS:
        raise ValueError(f"Unknown model '{model}'. Must be one of: {VALID_MODELS}")

    if config is None:
        config = RouterConfig()

    resolved_provider = _resolve_provider(provider)
    client = _build_client(
        resolved_provider,
        api_key,
        vertex_project_id,
        vertex_region,
        timeout=config.timeout,
    )

    # Build message content — with or without cache blocks
    effective_cached = (
        cached_blocks if (resolved_provider == "anthropic" and cached_blocks) else None
    )
    messages = [
        {"role": "user", "content": _build_content(prompt_text, effective_cached)}
    ]

    last_error: Optional[Exception] = None
    retries = 0

    for attempt in range(config.max_retries + 1):
        try:
            kwargs: dict = {
                "model": model,
                "max_tokens": config.max_tokens,
                "messages": messages,
            }
            if config.system_prompt:
                kwargs["system"] = config.system_prompt
            # Enable cache headers for Anthropic provider
            if resolved_provider == "anthropic" and effective_cached:
                kwargs["extra_headers"] = {
                    "anthropic-beta": "prompt-caching-2024-07-31"
                }

            response = client.messages.create(**kwargs)
            text = _extract_text(response)
            input_tokens = response.usage.input_tokens
            output_tokens = response.usage.output_tokens
            cache_write = getattr(response.usage, "cache_creation_input_tokens", 0) or 0
            cache_read = getattr(response.usage, "cache_read_input_tokens", 0) or 0
            cost = _calculate_cost(
                model, input_tokens, output_tokens, cache_write, cache_read
            )

            return RouterResponse(
                text=text,
                model=model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cost=cost,
                retries=retries,
                stop_reason=response.stop_reason or "unknown",
                provider=resolved_provider,
                cache_write_tokens=cache_write,
                cache_read_tokens=cache_read,
            )

        except anthropic.RateLimitError as e:
            last_error = e
            retries += 1
            if attempt < config.max_retries:
                _backoff(attempt, config.base_backoff, reason="rate_limit")

        except anthropic.APIStatusError as e:
            if e.status_code in _RETRYABLE_STATUS:
                last_error = e
                retries += 1
                if attempt < config.max_retries:
                    _backoff(
                        attempt, config.base_backoff, reason=f"status_{e.status_code}"
                    )
            else:
                raise RouterError(
                    f"Non-retryable API error {e.status_code}: {e.message}"
                ) from e

        except anthropic.APIConnectionError as e:
            last_error = e
            retries += 1
            if attempt < config.max_retries:
                _backoff(attempt, config.base_backoff, reason="connection_error")

        except anthropic.APITimeoutError as e:
            last_error = e
            retries += 1
            if attempt < config.max_retries:
                _backoff(attempt, config.base_backoff, reason="timeout")

    raise RouterError(
        f"All {config.max_retries + 1} attempts to {model} ({resolved_provider}) failed. "
        f"Last error: {last_error}"
    ) from last_error


def calculate_cost(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_write_tokens: int = 0,
    cache_read_tokens: int = 0,
) -> float:
    return _calculate_cost(
        model, input_tokens, output_tokens, cache_write_tokens, cache_read_tokens
    )


def estimate_prompt_cost(
    model: str, estimated_input_tokens: int, max_output_tokens: int = 2000
) -> float:
    return _calculate_cost(model, estimated_input_tokens, max_output_tokens)


# ---------------------------------------------------------------------------
# Provider resolution and client construction
# ---------------------------------------------------------------------------


def _resolve_provider(explicit: Optional[str]) -> str:
    """Determine which provider to use."""
    if explicit:
        p = explicit.lower()
        if p not in ("anthropic", "vertex", "mock"):
            raise RouterError(
                f"Unknown provider '{explicit}'. Use 'anthropic', 'vertex', or 'mock'."
            )
        return p

    env = os.environ.get("PROVIDER", "").lower()

    if env == "mock":
        return "mock"

    if env in ("anthropic", "vertex"):
        return env

    if os.environ.get("ANTHROPIC_API_KEY"):
        return "anthropic"

    if os.environ.get("VERTEX_PROJECT_ID"):
        return "vertex"

    raise RouterError(
        "Cannot determine provider. Set PROVIDER=anthropic, PROVIDER=vertex, "
        "or PROVIDER=mock in .env, or set ANTHROPIC_API_KEY / VERTEX_PROJECT_ID."
    )


def _build_client(
    provider: str,
    api_key: Optional[str],
    vertex_project_id: Optional[str],
    vertex_region: Optional[str],
    timeout: float = 120.0,
):
    """Construct the correct Anthropic client for the provider."""
    if provider == "anthropic":
        key = api_key or os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            raise RouterError(
                "provider=anthropic requires ANTHROPIC_API_KEY in .env or passed as api_key."
            )
        return anthropic.Anthropic(api_key=key, timeout=timeout)

    if provider == "mock":
        mode = os.environ.get("MOCK_MODE", "realistic").lower()
        if mode == "dumb":
            from .mock_runner import DumbMockClient

            return DumbMockClient()
        from .mock_runner import SmartMockClient

        _ps = None
        try:
            from .plan_store import PlanStore

            root = os.environ.get("MOCK_PROJECT_ROOT", ".")
            _ps = PlanStore(root)
        except Exception:
            pass
        return SmartMockClient(plan_store=_ps)

    # provider == "vertex"
    try:
        from anthropic import AnthropicVertex
    except ImportError:
        raise RouterError("AnthropicVertex not available. Run: pip install anthropic")

    project = vertex_project_id or os.environ.get("VERTEX_PROJECT_ID")
    if not project:
        raise RouterError(
            "provider=vertex requires VERTEX_PROJECT_ID in .env or passed as vertex_project_id."
        )

    region = vertex_region or os.environ.get("VERTEX_REGION", "global")

    return AnthropicVertex(project_id=project, region=region)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _build_content(dynamic_text: str, cached_blocks: Optional[list]) -> list | str:
    """
    Build the message content for a request.

    If cached_blocks is None or empty, returns a plain string (no caching).
    Otherwise returns a list of content blocks — each cached block gets a
    cache_control breakpoint, the dynamic text is appended without one.
    Blocks under CACHE_MIN_TOKENS are included but without cache_control
    (the API would ignore it anyway).
    """
    if not cached_blocks:
        return dynamic_text

    content = []
    for block_text in cached_blocks:
        if not block_text or not block_text.strip():
            continue
        estimated = len(block_text) // 4  # 1 token ≈ 4 chars
        block: dict = {"type": "text", "text": block_text}
        if estimated >= CACHE_MIN_TOKENS:
            block["cache_control"] = {"type": "ephemeral"}
        content.append(block)

    # Dynamic text — no cache_control
    if dynamic_text and dynamic_text.strip():
        content.append({"type": "text", "text": dynamic_text})

    # Fall back to plain string if nothing was built
    return content if content else dynamic_text


def _extract_text(response) -> str:
    parts = []
    for block in response.content:
        if hasattr(block, "text"):
            parts.append(block.text)
    return "\n".join(parts)


def _calculate_cost(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_write_tokens: int = 0,
    cache_read_tokens: int = 0,
) -> float:
    pricing = _PRICING.get(model)
    if not pricing:
        return 0.0
    # Normal input tokens exclude cache tokens (API reports them separately)
    input_cost = (input_tokens / 1_000_000) * pricing["input"]
    output_cost = (output_tokens / 1_000_000) * pricing["output"]
    cache_write_cost = (cache_write_tokens / 1_000_000) * pricing.get("cache_write", 0)
    cache_read_cost = (cache_read_tokens / 1_000_000) * pricing.get("cache_read", 0)
    return round(input_cost + output_cost + cache_write_cost + cache_read_cost, 8)


def _backoff(attempt: int, base: float, reason: str = "") -> None:
    delay = min(base * (2**attempt), MAX_BACKOFF)
    time.sleep(delay)
