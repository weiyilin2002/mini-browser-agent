"""Agent loop tests.

M0 smoke test: FakeLLM drives the minimal Agent loop for 1 step.
Full branch tests (timeout, max_steps, placeholder, structured) added in M3.
"""

from __future__ import annotations

import json

import pytest

from mini_browser_agent.agent import AgentLoop
from mini_browser_agent.models import ChatResponse, RunStatus, ToolCall, Usage

from .conftest import FakeLLM, finish_call, python_call, text_response


@pytest.mark.asyncio
async def test_smoke_finish_in_one_step():
    """Smoke test: FakeLLM returns finish() immediately, loop completes in 1 step."""
    llm = FakeLLM([
        finish_call(result="Task completed", success=True),
    ])
    loop = AgentLoop(llm, task="Do something simple", max_steps=10)
    result = await loop.run()

    assert result.status == RunStatus.COMPLETED
    assert result.output == "Task completed"
    assert result.success is True
    assert result.steps == 1
    assert result.error is None
    # FakeLLM should have been called exactly once
    assert llm.call_count == 1
    assert llm.remaining_scripts == 0


@pytest.mark.asyncio
async def test_smoke_text_response_implicit_finish():
    """Pure text response (no tool calls) is treated as implicit finish."""
    llm = FakeLLM([
        text_response("Here is the answer: 42"),
    ])
    loop = AgentLoop(llm, task="What is the answer?", max_steps=10)
    result = await loop.run()

    assert result.status == RunStatus.COMPLETED
    assert result.output == "Here is the answer: 42"
    assert result.success is True
    assert result.steps == 1


@pytest.mark.asyncio
async def test_smoke_usage_accumulated():
    """Usage from FakeLLM responses is accumulated in the Result."""
    llm = FakeLLM([
        finish_call(
            result="done",
            success=True,
            usage=Usage(input_tokens=100, output_tokens=50, requests=1),
        ),
    ])
    loop = AgentLoop(llm, task="test", max_steps=10)
    result = await loop.run()

    assert result.usage.input_tokens == 100
    assert result.usage.output_tokens == 50
    assert result.usage.requests == 1


@pytest.mark.asyncio
async def test_smoke_max_steps():
    """If FakeLLM never returns finish, the loop hits max_steps.

    Uses an unrecognized tool call (neither finish nor python): in M0 the loop
    silently ignores it and continues, eventually exhausting max_steps.
    """
    llm = FakeLLM([
        ChatResponse(
            content=None,
            tool_calls=[ToolCall(name="unknown_tool", arguments={})],
            finish_reason="tool_calls",
            usage=Usage(),
        ),
    ])
    loop = AgentLoop(llm, task="test", max_steps=1)
    result = await loop.run()

    # With max_steps=1 and an unrecognized tool (not finish/python),
    # the loop continues but hits max_steps on next iteration.
    assert result.status == RunStatus.MAX_STEPS
    assert result.steps == 1


@pytest.mark.asyncio
async def test_smoke_python_not_implemented():
    """python() tool raises NotImplementedError in M0 skeleton (wired in M1)."""
    llm = FakeLLM([
        python_call("x = 1"),
    ])
    loop = AgentLoop(llm, task="test", max_steps=10)

    with pytest.raises(NotImplementedError, match="REPL engine"):
        await loop.run()


@pytest.mark.asyncio
async def test_smoke_messages_built_correctly():
    """The initial messages contain system prompt and user task."""
    llm = FakeLLM([finish_call(result="ok", success=True)])
    loop = AgentLoop(llm, task="Open example.com", max_steps=10)
    await loop.run()

    # Check the request captured by FakeLLM
    request = llm.requests[0]
    messages = request["messages"]
    assert messages[0]["role"] == "system"
    assert "browser" in messages[0]["content"].lower()
    assert messages[1]["role"] == "user"
    assert messages[1]["content"] == "Open example.com"


@pytest.mark.asyncio
async def test_assistant_tool_calls_serialized_as_json():
    """Assistant tool_calls.arguments must be valid JSON (OpenAI protocol).

    Regression test: str(dict) produces Python repr (single quotes, True),
    which is not valid JSON and would cause a 400 when replayed to the model.
    """
    llm = FakeLLM([
        # First: a non-finish tool call → assistant message is appended, loop continues
        ChatResponse(
            content=None,
            tool_calls=[ToolCall(name="some_tool", arguments={"key": "value", "num": 1})],
            finish_reason="tool_calls",
            usage=Usage(),
        ),
        # Second: finish
        finish_call(result="ok", success=True),
    ])
    loop = AgentLoop(llm, task="test", max_steps=10)
    await loop.run()

    # The second request's messages include the first assistant message (with tool_calls)
    second_request_messages = llm.requests[1]["messages"]
    assistant_msgs = [m for m in second_request_messages if m.get("tool_calls")]
    assert len(assistant_msgs) == 1, "expected exactly one assistant message with tool_calls"

    args_str = assistant_msgs[0]["tool_calls"][0]["function"]["arguments"]
    # Must be valid JSON, not Python repr
    parsed = json.loads(args_str)
    assert parsed == {"key": "value", "num": 1}
