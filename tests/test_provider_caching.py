"""
test_provider_caching.py — Prompt caching on Claude-on-Vertex and Gemini,
checked at the HTTP wire.

No real API is called and no credentials are needed. Each test builds the
real SDK client (AnthropicVertex / google-genai) on a mock HTTP transport
that plays the API: it records every request body exactly as the SDK
serialised it and answers with canned JSON shaped like the documented
responses (usage fields included). That checks what aimandshoot actually
puts on the wire — cache breakpoints, cache resources, thinking settings —
and how it reads the cached-token usage that comes back.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from aimandshoot.providers.router import (
    GEMINI_3_1_PRO,
    GEMINI_4_HYDROGEN,
    SONNET,
    ModelConversation,
    RouterConfig,
    ToolResultMessage,
    _calculate_cost,
    call_model,
)
from aimandshoot.tools.schemas import BUILDER_TOOL_SCHEMAS

STABLE = "PROJECT CONTEXT AND MASTER PLAN. " * 800  # ~6.4k tokens, stable
SUBPLAN = "CURRENT PHASE SUBPLAN. " * 100
DYNAMIC = "Turn 7: implement the login form."
SYSTEM = "You are the builder."


# ======================================================================
# Claude on Vertex AI — a fake rawPredict endpoint
# ======================================================================


def _http_lib():
    """The HTTP library the installed SDKs are built on: httpx2 (anthropic
    2.x; google-genai accepts it too), httpx before that."""
    try:
        import httpx2 as http
    except ImportError:
        import httpx as http
    return http


class FakeVertexClaude:
    """Plays Vertex AI's Anthropic publisher endpoint."""

    def __init__(self, responses: list[dict]):
        self.responses = list(responses)
        self.requests: list[dict] = []  # {"url", "headers", "body"}

    def handler(self, request):
        http = _http_lib()
        self.requests.append(
            {
                "url": str(request.url),
                "headers": dict(request.headers),
                "body": json.loads(request.content),
            }
        )
        return http.Response(200, json=self.responses.pop(0))

    def client(self):
        from anthropic import AnthropicVertex

        http = _http_lib()
        return AnthropicVertex(
            project_id="demo-project",
            region="global",
            access_token="fake-token",
            http_client=http.Client(transport=http.MockTransport(self.handler)),
        )


def _claude_message(content: list, stop: str, usage: dict) -> dict:
    return {
        "id": "msg_fake",
        "type": "message",
        "role": "assistant",
        "model": SONNET,
        "content": content,
        "stop_reason": stop,
        "stop_sequence": None,
        "usage": {"input_tokens": 0, "output_tokens": 0, **usage},
    }


TOOL_USE = _claude_message(
    [{"type": "tool_use", "id": "toolu_1", "name": "read_file", "input": {"path": "app.js"}}],
    "tool_use",
    {
        "input_tokens": 40,
        "output_tokens": 25,
        "cache_creation_input_tokens": 6900,
        "cache_read_input_tokens": 0,
    },
)
FINAL = _claude_message(
    [{"type": "text", "text": "<task_result>done</task_result>"}],
    "end_turn",
    {
        "input_tokens": 12,
        "output_tokens": 300,
        "cache_creation_input_tokens": 180,
        "cache_read_input_tokens": 6900,
    },
)


@pytest.fixture
def anthropic_vertex():
    pytest.importorskip("anthropic")
    try:
        from anthropic import AnthropicVertex  # noqa: F401
    except ImportError:
        pytest.skip("anthropic SDK has no AnthropicVertex")


