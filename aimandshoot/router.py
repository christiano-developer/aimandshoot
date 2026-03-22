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
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Optional

import anthropic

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
    SONNET: {"input": 3.00, "output": 15.00},
    OPUS: {"input": 15.00, "output": 75.00},
}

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


@dataclass
class RouterConfig:
    """Optional overrides."""

    max_tokens: int = 4096
    temperature: float = 1.0
    max_retries: int = MAX_RETRIES
    base_backoff: float = BASE_BACKOFF
    timeout: float = 120.0
    system_prompt: Optional[str] = None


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
        prompt_text:       The assembled prompt string.
        model:             One of SONNET or OPUS.
        config:            Optional router configuration overrides.
        api_key:           Anthropic API key (provider=anthropic only).
        provider:          "anthropic" or "vertex".
        vertex_project_id: GCP project ID (provider=vertex only).
        vertex_region:     GCP region, default "global" (provider=vertex only).

    Returns:
        RouterResponse with response text and billing metadata.

    Raises:
        RouterError: If all retries exhausted or config is invalid.
        ValueError:  If model is not recognised.
    """
    if model not in VALID_MODELS:
        raise ValueError(f"Unknown model '{model}'. Must be one of: {VALID_MODELS}")

    if config is None:
        config = RouterConfig()

    resolved_provider = _resolve_provider(provider)
    client = _build_client(resolved_provider, api_key, vertex_project_id, vertex_region)

    messages = [{"role": "user", "content": prompt_text}]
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

            response = client.messages.create(**kwargs)
            text = _extract_text(response)
            input_tokens = response.usage.input_tokens
            output_tokens = response.usage.output_tokens
            cost = _calculate_cost(model, input_tokens, output_tokens)

            return RouterResponse(
                text=text,
                model=model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cost=cost,
                retries=retries,
                stop_reason=response.stop_reason or "unknown",
                provider=resolved_provider,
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


def calculate_cost(model: str, input_tokens: int, output_tokens: int) -> float:
    return _calculate_cost(model, input_tokens, output_tokens)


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
        if p not in ("anthropic", "vertex"):
            raise RouterError(
                f"Unknown provider '{explicit}'. Use 'anthropic' or 'vertex'."
            )
        return p

    env = os.environ.get("PROVIDER", "").lower()

    if explicit == "mock" or env == "mock":
        return "mock"

    if env in ("anthropic", "vertex"):
        return env

    if os.environ.get("ANTHROPIC_API_KEY"):
        return "anthropic"

    if os.environ.get("VERTEX_PROJECT_ID"):
        return "vertex"

    raise RouterError(
        "Cannot determine provider. Set PROVIDER=anthropic or PROVIDER=vertex in .env, "
        "or set ANTHROPIC_API_KEY / VERTEX_PROJECT_ID."
    )


def _build_client(
    provider: str,
    api_key: Optional[str],
    vertex_project_id: Optional[str],
    vertex_region: Optional[str],
):
    """Construct the correct Anthropic client for the provider."""
    if provider == "anthropic":
        key = api_key or os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            raise RouterError(
                "provider=anthropic requires ANTHROPIC_API_KEY in .env or passed as api_key."
            )
        return anthropic.Anthropic(api_key=key)

    if provider == "mock":
        import os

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


def _extract_text(response) -> str:
    parts = []
    for block in response.content:
        if hasattr(block, "text"):
            parts.append(block.text)
    return "\n".join(parts)


def _calculate_cost(model: str, input_tokens: int, output_tokens: int) -> float:
    pricing = _PRICING.get(model)
    if not pricing:
        return 0.0
    input_cost = (input_tokens / 1_000_000) * pricing["input"]
    output_cost = (output_tokens / 1_000_000) * pricing["output"]
    return round(input_cost + output_cost, 8)


def _backoff(attempt: int, base: float, reason: str = "") -> None:
    delay = min(base * (2**attempt), MAX_BACKOFF)
    time.sleep(delay)