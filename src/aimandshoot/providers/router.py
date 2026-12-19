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

Models (defaults per provider live in PROVIDER_MODELS):
    SONNET            = "claude-sonnet-5-5"   (Anthropic / Vertex builder)
    OPUS              = "claude-opus-4-6"     (Anthropic / Vertex architect)
    SONNET_4_6        = "claude-sonnet-4-6"   (previous builder, still accepted)
    GEMINI_4_CARBON   = "gemini-4-carbon"     (Gemini architect)
    GEMINI_4_HYDROGEN = "gemini-4-hydrogen"   (Gemini builder)
    GEMINI_3_1_PRO    = "gemini-3.1-pro-preview", GEMINI_3_5_FLASH = "gemini-3.5-flash"
                        (previous Gemini pair, still accepted)

Pricing per million tokens (first-party list prices, checked 2026-12; Claude
on Vertex AI is billed by Google and may differ):
    Sonnet 5.5: $2.00 in / $10.00 out / $2.50 cache write / $0.10 cache read
    Sonnet 4.6: $3.00 in / $15.00 out / $3.75 cache write / $0.30 cache read
    Opus 4.6:   $5.00 in / $25.00 out / $6.25 cache write / $0.50 cache read
    Gemini 4 Carbon:   $4.00 in / $20.00 out / $0.20 cached read
    Gemini 4 Hydrogen: $1.50 in / $7.50 out  / $0.075 cached read
    Gemini 3.5 Flash:  $1.50 in / $9.00 out  / $0.15 cached read
    Gemini 3.1 Pro Preview: $2.00 in / $12.00 out / $0.20 cached read (≤200k)

Prompt caching:
    Claude (provider anthropic AND vertex) — cache_control breakpoints:
        Each stable cached_block gets an explicit {"type": "ephemeral"}
        breakpoint once the cumulative prefix reaches the model's minimum
        (512 tokens on Sonnet 5.5, 1024 on Sonnet 4.6, 4096 on Opus 4.6 —
        shorter prefixes are silently not cached). ModelConversation also
        sets top-level automatic caching so each tool-loop request reads
        the growing history written by the one before it. No beta header:
        prompt caching is GA on both the Anthropic API and Vertex AI.
        Writes cost 1.25x input, reads 0.1x (0.05x on Sonnet 5.5); 5-minute
        TTL refreshed on every hit.
    Gemini — implicit caching, on by default for 2.5+ models:
        No API surface; a hit needs a byte-identical prompt PREFIX of
        ≥4,096 tokens, which is why cached_blocks are joined stable-first
        ahead of the dynamic text and the system instruction / tool list
        are kept deterministic. Gemini 4 models support ONLY implicit
        caching. For Gemini 3 / 2.5 models, ModelConversation additionally
        creates an explicit context cache (system instruction + tools +
        stable blocks, short TTL) so every tool-loop request is a
        guaranteed hit; if the cache can't be created or expires, the
        conversation falls back to the inline prefix. Hits are reported in
        usage_metadata.cached_content_token_count and billed at the
        cached-read rate.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Optional

import anthropic

from ..log import get_logger

log = get_logger(__name__)

# ---------------------------------------------------------------------------
# Model identifiers
# ---------------------------------------------------------------------------

# Claude IDs are the same on the Anthropic API and on Vertex AI (Claude 4.6
# and later use the bare first-party ID there).
SONNET = "claude-sonnet-5-5"  # current Sonnet: default builder
OPUS = "claude-opus-4-6"  # default architect (set architect_model to change)
SONNET_4_6 = "claude-sonnet-4-6"  # previous builder default, still accepted

# Gemini (docs, 2026-12): Gemini 4 Carbon is the strongest reasoning model,
# Gemini 4 Hydrogen the default general-purpose model for everyday coding and
# tool-using agents. The 3.x pair stays valid for existing configs:
# gemini-3.5-flash requests are now served by gemini-3.6-flash.
GEMINI_4_CARBON = "gemini-4-carbon"
GEMINI_4_HYDROGEN = "gemini-4-hydrogen"
GEMINI_3_5_FLASH = "gemini-3.5-flash"
GEMINI_3_1_PRO = "gemini-3.1-pro-preview"