class TestVertexClaudeCachingWire:
    def _run_tool_loop(self):
        fake = FakeVertexClaude([TOOL_USE, FINAL])
        with patch("aimandshoot.providers.router._build_client", return_value=fake.client()):
            convo = ModelConversation(
                SONNET,
                config=RouterConfig(
                    max_tokens=8192, system_prompt=SYSTEM, tools=BUILDER_TOOL_SCHEMAS
                ),
                provider="vertex",
            )
        r1 = convo.start(DYNAMIC, cached_blocks=[STABLE, SUBPLAN])
        r2 = convo.send_tool_results(
            [ToolResultMessage("toolu_1", "read_file", "console.log('hi')")]
        )
        return fake, r1, r2

    def test_requests_go_to_vertex_raw_predict(self, anthropic_vertex):
        fake, _, _ = self._run_tool_loop()
        url = fake.requests[0]["url"]
        assert "projects/demo-project/locations/global" in url
        assert url.endswith(f"publishers/anthropic/models/{SONNET}:rawPredict")
        assert "anthropic_version" in fake.requests[0]["body"]

    def test_stable_blocks_carry_breakpoints(self, anthropic_vertex):
        fake, _, _ = self._run_tool_loop()
        content = fake.requests[0]["body"]["messages"][0]["content"]
        assert [b["text"] for b in content] == [STABLE, SUBPLAN, DYNAMIC]
        assert content[0]["cache_control"] == {"type": "ephemeral"}
        assert content[1]["cache_control"] == {"type": "ephemeral"}
        assert "cache_control" not in content[2]

    def test_tool_loop_uses_automatic_caching(self, anthropic_vertex):
        """Top-level cache_control on every request, so request N reads the
        history request N-1 wrote; breakpoint slots stay within 4."""
        fake, _, _ = self._run_tool_loop()
        for req in fake.requests:
            body = req["body"]
            assert body["cache_control"] == {"type": "ephemeral"}
            explicit = sum(
                "cache_control" in b
                for m in body["messages"]
                if isinstance(m["content"], list)
                for b in m["content"]
                if isinstance(b, dict)
            )
            assert explicit + 1 <= 4

    def test_prefix_is_byte_identical_across_the_loop(self, anthropic_vertex):
        fake, _, _ = self._run_tool_loop()
        first, second = (r["body"] for r in fake.requests)
        assert second["system"] == first["system"]
        assert second["tools"] == first["tools"]
        assert second["messages"][0] == first["messages"][0]
        # History grows append-only: assistant tool_use, then tool_result.
        assert [m["role"] for m in second["messages"]] == ["user", "assistant", "user"]
        assert second["messages"][2]["content"][0]["tool_use_id"] == "toolu_1"

    def test_no_beta_header_or_budget_thinking(self, anthropic_vertex):
        fake, _, _ = self._run_tool_loop()
        for req in fake.requests:
            beta = req["headers"].get("anthropic-beta", "")
            assert "prompt-caching" not in beta
            assert "thinking" not in req["body"]  # Sonnet 5.5: effort only
            assert req["body"]["output_config"] == {"effort": "low"}

    def test_cache_usage_parsed_and_billed(self, anthropic_vertex):
        _, r1, r2 = self._run_tool_loop()
        assert r1.provider == "vertex"
        assert (r1.cache_write_tokens, r1.cache_read_tokens) == (6900, 0)
        assert (r2.cache_write_tokens, r2.cache_read_tokens) == (180, 6900)
        assert r2.cost == pytest.approx(
            _calculate_cost(SONNET, 12, 300, cache_write_tokens=180, cache_read_tokens=6900)
        )
        # The cache hit makes the second request far cheaper than a cold one.
        cold = _calculate_cost(SONNET, 12 + 180 + 6900, 300)
        assert r2.cost < cold / 2

    def test_single_call_has_no_automatic_caching(self, anthropic_vertex):
        fake = FakeVertexClaude([FINAL])
        with patch("aimandshoot.providers.router._build_client", return_value=fake.client()):
            resp = call_model(DYNAMIC, SONNET, provider="vertex", cached_blocks=[STABLE])
        body = fake.requests[0]["body"]
        assert "cache_control" not in body
        assert body["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral"}
        assert resp.cache_read_tokens == 6900


# ======================================================================
# Gemini — a fake generativelanguage.googleapis.com
# ======================================================================


@pytest.fixture
def genai():
    return pytest.importorskip("google.genai")


