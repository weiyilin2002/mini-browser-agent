"""Test configuration and fixtures for mini-browser-agent.

Implements the test strategy from ADR-007: FakeLLM script replay + environment
isolation, zero paid API calls.

Design reference: browser-use tests/ci/conftest.py (script(), env isolation)
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from mini_browser_agent.llm import LLMClient, Message
from mini_browser_agent.models import ChatResponse, ToolCall, Usage

# ── Environment isolation ──────────────────────────────────────────
# Tests must never hit real APIs or real browser configurations.
# We point all environment variables to dead ports / empty keys.


@pytest.fixture(autouse=True)
def isolate_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate test environment from real API credentials and endpoints.

    Sets LLM endpoint to a dead port (127.0.0.1:1) and empty key,
    ensuring tests never accidentally hit a real API.
    """
    monkeypatch.setenv("LLM_API_KEY", "test-key-not-real")
    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:1")  # dead port
    monkeypatch.setenv("LLM_MODEL", "test-model")
    monkeypatch.setenv("LLM_VISION_MODEL", "")
    monkeypatch.setenv("LLM_TIMEOUT_S", "5")
    monkeypatch.setenv("LLM_MAX_RETRIES", "0")


# ── FakeLLM: script-based test double ─────────────────────────────


class FakeLLM(LLMClient):
    """Deterministic LLM test double that replays scripted responses.

    Usage:
        llm = FakeLLM([
            ChatResponse(tool_calls=[ToolCall(name="finish", arguments={"result": "done", "success": True})]),
        ])
        # Pass to AgentLoop; each chat() call pops the next scripted response.

    Records every request for assertion in tests.
    """

    def __init__(
        self,
        scripts: list[ChatResponse | Exception] | None = None,
        *,
        input_cost_per_1m: float = 0.0,
        output_cost_per_1m: float = 0.0,
    ):
        self._scripts: list[ChatResponse | Exception] = list(scripts) if scripts else []
        self.requests: list[dict[str, Any]] = []
        self.input_cost_per_1m = input_cost_per_1m
        self.output_cost_per_1m = output_cost_per_1m

    def add_script(self, resp: ChatResponse | Exception) -> None:
        """Append a response or exception to the replay script."""
        self._scripts.append(resp)

    def estimate_cost(self, usage: Usage) -> float:
        cost = (
            usage.input_tokens * self.input_cost_per_1m
            + usage.output_tokens * self.output_cost_per_1m
        ) / 1_000_000.0
        return round(cost, 8)

    async def chat(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
    ) -> ChatResponse:
        """Return the next scripted response, recording the request.

        The request is deep-copied so that later mutation of the message list
        by the AgentLoop does not corrupt the recorded history.
        """
        self.requests.append({
            "messages": copy.deepcopy(messages),
            "tools": copy.deepcopy(tools) if tools is not None else None,
            "tool_choice": tool_choice,
        })
        if not self._scripts:
            raise RuntimeError(
                "FakeLLM script exhausted: no more scripted responses. "
                f"Total requests so far: {len(self.requests)}"
            )
        nxt = self._scripts.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    @property
    def remaining_scripts(self) -> int:
        return len(self._scripts)

    @property
    def call_count(self) -> int:
        return len(self.requests)


# ── Helper: build scripted responses ───────────────────────────────


def finish_call(result: Any = "done", success: bool = True, usage: Usage | None = None) -> ChatResponse:
    """Build a ChatResponse containing a single finish tool call."""
    return ChatResponse(
        content=None,
        tool_calls=[ToolCall(name="finish", arguments={"result": result, "success": success})],
        finish_reason="tool_calls",
        usage=usage or Usage(input_tokens=10, output_tokens=5, requests=1),
    )


def python_call(code: str, usage: Usage | None = None) -> ChatResponse:
    """Build a ChatResponse containing a single python tool call."""
    return ChatResponse(
        content=None,
        tool_calls=[ToolCall(name="python", arguments={"code": code})],
        finish_reason="tool_calls",
        usage=usage or Usage(input_tokens=10, output_tokens=5, requests=1),
    )


def text_response(text: str, usage: Usage | None = None) -> ChatResponse:
    """Build a ChatResponse with plain text content (no tool calls)."""
    return ChatResponse(
        content=text,
        tool_calls=[],
        finish_reason="stop",
        usage=usage or Usage(input_tokens=10, output_tokens=5, requests=1),
    )


# ── Fixtures ───────────────────────────────────────────────────────


@pytest.fixture
def fake_llm() -> FakeLLM:
    """Empty FakeLLM; add scripts in the test."""
    return FakeLLM()