VALID_MODELS = {
    SONNET,
    OPUS,
    SONNET_4_6,
    GEMINI_4_CARBON,
    GEMINI_4_HYDROGEN,
    GEMINI_3_5_FLASH,
    GEMINI_3_1_PRO,
}

# Per-provider model menus: the recommended architect/builder pair and the
# full set of valid IDs. A session routes every call through ONE provider,
# so any model switch must stay within that provider's list.
_CLAUDE_MENU: dict[str, object] = {
    "architect": OPUS,
    "builder": SONNET,
    "all": [OPUS, SONNET, SONNET_4_6],
}
_GEMINI_MENU: dict[str, object] = {
    "architect": GEMINI_4_CARBON,
    "builder": GEMINI_4_HYDROGEN,
    "all": [GEMINI_4_CARBON, GEMINI_4_HYDROGEN, GEMINI_3_1_PRO, GEMINI_3_5_FLASH],
}
PROVIDER_MODELS: dict[str, dict[str, object]] = {
    "anthropic": dict(_CLAUDE_MENU),
    "vertex": dict(_CLAUDE_MENU),
    "google": dict(_GEMINI_MENU),
    "vertex-gemini": dict(_GEMINI_MENU),
}

# Claude models whose thinking is always on: `budget_tokens` and
# thinking={"type": "disabled"} are rejected with a 400, and depth is set
# with output_config.effort instead.
_CLAUDE_ALWAYS_THINKING = {SONNET}

# Gemini models configured with the thinking_level enum (not thinking_budget)
# and without sampling parameters (temperature/top_p/top_k are ignored or
# rejected). Carbon tops out at "high".
_GEMINI_THINKING_LEVEL = {GEMINI_4_CARBON, GEMINI_4_HYDROGEN}

# Gemini models that support explicit context caching (caches.create).
# Gemini 4 models do not — implicit caching is their only cache.
_GEMINI_EXPLICIT_CACHE = {GEMINI_3_1_PRO, GEMINI_3_5_FLASH}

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
    SONNET: {"input": 2.00, "output": 10.00, "cache_write": 2.50, "cache_read": 0.10},
    SONNET_4_6: {"input": 3.00, "output": 15.00, "cache_write": 3.75, "cache_read": 0.30},
    OPUS: {"input": 5.00, "output": 25.00, "cache_write": 6.25, "cache_read": 0.50},
    # Gemini caching has no write premium — only a discounted read rate for
    # cached prefix tokens (implicit, or explicit cache hits; explicit-cache
    # storage is billed per hour by Google and is not tracked here).
    GEMINI_4_CARBON: {"input": 4.00, "output": 20.00, "cache_read": 0.20},
    GEMINI_4_HYDROGEN: {"input": 1.50, "output": 7.50, "cache_read": 0.075},
    GEMINI_3_5_FLASH: {"input": 1.50, "output": 9.00, "cache_read": 0.15},
    GEMINI_3_1_PRO: {"input": 2.00, "output": 12.00, "cache_read": 0.20},
}

# Minimum cacheable PREFIX (tokens) when the model has no entry below.
CACHE_MIN_TOKENS = 1024

# Per-model minimum cacheable prefix for Claude. A cache_control marker on a
# shorter prefix is accepted but silently writes nothing.
_CLAUDE_CACHE_MIN_TOKENS = {SONNET: 512, SONNET_4_6: 1024, OPUS: 4096}

# Explicit cache breakpoints we place ourselves. The API allows 4 per
# request; ModelConversation adds one more via top-level automatic caching.
_MAX_EXPLICIT_BREAKPOINTS = 3

# Providers that take Claude cache_control breakpoints.
_CLAUDE_CACHING_PROVIDERS = ("anthropic", "vertex")

# Gemini explicit context cache (Gemini 3 / 2.5 only). The TTL bounds storage
# billing if a conversation is abandoned without close(); a builder turn's
# tool loop normally finishes well inside it.
GEMINI_EXPLICIT_CACHE_TTL = "600s"
GEMINI_EXPLICIT_CACHE_MIN_TOKENS = 4096