class FakeGeminiAPI:
    """Plays the Gemini API: cachedContents and models:generateContent."""

    def __init__(self, generate: list, cache_create_status: int = 200):
        # google-genai accepts an httpx or httpx2 client.
        self.httpx = _http_lib()
        self.generate = list(generate)  # dicts, or (status, dict) errors
        self.cache_create_status = cache_create_status
        self.requests: list[dict] = []  # {"method", "path", "body"}

    def handler(self, request):
        body = json.loads(request.content) if request.content else None
        path = request.url.path
        self.requests.append({"method": request.method, "path": path, "body": body})
        if request.method == "POST" and path.endswith("/cachedContents"):
            if self.cache_create_status != 200:
                return self.httpx.Response(
                    self.cache_create_status,
                    json={"error": {"code": self.cache_create_status,
                                    "message": "Cached content is too small.",
                                    "status": "INVALID_ARGUMENT"}},
                )
            return self.httpx.Response(
                200,
                json={
                    "name": "cachedContents/abc123",
                    "model": body["model"],
                    "displayName": body.get("displayName"),
                    "usageMetadata": {"totalTokenCount": 6500},
                },
            )
        if request.method == "DELETE":
            return self.httpx.Response(200, json={})
        if path.endswith(":generateContent"):
            nxt = self.generate.pop(0)
            if isinstance(nxt, tuple):
                status, payload = nxt
                return self.httpx.Response(status, json=payload)
            return self.httpx.Response(200, json=nxt)
        return self.httpx.Response(404, json={"error": {"code": 404, "message": path}})

    def client(self):
        from google import genai
        from google.genai import types

        return genai.Client(
            api_key="fake-key",
            http_options=types.HttpOptions(
                httpx_client=self.httpx.Client(transport=self.httpx.MockTransport(self.handler))
            ),
        )

    def of(self, method: str, suffix: str) -> list[dict]:
        return [r for r in self.requests if r["method"] == method and r["path"].endswith(suffix)]


def _gemini_response(parts: list, usage: dict) -> dict:
    return {
        "candidates": [
            {"content": {"role": "model", "parts": parts}, "finishReason": "STOP"}
        ],
        "usageMetadata": usage,
    }


FC = _gemini_response(
    [{"functionCall": {"id": "call_1", "name": "read_file", "args": {"path": "app.js"}}}],
    {"promptTokenCount": 6600, "candidatesTokenCount": 20,
     "cachedContentTokenCount": 6500, "totalTokenCount": 6620},
)
DONE = _gemini_response(
    [{"text": "<task_result>done</task_result>"}],
    {"promptTokenCount": 6700, "candidatesTokenCount": 300,
     "cachedContentTokenCount": 6500, "totalTokenCount": 7000},
)


def _texts(content: dict) -> list:
    return [p.get("text") for p in content.get("parts", []) if "text" in p]


class TestGeminiExplicitCacheWire:
    """Gemini 3.x supports explicit context caching: the tool loop creates
    one cache and every request reads it."""

    def _convo(self, fake, model=GEMINI_3_1_PRO):
        with patch("aimandshoot.providers.router._build_client", return_value=fake.client()):
            return ModelConversation(
                model,
                config=RouterConfig(system_prompt=SYSTEM, tools=BUILDER_TOOL_SCHEMAS),
                provider="google",
            )

    def test_cache_created_with_prefix_system_and_tools(self, genai):
        fake = FakeGeminiAPI([FC, DONE])
        convo = self._convo(fake)
        convo.start(DYNAMIC, cached_blocks=[STABLE, SUBPLAN])
        (create,) = fake.of("POST", "/cachedContents")
        body = create["body"]
        assert body["model"].endswith(GEMINI_3_1_PRO)
        assert body["ttl"] == "600s"
        assert _texts(body["contents"][0]) == [STABLE + SUBPLAN]
        assert _texts(body["systemInstruction"]) == [SYSTEM]
        decls = body["tools"][0]["functionDeclarations"]
        assert [d["name"] for d in decls] == [t["name"] for t in BUILDER_TOOL_SCHEMAS]

    def test_every_request_reads_the_cache(self, genai):
        fake = FakeGeminiAPI([FC, DONE])
        convo = self._convo(fake)
        r1 = convo.start(DYNAMIC, cached_blocks=[STABLE, SUBPLAN])
        r2 = convo.send_tool_results(
            [ToolResultMessage("call_1", "read_file", "console.log('hi')")]
        )
        gens = fake.of("POST", ":generateContent")
        assert len(gens) == 2
        for g in gens:
            body = g["body"]
            assert body["cachedContent"] == "cachedContents/abc123"
            # Cached parts must not be resent alongside the cache.
            assert "systemInstruction" not in body
            assert "tools" not in body
            assert _texts(body["contents"][0]) == [DYNAMIC]
        second = gens[1]["body"]["contents"]
        assert [c["role"] for c in second] == ["user", "model", "user"]
        fr = second[2]["parts"][0]["functionResponse"]
        assert fr == {"id": "call_1", "name": "read_file",
                      "response": {"output": "console.log('hi')"}}
        assert r1.tool_calls[0].id == "call_1"
        # Cached tokens are split out of the prompt count and billed cheaply.
        assert (r2.input_tokens, r2.cache_read_tokens) == (200, 6500)
        assert r2.cost == pytest.approx(
            _calculate_cost(GEMINI_3_1_PRO, 200, 300, cache_read_tokens=6500)
        )

    def test_close_deletes_the_cache(self, genai):
        fake = FakeGeminiAPI([DONE])
        convo = self._convo(fake)
        convo.start(DYNAMIC, cached_blocks=[STABLE])
        convo.close()
        convo.close()  # idempotent
        deletes = fake.of("DELETE", "/cachedContents/abc123")
        assert len(deletes) == 1

    def test_expired_cache_falls_back_to_inline_prefix(self, genai):
        expired = (404, {"error": {"code": 404, "message": "CachedContent not found",
                                   "status": "NOT_FOUND"}})
        fake = FakeGeminiAPI([expired, DONE])
        convo = self._convo(fake)
        resp = convo.start(DYNAMIC, cached_blocks=[STABLE])
        assert resp.text == "<task_result>done</task_result>"
        retry = fake.of("POST", ":generateContent")[1]["body"]
        assert "cachedContent" not in retry
        assert _texts(retry["contents"][0]) == [STABLE + DYNAMIC]
        assert _texts(retry["systemInstruction"]) == [SYSTEM]
        assert "tools" in retry

    def test_cache_creation_failure_falls_back(self, genai):
        fake = FakeGeminiAPI([DONE], cache_create_status=400)
        convo = self._convo(fake)
        convo.start(DYNAMIC, cached_blocks=[STABLE])
        body = fake.of("POST", ":generateContent")[0]["body"]
        assert "cachedContent" not in body
        assert _texts(body["contents"][0]) == [STABLE + DYNAMIC]

    def test_small_prefix_skips_explicit_cache(self, genai):
        fake = FakeGeminiAPI([DONE])
        convo = self._convo(fake)
        convo.start(DYNAMIC, cached_blocks=["short stable block"])
        assert fake.of("POST", "/cachedContents") == []


