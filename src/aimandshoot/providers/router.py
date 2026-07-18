"""
router.py — Sends assembled prompts to Opus, Sonnet, or Gemini.

Supports providers, configured via .env or config.yaml:

  PROVIDER=anthropic   → uses Anthropic (default if ANTHROPIC_API_KEY set)
  PROVIDER=vertex      → uses AnthropicVertex with GCP project + region
  PROVIDER=google      → uses google-genai direct (GEMINI_API_KEY, or GOOGLE_API_KEY)
  PROVIDER=vertex-gemini → uses google-genai via Vertex

Vertex AI auth uses Google Application Default Credentials (ADC).
Run once on your machine: gcloud auth application-default login
No API key needed for Vertex.

Models:
    SONNET = "claude-sonnet-4-6"
    OPUS   = "claude-opus-4-6"
    GEMINI_3_5_FLASH = "gemini-3.5-flash"
    GEMINI_3_1_PRO = "gemini-3.1-pro-preview"

Pricing per million tokens (Gemini rates per ai.google.dev docs, 2026-07):
    Sonnet: $3.00 input  / $15.00 output
    Opus:   $15.00 input / $75.00 output
    Gemini 3.5 Flash: $1.50 input / $9.00 output / $0.15 cached read
    Gemini 3.1 Pro Preview: $2.00 input / $12.00 output / $0.20 cached read
        (≤200k-token prompts; aimandshoot prompts are ~6k so the higher
         >200k tier never applies)

Prompt caching:
    Anthropic — explicit cache_control blocks:
        Cache write: 25% more than normal input (one-time cost to store)
        Cache read:  90% less than normal input (paid on each cache hit)
        Minimum cacheable block: 1024 tokens
        Cache TTL: 5 minutes, reset on each hit
        Max cache breakpoints: 4 per request
    Gemini — implicit caching, on by default for 2.5+ models:
        No API surface to manage; hits require a byte-identical prompt
        PREFIX of ≥4,096 tokens, which is why cached_blocks are joined
        stable-first ahead of the dynamic text. Hits are reported in
        usage_metadata.cached_content_token_count and billed at the
        cached-read rate.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Optional

import anthropic

from ..log import get_logger

log = get_logger(__name__)

# ---------------------------------------------------------------------------
# Model identifiers
# ---------------------------------------------------------------------------

SONNET = "claude-sonnet-4-6"
OPUS = "claude-opus-4-6"
# Docs (2026-07): gemini-3.5-flash is the recommended agentic/coding model;
# 3.1 Pro has no stable alias yet — the served ID is the -preview one.
GEMINI_3_5_FLASH = "gemini-3.5-flash"
GEMINI_3_1_PRO = "gemini-3.1-pro-preview"

VALID_MODELS = {SONNET, OPUS, GEMINI_3_5_FLASH, GEMINI_3_1_PRO}

# Per-provider model menus: the recommended architect/builder pair and the
# full set of valid IDs. A session routes every call through ONE provider,
# so any model switch must stay within that provider's list.
PROVIDER_MODELS: dict[str, dict[str, object]] = {
    "anthropic": {"architect": OPUS, "builder": SONNET, "all": [OPUS, SONNET]},
    "vertex": {"architect": OPUS, "builder": SONNET, "all": [OPUS, SONNET]},
    "google": {
        "architect": GEMINI_3_1_PRO,
        "builder": GEMINI_3_5_FLASH,
        "all": [GEMINI_3_1_PRO, GEMINI_3_5_FLASH],
    },
    "vertex-gemini": {
        "architect": GEMINI_3_1_PRO,
        "builder": GEMINI_3_5_FLASH,
        "all": [GEMINI_3_1_PRO, GEMINI_3_5_FLASH],
    },
}

# ---------------------------------------------------------------------------
# Effort presets — how hard each model call works
# ---------------------------------------------------------------------------

# "high" additionally enables extended thinking where the provider supports
# it (Anthropic `thinking`, Gemini `thinking_config`).
EFFORT_PRESETS: dict[str, dict] = {
    "low": {"max_tokens": 2048, "thinking_budget": None},
    # A scaffolding turn (new files inline in task_result) routinely needs
    # >4K output tokens — 4096 at medium caused live MAX_TOKENS truncations.
    "medium": {"max_tokens": 8192, "thinking_budget": None},
    "high": {"max_tokens": 16384, "thinking_budget": 4096},
}


def effort_params(effort: str) -> dict:
    """Return {max_tokens, thinking_budget} for an effort preset.

    Unknown values fall back to "medium"."""
    return dict(EFFORT_PRESETS.get(effort, EFFORT_PRESETS["medium"]))

# ---------------------------------------------------------------------------
# Pricing (USD per million tokens)
# ---------------------------------------------------------------------------

_PRICING: dict[str, dict[str, float]] = {
    SONNET: {"input": 3.00, "output": 15.00, "cache_write": 3.75, "cache_read": 0.30},
    OPUS: {"input": 15.00, "output": 75.00, "cache_write": 18.75, "cache_read": 1.50},
    # Gemini implicit caching has no write premium — only a discounted read
    # rate for cached prefix tokens. ≤200k-token tier for 3.1 Pro Preview.
    GEMINI_3_5_FLASH: {"input": 1.50, "output": 9.00, "cache_read": 0.15},
    GEMINI_3_1_PRO: {"input": 2.00, "output": 12.00, "cache_read": 0.20},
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
    provider: str  # "anthropic" | "vertex" | "google" | "vertex-gemini" | "mock"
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
    # Extended-thinking token budget (effort "high"). None disables thinking.
    # Anthropic: sent as thinking={"type": "enabled", "budget_tokens": N};
    # Gemini: sent as thinking_config. Must be < max_tokens.
    thinking_budget: Optional[int] = None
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
      4. If GOOGLE_API_KEY is set → "google"
      5. If VERTEX_PROJECT_ID is set → "vertex"
      6. Raises RouterError

    Args:
        prompt_text:   The dynamic (uncached) portion of the prompt.
        model:         One of SONNET, OPUS, GEMINI_3_5_FLASH, or GEMINI_3_1_PRO.
        config:        Optional router configuration overrides.
        api_key:       Anthropic API key (provider=anthropic only).
        provider:      "anthropic", "vertex", "google", "vertex-gemini", or "mock".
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

    last_error: Optional[Exception] = None
    retries = 0

    if resolved_provider in ("google", "vertex-gemini"):
        from google.genai import types

        try:
            from google.genai.errors import APIError as GenAIError  # type: ignore
        except ImportError:

            class GenAIError(Exception):  # type: ignore
                pass

        full_prompt = prompt_text
        if cached_blocks:
            full_prompt = "".join(cached_blocks) + prompt_text

        for attempt in range(config.max_retries + 1):
            try:
                genai_config_kwargs = {
                    "max_output_tokens": config.max_tokens,
                    "temperature": config.temperature,
                }
                if config.system_prompt:
                    genai_config_kwargs["system_instruction"] = config.system_prompt
                # Thinking must be set explicitly: Gemini models default to
                # dynamic thinking, and thought tokens count toward
                # max_output_tokens — left on defaults, thinking can consume
                # the whole cap and truncate the visible answer.
                # budget None/0 → disabled; pro-class models cannot fully
                # disable thinking, so they get the documented 128 minimum.
                thinking_budget = config.thinking_budget or 0
                if thinking_budget == 0 and "pro" in model:
                    thinking_budget = 128
                genai_config_kwargs["thinking_config"] = types.ThinkingConfig(
                    thinking_budget=thinking_budget
                )

                response = client.models.generate_content(  # type: ignore
                    model=model,
                    contents=full_prompt,
                    config=types.GenerateContentConfig(**genai_config_kwargs),
                )

                text = response.text or ""
                input_tokens = 0
                output_tokens = 0
                cached_tokens = 0
                if response.usage_metadata:
                    input_tokens = (
                        getattr(response.usage_metadata, "prompt_token_count", 0) or 0
                    )
                    # Thought tokens are billed at the output rate but reported
                    # separately from candidates_token_count — sum both, or
                    # thinking usage goes uncounted (and unbudgeted).
                    output_tokens = (
                        getattr(response.usage_metadata, "candidates_token_count", 0)
                        or 0
                    ) + (
                        getattr(response.usage_metadata, "thoughts_token_count", 0)
                        or 0
                    )
                    # Implicit-cache hits (byte-identical stable prefix ≥4,096
                    # tokens). prompt_token_count INCLUDES cached tokens, so
                    # split them out to bill at the cached-read rate.
                    cached_tokens = (
                        getattr(
                            response.usage_metadata, "cached_content_token_count", 0
                        )
                        or 0
                    )
                    input_tokens = max(0, input_tokens - cached_tokens)

                cost = _calculate_cost(
                    model,
                    input_tokens,
                    output_tokens,
                    cache_read_tokens=cached_tokens,
                )

                stop_reason = "unknown"
                if response.candidates and hasattr(
                    response.candidates[0], "finish_reason"
                ):
                    sr = response.candidates[0].finish_reason
                    stop_reason = str(getattr(sr, "name", sr))

                return RouterResponse(
                    text=text,
                    model=model,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cost=cost,
                    retries=retries,
                    stop_reason=stop_reason,
                    provider=resolved_provider,
                    cache_read_tokens=cached_tokens,
                )

            except GenAIError as e:
                code = getattr(e, "code", None)
                if code == 429 or code in _RETRYABLE_STATUS:
                    last_error = e
                    retries += 1
                    if attempt < config.max_retries:
                        _backoff(attempt, config.base_backoff, reason=f"status_{code}")
                else:
                    raise RouterError(
                        f"Non-retryable API error {code}: {getattr(e, 'message', str(e))}"
                    ) from e
            except Exception as e:
                last_error = e
                retries += 1
                if attempt < config.max_retries:
                    _backoff(attempt, config.base_backoff, reason="unknown_error")

        raise RouterError(
            f"All {config.max_retries + 1} attempts to {model} ({resolved_provider}) failed. "
            f"Last error: {last_error}"
        ) from last_error

    else:
        # Build message content — with or without cache blocks
        effective_cached = (
            cached_blocks
            if (resolved_provider == "anthropic" and cached_blocks)
            else None
        )
        messages = [
            {"role": "user", "content": _build_content(prompt_text, effective_cached)}
        ]

        for attempt in range(config.max_retries + 1):
            try:
                kwargs: dict = {
                    "model": model,
                    "max_tokens": config.max_tokens,
                    "messages": messages,
                }
                if config.system_prompt:
                    kwargs["system"] = config.system_prompt
                if config.thinking_budget:
                    kwargs["thinking"] = {
                        "type": "enabled",
                        "budget_tokens": config.thinking_budget,
                    }
                # Enable cache headers for Anthropic provider
                if resolved_provider == "anthropic" and effective_cached:
                    kwargs["extra_headers"] = {
                        "anthropic-beta": "prompt-caching-2024-07-31"
                    }

                response = client.messages.create(**kwargs)  # type: ignore
                text = _extract_text(response)
                input_tokens = response.usage.input_tokens  # type: ignore
                output_tokens = response.usage.output_tokens  # type: ignore
                cache_write = (
                    getattr(response.usage, "cache_creation_input_tokens", 0) or 0  # type: ignore
                )
                cache_read = getattr(response.usage, "cache_read_input_tokens", 0) or 0  # type: ignore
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
                    stop_reason=response.stop_reason or "unknown",  # type: ignore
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
                            attempt,
                            config.base_backoff,
                            reason=f"status_{e.status_code}",
                        )
                else:
                    raise RouterError(
                        f"Non-retryable API error {e.status_code}: {e.message}"
                    ) from e

            except anthropic.APITimeoutError as e:
                last_error = e
                retries += 1
                if attempt < config.max_retries:
                    _backoff(attempt, config.base_backoff, reason="timeout")

            except anthropic.APIConnectionError as e:
                last_error = e
                retries += 1
                if attempt < config.max_retries:
                    _backoff(attempt, config.base_backoff, reason="connection_error")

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
        if p not in ("anthropic", "vertex", "mock", "google", "vertex-gemini"):
            raise RouterError(
                f"Unknown provider '{explicit}'. Use 'anthropic', 'vertex', 'mock', 'google', or 'vertex-gemini'."
            )
        return p

    env = os.environ.get("PROVIDER", "").lower()

    if env == "mock":
        return "mock"

    if env in ("anthropic", "vertex", "google", "vertex-gemini"):
        return env

    if os.environ.get("ANTHROPIC_API_KEY"):
        return "anthropic"

    # GEMINI_API_KEY is the docs-standard variable; GOOGLE_API_KEY kept for back-compat.
    if os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"):
        return "google"

    if os.environ.get("VERTEX_PROJECT_ID"):
        return "vertex"

    raise RouterError(
        "Cannot determine provider. Set PROVIDER=anthropic, PROVIDER=vertex, PROVIDER=google, PROVIDER=vertex-gemini "
        "or PROVIDER=mock in .env, or set ANTHROPIC_API_KEY / GEMINI_API_KEY / VERTEX_PROJECT_ID."
    )


def _build_client(
    provider: str,
    api_key: Optional[str],
    vertex_project_id: Optional[str],
    vertex_region: Optional[str],
    timeout: float = 120.0,
):
    """Construct the correct client for the provider."""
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
            from pathlib import Path

            from ..state.plan_store import PlanStore

            root = Path(os.environ.get("MOCK_PROJECT_ROOT", "."))
            _ps = PlanStore(root)
        except Exception:
            pass
        return SmartMockClient(plan_store=_ps)

    if provider in ("google", "vertex-gemini"):
        try:
            from google import genai
        except ImportError:
            raise RouterError(
                'google-genai not available. Run: pip install "aimandshoot[gemini]"'
            )

        if provider == "google":
            key = (
                api_key
                or os.environ.get("GEMINI_API_KEY")
                or os.environ.get("GOOGLE_API_KEY")
            )
            if not key:
                raise RouterError(
                    "provider=google requires GEMINI_API_KEY (or GOOGLE_API_KEY) "
                    "in .env or passed as api_key."
                )
            return genai.Client(api_key=key)
        else:
            project = vertex_project_id or os.environ.get("VERTEX_PROJECT_ID")
            region = vertex_region or os.environ.get("VERTEX_REGION")
            kwargs: dict = {"vertexai": True}
            if project:
                kwargs["project"] = project
            if region:
                kwargs["location"] = region
            return genai.Client(**kwargs)  # type: ignore

    # provider == "vertex"
    try:
        from anthropic import AnthropicVertex  # type: ignore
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
        # Skip thinking/redacted-thinking blocks (extended thinking enabled);
        # only text blocks carry the model's answer.
        if getattr(block, "type", "text") != "text":
            continue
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
