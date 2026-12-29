"""Unit tests for OpenAIClient (httpx + MockTransport) and LLM retry semantics.

Zero real network calls and zero paid API calls.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from mini_browser_agent.config import LLMConfig
from mini_browser_agent.llm import (
    MAX_RETRY_DELAY_S,
    LLMClient,
    LLMError,
    OpenAIClient,
    compute_retry_delay,
)
from mini_browser_agent.models import Usage

from .conftest import FakeLLM, finish_call


def _ok_completion(
    *,
    content: str | None = "hello",
    tool_calls: list[dict[str, Any]] | None = None,
    finish_reason: str = "stop",
    prompt_tokens: int = 100,
    completion_tokens: int = 40,
) -> httpx.Response:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-test",
            "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
        },
    )


def _test_config(**overrides: Any) -> LLMConfig:
    defaults: dict[str, Any] = {
        "base_url": "https://mock.llm.local/v1",
        "api_key": "sk-mock-key",
        "model": "deepseek-chat",
        "max_retries": 1,
        "timeout_s": 10.0,
    }
    defaults.update(overrides)
    return LLMConfig(**defaults)


@pytest.mark.asyncio
async def test_openai_client_parses_tool_calls_usage_and_cost() -> None:
    """OpenAIClient serializes OpenAI chat-completions request and parses tool_calls + usage."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _ok_completion(
            content=None,
            tool_calls=[
                {
                    "id": "call_abc",
                    "type": "function",
                    "function": {
                        "name": "python",
                        "arguments": json.dumps({"code": "print(1 + 1)"}),
                    },
                }
            ],
            finish_reason="tool_calls",
            prompt_tokens=1_000,
            completion_tokens=500,
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        client = OpenAIClient(
            _test_config(input_cost_per_1m=1.0, output_cost_per_1m=2.0),
            http_client=http_client,
        )
        resp = await client.chat(
            messages=[{"role": "user", "content": "hi"}],
            tools=[{"type": "function", "function": {"name": "python"}}],
            tool_choice="auto",
        )

    assert len(seen) == 1
    req = seen[0]
    assert str(req.url) == "https://mock.llm.local/v1/chat/completions"
    assert req.headers["authorization"] == "Bearer sk-mock-key"
    body = json.loads(req.content)
    assert body["model"] == "deepseek-chat"
    assert body["tool_choice"] == "auto"

    assert resp.content is None
    assert resp.finish_reason == "tool_calls"
    assert len(resp.tool_calls) == 1
    assert resp.tool_calls[0].id == "call_abc"
    assert resp.tool_calls[0].name == "python"
    assert resp.tool_calls[0].arguments == {"code": "print(1 + 1)"}
    assert resp.usage == Usage(input_tokens=1_000, output_tokens=500, requests=1)
    assert client.estimate_cost(resp.usage) == pytest.approx(0.002)


@pytest.mark.asyncio
async def test_openai_client_switches_to_vision_model_for_images() -> None:
    """When messages include image_url parts and vision_model is configured, use vision_model."""
    models_sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        models_sent.append(json.loads(request.content)["model"])
        return _ok_completion(content="ok")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = OpenAIClient(
            _test_config(model="text-model", vision_model="vl-model"),
            http_client=http_client,
        )
        await client.chat(messages=[{"role": "user", "content": "text only"}])
        await client.chat(
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "describe"},
                        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
                    ],
                }
            ]
        )

    assert models_sent == ["text-model", "vl-model"]


@pytest.mark.asyncio
async def test_openai_client_retries_once_on_503_then_succeeds() -> None:
    """PROJECT.md §5.1 acceptance: first 503 -> second 200, exactly 2 requests."""
    attempts = 0
    slept: list[float] = []

    async def fake_sleep(delay: float) -> None:
        slept.append(delay)

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(503, text="Service Temporarily Unavailable")
        return _ok_completion(content="recovered")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = OpenAIClient(
            _test_config(max_retries=1),
            http_client=http_client,
            sleep_fn=fake_sleep,
        )
        resp = await client.chat(messages=[{"role": "user", "content": "ping"}])

    assert attempts == 2
    assert len(slept) == 1 and 0.0 <= slept[0] <= MAX_RETRY_DELAY_S
    assert resp.content == "recovered"