def cache_min_tokens(model: Optional[str]) -> int:
    """Minimum cacheable prefix, in tokens, for a Claude model."""
    return _CLAUDE_CACHE_MIN_TOKENS.get(model or "", CACHE_MIN_TOKENS)

# ---------------------------------------------------------------------------
# Retry configuration
# ---------------------------------------------------------------------------

MAX_RETRIES = 4
BASE_BACKOFF = 2.0
MAX_BACKOFF = 60.0

_RETRYABLE_STATUS = {429, 500, 502, 503, 529}

# Statuses with which Gemini rejects a request naming an expired, deleted or
# incompatible explicit cache; the conversation then drops the cache.
_GEMINI_CACHE_REJECT_STATUS = {400, 403, 404}

# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


@dataclass
class ToolCall:
    """One tool invocation requested by the model."""

    id: str  # provider call id (Anthropic tool_use id; may be "" for Gemini)
    name: str
    input: dict


@dataclass
class ToolResultMessage:
    """The orchestrator's answer to one ToolCall, sent back to the model."""

    tool_call_id: str
    name: str
    output: str
    is_error: bool = False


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
    # Tool calls the model requested this turn (native function calling).
    # Non-empty ⇒ the caller must answer via ModelConversation.send_tool_results.
    tool_calls: list = field(default_factory=list)


@dataclass
class RouterConfig:
    """Optional overrides."""

    max_tokens: int = 4096
    temperature: float = 1.0
    max_retries: int = MAX_RETRIES
    base_backoff: float = BASE_BACKOFF
    timeout: float = 120.0
    system_prompt: Optional[str] = None
    # Extended-thinking token budget (effort "high"). None disables thinking
    # where the model allows it. Claude 4.6: any budget turns on adaptive
    # thinking; Gemini 3.x: sent as thinking_config.thinking_budget (must be
    # < max_tokens); Sonnet 5.5 / Gemini 4: read only through _effort_level.
    thinking_budget: Optional[int] = None
    # Effort preset name ("low" | "medium" | "high"). Models whose thinking
    # can't be turned off (Sonnet 5.5, Gemini 4) take this as their effort /
    # thinking level. None → derived from thinking_budget: "high" when a
    # budget is set, else "low" (closest to "thinking off").
    effort: Optional[str] = None
    # Prompt caching (Claude on anthropic and vertex).
    # List of text strings to mark as cached breakpoints, in order.
    # Each string is sent as a separate content block with cache_control.
    # The final string (dynamic part) is sent without cache_control.
    # Example: cached_blocks=["stable prefix", "semi-stable middle"]
    #          dynamic_text is sent as the last uncached block.
    cached_blocks: Optional[list] = None
    # Native tool declarations ({name, description, input_schema} each — the
    # Anthropic shape; converted for Gemini). Only honoured by
    # ModelConversation; call_model ignores it.
    tools: Optional[list] = None


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class RouterError(Exception):
    """Raised when all retries are exhausted or an unrecoverable error occurs."""


class BudgetExceededError(RouterError):
    """Raised when session cost would exceed the configured budget."""


class AuthError(RouterError):
    """Raised on 401/403 — the credential is missing, expired, or rejected.

    Distinct from a plain RouterError because no amount of retrying or
    replanning fixes it: the run must stop and tell the human to fix the
    credential. (A live run once burned three retries plus an architect
    escalation on a 401 before quitting with the reason off-screen.)
    """


_AUTH_STATUS = {401, 403}


def _auth_hint(provider: str) -> str:
    """What to check, per provider — an auth error is a human's job to fix."""
    return {
        "anthropic": "Check ANTHROPIC_API_KEY in .env.aas.",
        "google": "Check GEMINI_API_KEY in .env.aas — it may be expired or revoked.",
        "vertex-gemini": "Refresh credentials: gcloud auth application-default login",
        "vertex": "Refresh credentials: gcloud auth application-default login",
    }.get(provider, "Check the provider credentials in .env.aas.")