class TestGemini4ImplicitCacheWire:
    """Gemini 4 supports only implicit caching: no cache resource, a stable
    byte-identical prefix, and thinking_level instead of thinking_budget."""

    def _loop(self, config):
        fake = FakeGeminiAPI([FC, DONE])
        with patch("aimandshoot.providers.router._build_client", return_value=fake.client()):
            convo = ModelConversation(GEMINI_4_HYDROGEN, config=config, provider="google")
        r1 = convo.start(DYNAMIC, cached_blocks=[STABLE, SUBPLAN])
        r2 = convo.send_tool_results(
            [ToolResultMessage("call_1", "read_file", "console.log('hi')")]
        )
        return fake, r1, r2

    def test_no_explicit_cache_and_stable_prefix(self, genai):
        fake, _, r2 = self._loop(
            RouterConfig(system_prompt=SYSTEM, tools=BUILDER_TOOL_SCHEMAS)
        )
        assert fake.of("POST", "/cachedContents") == []
        first, second = (g["body"] for g in fake.of("POST", ":generateContent"))
        assert "cachedContent" not in first
        assert _texts(first["contents"][0]) == [STABLE + SUBPLAN + DYNAMIC]
        assert second["contents"][0] == first["contents"][0]
        assert second["systemInstruction"] == first["systemInstruction"]
        assert second["tools"] == first["tools"]
        fr = second["contents"][2]["parts"][0]["functionResponse"]
        assert fr["id"] == "call_1" and fr["name"] == "read_file"
        assert r2.cache_read_tokens == 6500

    @pytest.mark.parametrize("budget,level", [(None, "LOW"), (4096, "HIGH")])
    def test_thinking_level_and_no_sampling_params(self, genai, budget, level):
        fake, _, _ = self._loop(
            RouterConfig(tools=BUILDER_TOOL_SCHEMAS, thinking_budget=budget)
        )
        gen_cfg = fake.of("POST", ":generateContent")[0]["body"]["generationConfig"]
        # The SDK serialises the ThinkingConfig fields in snake_case, which
        # the API's proto-JSON parser accepts alongside camelCase.
        thinking = {k.replace("_", "").lower(): v for k, v in gen_cfg["thinkingConfig"].items()}
        assert thinking == {"thinkinglevel": level}
        assert "temperature" not in gen_cfg