@pytest.mark.asyncio
async def test_openai_client_respects_retry_after_capped_at_10s() -> None:
    """429 Retry-After header is respected and capped at 10 seconds."""
    attempts = 0
    slept: list[float] = []

    async def fake_sleep(delay: float) -> None:
        slept.append(delay)

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "45"}, text="rate limited")
        return _ok_completion(content="ok-after-429")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = OpenAIClient(
            _test_config(max_retries=1),
            http_client=http_client,
            sleep_fn=fake_sleep,
        )
        resp = await client.chat(messages=[{"role": "user", "content": "ping"}])

    assert attempts == 2
    assert slept == [MAX_RETRY_DELAY_S]
    assert resp.content == "ok-after-429"
    assert compute_retry_delay(httpx.Response(429, headers={"Retry-After": "2.5"}), 0) == 2.5


@pytest.mark.asyncio
async def test_openai_client_retries_on_transport_timeout() -> None:
    """Transient httpx timeout errors trigger a single retry."""
    attempts = 0
    slept: list[float] = []

    async def fake_sleep(delay: float) -> None:
        slept.append(delay)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ReadTimeout("timed out reading stream", request=request)
        return _ok_completion(content="after-timeout")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = OpenAIClient(
            _test_config(max_retries=1),
            http_client=http_client,
            sleep_fn=fake_sleep,
        )
        resp = await client.chat(messages=[{"role": "user", "content": "ping"}])

    assert attempts == 2
    assert len(slept) == 1
    assert resp.content == "after-timeout"


@pytest.mark.asyncio
async def test_openai_client_does_not_retry_on_400() -> None:
    """Non-transient 400 errors raise LLMError immediately without retrying."""
    attempts = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(400, text='{"error": "invalid_request_error"}')

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = OpenAIClient(_test_config(max_retries=2), http_client=http_client)
        with pytest.raises(LLMError) as exc_info:
            await client.chat(messages=[{"role": "user", "content": "bad"}])

    assert attempts == 1
    assert exc_info.value.status_code == 400
    assert exc_info.value.transient is False


@pytest.mark.asyncio
async def test_openai_client_handles_malformed_tool_arguments() -> None:
    """Malformed JSON in tool_calls.function.arguments does not crash response parsing."""

    def handler(_: httpx.Request) -> httpx.Response:
        return _ok_completion(
            content=None,
            tool_calls=[
                {
                    "id": "call_bad",
                    "type": "function",
                    "function": {"name": "python", "arguments": "{not valid json"},
                }
            ],
            finish_reason="tool_calls",
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = OpenAIClient(_test_config(), http_client=http_client)
        resp = await client.chat(messages=[{"role": "user", "content": "test"}])

    assert len(resp.tool_calls) == 1
    assert "_parse_error" in resp.tool_calls[0].arguments
    assert resp.tool_calls[0].arguments["_raw_arguments"] == "{not valid json"


@pytest.mark.asyncio
async def test_fake_llm_matches_llm_client_interface() -> None:
    """FakeLLM implements LLMClient cleanly and supports cost estimation + exception replay."""
    llm = FakeLLM(
        [
            finish_call(result="done", usage=Usage(input_tokens=500_000, output_tokens=500_000, requests=1)),
            LLMError("simulated 400", status_code=400),
        ],
        input_cost_per_1m=2.0,
        output_cost_per_1m=4.0,
    )
    assert isinstance(llm, LLMClient)

    first = await llm.chat(messages=[{"role": "user", "content": "hi"}])
    assert first.tool_calls[0].name == "finish"
    assert llm.estimate_cost(first.usage) == pytest.approx(3.0)

    with pytest.raises(LLMError, match="simulated 400"):
        await llm.chat(messages=[{"role": "user", "content": "again"}])