def _api_error(code, message: str, provider: str) -> RouterError:
    """Build the right exception for a non-retryable API status."""
    if code in _AUTH_STATUS:
        return AuthError(
            f"Authentication failed ({code}): {message}  {_auth_hint(provider)}"
        )
    return RouterError(f"Non-retryable API error {code}: {message}")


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
    # Prompt caching — Claude (anthropic / vertex); Gemini joins them first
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
        model:         Any ID in VALID_MODELS.
        config:        Optional router configuration overrides.
        api_key:       Anthropic API key (provider=anthropic only).
        provider:      "anthropic", "vertex", "google", "vertex-gemini", or "mock".
        cached_blocks: List of stable text strings to send as cached content
                       blocks before prompt_text. For Claude (anthropic and
                       vertex) each block gets a cache_control breakpoint
                       once the prefix reaches the model's minimum; for
                       Gemini they are joined ahead of prompt_text so the
                       implicit cache can match the prefix.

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
                genai_config_kwargs = _gemini_config_kwargs(config, model)

                response = client.models.generate_content(  # type: ignore
                    model=model,
                    contents=full_prompt,
                    config=types.GenerateContentConfig(**genai_config_kwargs),
                )

                text = response.text or ""
                input_tokens, output_tokens, cached_tokens, cost = _gemini_usage(
                    response, model
                )
                stop_reason = _gemini_stop_reason(response)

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
                    raise _api_error(
                        code, getattr(e, "message", str(e)), resolved_provider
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
        # Build message content — with or without cache blocks. A single
        # call has no follow-up request to read a cache of its dynamic tail,
        # so only the stable blocks get breakpoints (no automatic caching).
        effective_cached = (
            cached_blocks
            if (resolved_provider in _CLAUDE_CACHING_PROVIDERS and cached_blocks)
            else None
        )
        messages = [
            {
                "role": "user",
                "content": _build_content(prompt_text, effective_cached, model=model),
            }
        ]

        for attempt in range(config.max_retries + 1):
            try:
                kwargs = _claude_request_kwargs(model, config, auto_cache=False)
                kwargs["messages"] = messages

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
                    raise _api_error(
                        e.status_code, e.message, resolved_provider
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
# ModelConversation — multi-turn tool-use loop
# ---------------------------------------------------------------------------


class ModelConversation:
    """
    A multi-turn conversation with one model, with native tool use.

    Unlike call_model (single-shot), a conversation keeps the provider-native
    message history so the model can call tools, receive their results, and
    continue. The orchestrator drives the loop for builder turns:

        convo = ModelConversation(model, config=cfg)   # cfg.tools set
        response = convo.start(prompt_text, cached_blocks=blocks)
        while response.tool_calls:
            results = [execute(tc) for tc in response.tool_calls]
            response = convo.send_tool_results(results)

    The history lives only for the lifetime of this object (one turn) —
    the filesystem plan store remains the only cross-turn state.

    Providers: "anthropic" / "vertex" / "mock" share the messages.create path
    (tool_use / tool_result content blocks); "google" / "vertex-gemini" use
    generate_content (function_call parts / function_response parts).
    """

    def __init__(
        self,
        model: str,
        config: Optional[RouterConfig] = None,
        api_key: Optional[str] = None,
        provider: Optional[str] = None,
        vertex_project_id: Optional[str] = None,
        vertex_region: Optional[str] = None,
    ) -> None:
        if model not in VALID_MODELS:
            raise ValueError(
                f"Unknown model '{model}'. Must be one of: {VALID_MODELS}"
            )
        self.model = model
        self.config = config or RouterConfig()
        self.provider = _resolve_provider(provider)
        self._client = _build_client(
            self.provider,
            api_key,
            vertex_project_id,
            vertex_region,
            timeout=self.config.timeout,
        )
        self._history: list = []  # provider-native messages / contents
        # Gemini explicit context cache (Gemini 3 / 2.5 only): its resource
        # name, and the dynamic first-turn content sent after it.
        self._gemini_cache_name: Optional[str] = None
        self._gemini_dynamic = None

    # -- public ---------------------------------------------------------

    def start(
        self, prompt_text: str, cached_blocks: Optional[list] = None
    ) -> RouterResponse:
        """Send the opening user prompt and return the first response."""
        if self.provider in ("google", "vertex-gemini"):
            from google.genai import types

            # Gemini implicit caching hits on a byte-identical prefix, so the
            # stable blocks are joined ahead of the dynamic text — same as
            # call_model. The history always keeps this full first turn; it
            # is what gets sent if no explicit cache is in use.
            stable = "".join(cached_blocks) if cached_blocks else ""
            full_prompt = stable + (prompt_text or "")
            self._history.append(
                types.Content(role="user", parts=[types.Part(text=full_prompt)])
            )
            if stable and prompt_text and self.model in _GEMINI_EXPLICIT_CACHE:
                self._create_gemini_cache(stable, prompt_text)
            return self._call_gemini()

        effective_cached = (
            cached_blocks
            if (self.provider in _CLAUDE_CACHING_PROVIDERS and cached_blocks)
            else None
        )
        self._history.append(
            {
                "role": "user",
                "content": _build_content(
                    prompt_text, effective_cached, model=self.model
                ),
            }
        )
        return self._call_anthropic()

    def close(self) -> None:
        """Release provider-side resources (the Gemini explicit cache).

        Optional: an unclosed cache expires on its own after
        GEMINI_EXPLICIT_CACHE_TTL."""
        if self._gemini_cache_name:
            name, self._gemini_cache_name = self._gemini_cache_name, None
            try:
                self._client.caches.delete(name=name)  # type: ignore
            except Exception as e:  # best effort — the TTL cleans up anyway
                log.debug("gemini cache delete failed for %s: %s", name, e)

    def send_tool_results(self, results: list[ToolResultMessage]) -> RouterResponse:
        """Answer the model's pending tool calls and return its next response."""
        if self.provider in ("google", "vertex-gemini"):
            from google.genai import types

            parts = [_gemini_function_response_part(types, r) for r in results]
            self._history.append(types.Content(role="user", parts=parts))
            return self._call_gemini()

        blocks = [
            {
                "type": "tool_result",
                "tool_use_id": r.tool_call_id,
                "content": r.output,
                "is_error": r.is_error,
            }
            for r in results
        ]
        self._history.append({"role": "user", "content": blocks})
        return self._call_anthropic()

    # -- provider calls (retry loops mirror call_model) -----------------

    def _call_anthropic(self) -> RouterResponse:
        config = self.config
        last_error: Optional[Exception] = None
        retries = 0

        for attempt in range(config.max_retries + 1):
            try:
                # Automatic caching moves a breakpoint to the end of the
                # history on every request, so each tool-loop request reads
                # what the previous one wrote. Composes with the explicit
                # breakpoints on the stable blocks (3 + 1 ≤ 4 slots).
                kwargs = _claude_request_kwargs(
                    self.model,
                    config,
                    auto_cache=self.provider in _CLAUDE_CACHING_PROVIDERS,
                )
                # Snapshot — the history keeps growing after this call.
                kwargs["messages"] = list(self._history)
                if config.tools:
                    kwargs["tools"] = config.tools

                response = self._client.messages.create(**kwargs)  # type: ignore

                # Keep the assistant message (including tool_use and thinking
                # blocks) in the history — the API requires it verbatim ahead
                # of the tool_result message.
                self._history.append(
                    {"role": "assistant", "content": response.content}
                )

                cache_write = (
                    getattr(response.usage, "cache_creation_input_tokens", 0) or 0
                )
                cache_read = (
                    getattr(response.usage, "cache_read_input_tokens", 0) or 0
                )
                cost = _calculate_cost(
                    self.model,
                    response.usage.input_tokens,
                    response.usage.output_tokens,
                    cache_write,
                    cache_read,
                )
                return RouterResponse(
                    text=_extract_text(response),
                    model=self.model,
                    input_tokens=response.usage.input_tokens,
                    output_tokens=response.usage.output_tokens,
                    cost=cost,
                    retries=retries,
                    stop_reason=response.stop_reason or "unknown",
                    provider=self.provider,
                    cache_write_tokens=cache_write,
                    cache_read_tokens=cache_read,
                    tool_calls=_anthropic_tool_calls(response),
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
                    raise _api_error(e.status_code, e.message, self.provider) from e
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
            f"All {config.max_retries + 1} attempts to {self.model} "
            f"({self.provider}) failed. Last error: {last_error}"
        ) from last_error

    def _call_gemini(self) -> RouterResponse:
        from google.genai import types

        try:
            from google.genai.errors import APIError as GenAIError  # type: ignore
        except ImportError:

            class GenAIError(Exception):  # type: ignore
                pass

        config = self.config
        last_error: Optional[Exception] = None
        retries = 0

        for attempt in range(config.max_retries + 1):
            cache_name = self._gemini_cache_name
            try:
                genai_config_kwargs = _gemini_config_kwargs(config, self.model)
                if cache_name:
                    # System instruction and tools live in the cache; the
                    # request names the cache and sends only what follows
                    # the cached prefix.
                    genai_config_kwargs.pop("system_instruction", None)
                    genai_config_kwargs["cached_content"] = cache_name
                    contents = [self._gemini_dynamic] + self._history[1:]
                else:
                    if config.tools:
                        genai_config_kwargs["tools"] = _gemini_tools(
                            types, config.tools
                        )
                    # Snapshot — the history keeps growing after this call.
                    contents = list(self._history)

                response = self._client.models.generate_content(  # type: ignore
                    model=self.model,
                    contents=contents,
                    config=types.GenerateContentConfig(**genai_config_kwargs),
                )

                content = None
                if response.candidates:
                    content = getattr(response.candidates[0], "content", None)
                if content is not None:
                    # Keep the model's turn (function_call parts included) in
                    # the history ahead of the function_response message.
                    self._history.append(content)

                input_tokens, output_tokens, cached_tokens, cost = _gemini_usage(
                    response, self.model
                )
                return RouterResponse(
                    text=response.text or "",
                    model=self.model,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cost=cost,
                    retries=retries,
                    stop_reason=_gemini_stop_reason(response),
                    provider=self.provider,
                    cache_read_tokens=cached_tokens,
                    tool_calls=_gemini_tool_calls(content),
                )

            except GenAIError as e:
                code = getattr(e, "code", None)
                if cache_name and code in _GEMINI_CACHE_REJECT_STATUS:
                    # Expired or rejected explicit cache: drop it and resend
                    # with the inline prefix (implicit caching still applies).
                    log.info(
                        "gemini explicit cache %s rejected (%s); using inline prefix",
                        cache_name,
                        code,
                    )
                    self._gemini_cache_name = None
                    last_error = e
                    retries += 1
                elif code == 429 or code in _RETRYABLE_STATUS:
                    last_error = e
                    retries += 1
                    if attempt < config.max_retries:
                        _backoff(attempt, config.base_backoff, reason=f"status_{code}")
                else:
                    raise _api_error(
                        code, getattr(e, "message", str(e)), self.provider
                    ) from e
            except Exception as e:
                last_error = e
                retries += 1
                if attempt < config.max_retries:
                    _backoff(attempt, config.base_backoff, reason="unknown_error")

        raise RouterError(
            f"All {config.max_retries + 1} attempts to {self.model} "
            f"({self.provider}) failed. Last error: {last_error}"
        ) from last_error

    def _create_gemini_cache(self, stable: str, dynamic: str) -> None:
        """Create an explicit context cache holding the system instruction,
        tool declarations and stable blocks, so every request of this
        conversation is a guaranteed cache hit (Gemini 3 / 2.5 only).

        Skipped below GEMINI_EXPLICIT_CACHE_MIN_TOKENS (estimated); any
        failure leaves the conversation on the inline prefix."""
        from google.genai import types

        config = self.config
        estimated = (len(stable) + len(config.system_prompt or "")) // 4
        if estimated < GEMINI_EXPLICIT_CACHE_MIN_TOKENS:
            return
        cache_kwargs: dict = {
            "display_name": "aimandshoot-builder",
            "contents": [
                types.Content(role="user", parts=[types.Part(text=stable)])
            ],
            "ttl": GEMINI_EXPLICIT_CACHE_TTL,
        }
        if config.system_prompt:
            cache_kwargs["system_instruction"] = config.system_prompt
        if config.tools:
            cache_kwargs["tools"] = _gemini_tools(types, config.tools)
        try:
            cache = self._client.caches.create(  # type: ignore
                model=self.model,
                config=types.CreateCachedContentConfig(**cache_kwargs),
            )
        except Exception as e:
            log.info("gemini explicit cache not created (%s); using inline prefix", e)
            return
        name = getattr(cache, "name", None)
        if not name:
            return
        self._gemini_cache_name = name
        self._gemini_dynamic = types.Content(
            role="user", parts=[types.Part(text=dynamic)]
        )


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


def _effort_level(config: RouterConfig) -> str:
    """The effort level for models whose thinking can't be turned off.

    An explicit config.effort wins; otherwise "high" when a thinking budget
    is set (effort preset "high") and "low" when it isn't — the closest
    equivalent of the "no thinking" that the low/medium presets mean for
    models that can switch thinking off."""
    if config.effort in ("low", "medium", "high"):
        return config.effort
    return "high" if config.thinking_budget else "low"


def _claude_request_kwargs(model: str, config: RouterConfig, auto_cache: bool) -> dict:
    """Build the messages.create kwargs shared by call_model and
    ModelConversation (everything except messages and tools).

    Thinking: models in _CLAUDE_ALWAYS_THINKING reject budget_tokens and
    "disabled", so they get output_config.effort; older models (4.6) get
    adaptive thinking when the effort preset asks for thinking, else none.
    output_config and top-level cache_control travel in extra_body so older
    pinned SDKs that lack those named parameters still send them."""
    kwargs: dict = {"model": model, "max_tokens": config.max_tokens}
    if config.system_prompt:
        kwargs["system"] = config.system_prompt
    extra_body: dict = {}
    if model in _CLAUDE_ALWAYS_THINKING:
        extra_body["output_config"] = {"effort": _effort_level(config)}
    elif config.thinking_budget:
        kwargs["thinking"] = {"type": "adaptive"}
    if auto_cache:
        extra_body["cache_control"] = {"type": "ephemeral"}
    if extra_body:
        kwargs["extra_body"] = extra_body
    return kwargs


def _gemini_config_kwargs(config: RouterConfig, model: str) -> dict:
    """Build GenerateContentConfig kwargs shared by call_model and
    ModelConversation.

    Thinking must be set explicitly: Gemini models default to dynamic (or
    high) thinking, and thought tokens count toward max_output_tokens — left
    on defaults, thinking can consume the whole cap and truncate the visible
    answer.
      * Gemini 4 (_GEMINI_THINKING_LEVEL): thinking_level enum from the
        effort level; no sampling params (the docs say to remove them).
      * Older models: thinking_budget, None/0 → disabled; pro-class models
        cannot fully disable thinking, so they get the documented 128
        minimum."""
    from google.genai import types

    kwargs: dict = {"max_output_tokens": config.max_tokens}
    if config.system_prompt:
        kwargs["system_instruction"] = config.system_prompt
    if model in _GEMINI_THINKING_LEVEL:
        kwargs["thinking_config"] = types.ThinkingConfig(
            thinking_level=_effort_level(config)
        )
        return kwargs
    kwargs["temperature"] = config.temperature
    thinking_budget = config.thinking_budget or 0
    if thinking_budget == 0 and "pro" in model:
        thinking_budget = 128
    kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=thinking_budget)
    return kwargs


def _gemini_tools(types, tools: list) -> list:
    """Convert the neutral {name, description, input_schema} declarations
    into one Gemini Tool. Deterministic order — the tool list is part of the
    cached prefix."""
    return [
        types.Tool(
            function_declarations=[
                types.FunctionDeclaration(
                    name=t["name"],
                    description=t.get("description", ""),
                    parameters=t.get("input_schema"),
                )
                for t in tools
            ]
        )
    ]


def _gemini_function_response_part(types, result: "ToolResultMessage"):
    """One function_response Part answering a function_call.

    Carries the call's id when the model sent one: newer Gemini models match
    each FunctionResponse to its call by id and name."""
    fr_kwargs: dict = {
        "name": result.name,
        "response": (
            {"error": result.output} if result.is_error else {"output": result.output}
        ),
    }
    if result.tool_call_id:
        fr_kwargs["id"] = result.tool_call_id
    return types.Part(function_response=types.FunctionResponse(**fr_kwargs))


def _gemini_usage(response, model: str) -> tuple[int, int, int, float]:
    """Extract (input_tokens, output_tokens, cached_tokens, cost) from a
    Gemini response.

    Thought tokens are billed at the output rate but reported separately from
    candidates_token_count — sum both, or thinking usage goes uncounted (and
    unbudgeted). prompt_token_count INCLUDES implicit-cache hits, so cached
    tokens are split out to bill at the cached-read rate."""
    input_tokens = 0
    output_tokens = 0
    cached_tokens = 0
    if response.usage_metadata:
        input_tokens = (
            getattr(response.usage_metadata, "prompt_token_count", 0) or 0
        )
        output_tokens = (
            getattr(response.usage_metadata, "candidates_token_count", 0) or 0
        ) + (getattr(response.usage_metadata, "thoughts_token_count", 0) or 0)
        cached_tokens = (
            getattr(response.usage_metadata, "cached_content_token_count", 0) or 0
        )
        input_tokens = max(0, input_tokens - cached_tokens)
    cost = _calculate_cost(
        model, input_tokens, output_tokens, cache_read_tokens=cached_tokens
    )
    return input_tokens, output_tokens, cached_tokens, cost


def _gemini_stop_reason(response) -> str:
    if response.candidates and hasattr(response.candidates[0], "finish_reason"):
        sr = response.candidates[0].finish_reason
        return str(getattr(sr, "name", sr))
    return "unknown"


def _gemini_tool_calls(content) -> list:
    """Extract ToolCalls from a Gemini candidate Content's function_call parts."""
    calls = []
    for part in getattr(content, "parts", None) or []:
        fc = getattr(part, "function_call", None)
        if fc is not None and getattr(fc, "name", None):
            calls.append(
                ToolCall(
                    id=str(getattr(fc, "id", "") or ""),
                    name=fc.name,
                    input=dict(getattr(fc, "args", None) or {}),
                )
            )
    return calls


def _anthropic_tool_calls(response) -> list:
    """Extract ToolCalls from an Anthropic response's tool_use blocks."""
    return [
        ToolCall(
            id=getattr(block, "id", "") or "",
            name=block.name,
            input=dict(getattr(block, "input", None) or {}),
        )
        for block in response.content
        if getattr(block, "type", "") == "tool_use"
    ]


def _build_content(
    dynamic_text: str,
    cached_blocks: Optional[list],
    model: Optional[str] = None,
) -> list | str:
    """
    Build the message content for a request.

    If cached_blocks is None or empty, returns a plain string (no caching).
    Otherwise returns a list of content blocks — each cached block gets a
    cache_control breakpoint, the dynamic text is appended without one.

    A breakpoint caches the whole PREFIX up to it, so eligibility is judged
    on the cumulative prefix (1 token ≈ 4 chars) against the model's minimum
    (cache_min_tokens). Blocks before that point, and any past
    _MAX_EXPLICIT_BREAKPOINTS, are sent without cache_control.
    """
    if not cached_blocks:
        return dynamic_text

    minimum = cache_min_tokens(model)
    content = []
    prefix_chars = 0
    markers = 0
    for block_text in cached_blocks:
        if not block_text or not block_text.strip():
            continue
        prefix_chars += len(block_text)
        block: dict = {"type": "text", "text": block_text}
        if prefix_chars // 4 >= minimum and markers < _MAX_EXPLICIT_BREAKPOINTS:
            block["cache_control"] = {"type": "ephemeral"}
            markers += 1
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
