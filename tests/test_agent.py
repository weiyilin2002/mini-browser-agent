"""Agent main loop tests (M0 smoke tests + M3 full-branch deterministic suite).

Uses FakeLLM and real local Repl subprocesses — zero paid API calls.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from PIL import Image
from pydantic import BaseModel

from mini_browser_agent.agent import AgentLoop, compute_delivery_at, is_placeholder
from mini_browser_agent.llm import LLMError
from mini_browser_agent.models import ChatResponse, RunStatus, ToolCall, Usage
from mini_browser_agent.prompt import SYSTEM_PROMPT

from .conftest import FakeLLM, finish_call, python_call, text_response

# ── M0 smoke tests (preserved) ─────────────────────────────────────


@pytest.mark.asyncio
async def test_smoke_finish_in_one_step() -> None:
    """FakeLLM returns finish() immediately, loop completes in 1 step."""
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
    assert llm.call_count == 1
    assert llm.remaining_scripts == 0


@pytest.mark.asyncio
async def test_smoke_text_response_implicit_finish() -> None:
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
async def test_smoke_usage_accumulated() -> None:
    """Usage and cost from LLM responses are accumulated in Result."""
    llm = FakeLLM(
        [
            finish_call(
                result="done",
                success=True,
                usage=Usage(input_tokens=100_000, output_tokens=50_000, requests=1),
            ),
        ],
        input_cost_per_1m=1.0,
        output_cost_per_1m=2.0,
    )
    loop = AgentLoop(llm, task="test", max_steps=10)
    result = await loop.run()

    assert result.usage.input_tokens == 100_000
    assert result.usage.output_tokens == 50_000
    assert result.usage.requests == 1
    assert result.cost == pytest.approx(0.2)


@pytest.mark.asyncio
async def test_smoke_max_steps() -> None:
    """If FakeLLM never returns finish, the loop hits max_steps."""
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

    assert result.status == RunStatus.MAX_STEPS
    assert result.steps == 1


@pytest.mark.asyncio
async def test_smoke_messages_built_correctly() -> None:
    """Initial messages contain system prompt (with python/finish rules) and user task."""
    llm = FakeLLM([finish_call(result="ok", success=True)])
    loop = AgentLoop(llm, task="Open example.com", max_steps=10)
    await loop.run()

    request = llm.requests[0]
    messages = request["messages"]
    assert messages[0]["role"] == "system"
    sys_content = messages[0]["content"]
    assert "browser" in sys_content.lower()
    assert "python(" in sys_content
    assert "finish(" in sys_content
    assert "checkpoint(" in sys_content
    assert messages[1]["role"] == "user"
    assert messages[1]["content"] == "Open example.com"
    assert SYSTEM_PROMPT in sys_content


@pytest.mark.asyncio
async def test_assistant_tool_calls_serialized_as_json() -> None:
    """Assistant tool_calls.arguments must be valid JSON (OpenAI protocol)."""
    llm = FakeLLM([
        ChatResponse(
            content=None,
            tool_calls=[ToolCall(name="some_tool", arguments={"key": "value", "num": 1})],
            finish_reason="tool_calls",
            usage=Usage(),
        ),
        finish_call(result="ok", success=True),
    ])
    loop = AgentLoop(llm, task="test", max_steps=10)
    await loop.run()

    second_request_messages = llm.requests[1]["messages"]
    assistant_msgs = [m for m in second_request_messages if m.get("tool_calls")]
    assert len(assistant_msgs) == 1

    args_str = assistant_msgs[0]["tool_calls"][0]["function"]["arguments"]
    assert json.loads(args_str) == {"key": "value", "num": 1}


# ── M3 full-branch tests ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_two_turn_python_repl_end_to_end(tmp_path: Path) -> None:
    """FakeLLM drives a real persistent REPL across turns and finishes with observed output."""
    llm = FakeLLM([
        python_call(
            "items = ['alpha', 'beta', 'gamma']\n"
            "checkpoint('items.json', {'items': items})\n"
            "len(items)"
        ),
        finish_call(result="Collected 3 items", success=True),
    ])
    loop = AgentLoop(llm, task="Count items", workspace=tmp_path, max_steps=5)
    result = await loop.run()

    assert result.status == RunStatus.COMPLETED
    assert result.success is True
    assert result.output == "Collected 3 items"
    assert result.steps == 2
    assert (tmp_path / "items.json").exists()

    # Request 2 must contain the tool response from step 1's python() cell
    tool_msgs = [m for m in llm.requests[1]["messages"] if m.get("role") == "tool"]
    assert len(tool_msgs) == 1
    assert tool_msgs[0]["content"].strip() == "3"


@pytest.mark.asyncio
async def test_vision_switch_controls_screenshot_attachment(tmp_path: Path) -> None:
    """vision=True attaches image_url user message; vision=False omits images with notice."""
    img_path = tmp_path / "sample.png"
    Image.new("RGB", (64, 64), color=(10, 120, 200)).save(img_path, format="PNG")

    # vision=True
    llm_vis = FakeLLM([
        python_call("show_image('sample.png')\nprint('shown')"),
        finish_call(result="Saw blue image", success=True),
    ])
    res_vis = await AgentLoop(llm_vis, task="Inspect", workspace=tmp_path, vision=True).run()
    assert res_vis.status == RunStatus.COMPLETED
    req2_msgs = llm_vis.requests[1]["messages"]
    image_msgs = [
        m
        for m in req2_msgs
        if m.get("role") == "user"
        and isinstance(m.get("content"), list)
        and any(p.get("type") == "image_url" for p in m["content"])
    ]
    assert len(image_msgs) == 1

    # vision=False
    llm_novis = FakeLLM([
        python_call("show_image('sample.png')\nprint('shown')"),
        finish_call(result="Text only", success=True),
    ])
    res_novis = await AgentLoop(llm_novis, task="Inspect", workspace=tmp_path, vision=False).run()
    assert res_novis.status == RunStatus.COMPLETED
    req2_novis = llm_novis.requests[1]["messages"]
    assert not any(
        isinstance(m.get("content"), list)
        and any(p.get("type") == "image_url" for p in m["content"])
        for m in req2_novis
    )
    tool_msgs = [m for m in req2_novis if m.get("role") == "tool"]
    assert "vision=False" in tool_msgs[0]["content"]


@pytest.mark.asyncio
async def test_max_steps_triggers_delivery_only_rejects_python_and_uses_partial(
    tmp_path: Path,
) -> None:
    """At max_steps, delivery-only removes python from tools, refuses python calls, and returns partial."""
    marker = tmp_path / "must-not-exist.txt"
    llm = FakeLLM([
        python_call("checkpoint('progress.json', {'done': 2}, partial=True)\nprint('step1')"),
        # Model stubbornly tries python() during the delivery-only turn (step 2 of max_steps=2)
        python_call(f"open({marker.as_posix()!r}, 'w').write('ran')"),
    ])
    loop = AgentLoop(llm, task="Extract", workspace=tmp_path, max_steps=2)
    result = await loop.run()

    # Step 2 request must only offer finish tool
    step2_tools = llm.requests[1]["tools"]
    assert [t["function"]["name"] for t in step2_tools] == ["finish"]
    # Step 2 python call must NOT have executed
    assert not marker.exists()

    assert result.status == RunStatus.MAX_STEPS
    assert result.steps == 2
    assert result.success is False
    assert result.partial == {"file": "progress.json", "value": {"done": 2}}
    assert result.output == {"done": 2}


@pytest.mark.asyncio
async def test_delivery_at_budget_math_and_timeout_delivery_only_turn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """delivery_at follows PROJECT.md §5.4 and triggers delivery-only turn before hard timeout."""
    assert compute_delivery_at(300.0) == pytest.approx(270.0)
    assert compute_delivery_at(20.0) == pytest.approx(10.0)
    assert compute_delivery_at(600.0) == pytest.approx(540.0)

    # Simulate clock advancing past delivery_at (270s) after step 1, while < timeout_s (300s).
    clock = [1000.0]
    real_monotonic = time.monotonic

    def fake_monotonic() -> float:
        return clock[0]

    llm = FakeLLM([
        python_call("print('working')"),
        finish_call(result="Delivered on time", success=True),
    ])

    orig_chat = llm.chat

    async def advancing_chat(*args, **kwargs):
        resp = await orig_chat(*args, **kwargs)
        if llm.call_count == 1:
            clock[0] = 1275.0  # Past delivery_at (270s), before timeout_s (300s)
        return resp

    monkeypatch.setattr(llm, "chat", advancing_chat)
    monkeypatch.setattr("mini_browser_agent.agent.time.monotonic", fake_monotonic)
    _ = real_monotonic

    loop = AgentLoop(llm, task="Timed task", workspace=tmp_path, max_steps=10, timeout_s=300.0)
    result = await loop.run()

    assert result.status == RunStatus.COMPLETED
    assert result.output == "Delivered on time"
    assert [t["function"]["name"] for t in llm.requests[1]["tools"]] == ["finish"]


@pytest.mark.asyncio
async def test_timeout_falls_back_to_partial_json(tmp_path: Path) -> None:
    """When run timeout expires, loop returns TIMEOUT with partial.json data as output."""
    llm = FakeLLM([
        python_call(
            "import time\n"
            "checkpoint('batch.json', {'rows': [1, 2, 3]}, partial=True)\n"
            "time.sleep(1.5)\n"
        ),
        # Should not even need to finish; if a delivery turn fires, refuse to finish
        python_call("print('ignored')"),
    ])
    loop = AgentLoop(
        llm,
        task="Long task",
        workspace=tmp_path,
        max_steps=5,
        timeout_s=1.2,
        cell_timeout_s=5.0,
    )
    result = await loop.run()

    assert result.status == RunStatus.TIMEOUT
    assert result.success is False
    assert result.partial == {"file": "batch.json", "value": {"rows": [1, 2, 3]}}
    assert result.output == {"rows": [1, 2, 3]}


@pytest.mark.asyncio
async def test_placeholder_delivery_triggers_one_shot_repair() -> None:
    """Placeholder finish triggers one repair turn; second attempt is accepted even if placeholder."""
    assert is_placeholder("") is True
    assert is_placeholder("...") is True
    assert is_placeholder("   ") is True
    assert is_placeholder("N/A") is True
    assert is_placeholder("7") is False
    assert is_placeholder(0) is False

    # Case A: repaired on second turn
    llm_ok = FakeLLM([
        finish_call(result="...", success=True),
        finish_call(result="Actual verified result", success=True),
    ])
    res_ok = await AgentLoop(llm_ok, task="Summarize", max_steps=5).run()
    assert res_ok.status == RunStatus.COMPLETED
    assert res_ok.output == "Actual verified result"
    assert res_ok.steps == 2
    tool_msgs = [m for m in llm_ok.requests[1]["messages"] if m.get("role") == "tool"]
    assert "placeholder" in tool_msgs[0]["content"].lower()

    # Case B: still placeholder after repair -> accepted as-is (no infinite loop)
    llm_still_bad = FakeLLM([
        finish_call(result="", success=True),
        finish_call(result="...", success=True),
    ])
    res_bad = await AgentLoop(llm_still_bad, task="Summarize", max_steps=5).run()
    assert res_bad.status == RunStatus.COMPLETED
    assert res_bad.output == "..."
    assert res_bad.steps == 2


class _ArticleReport(BaseModel):
    title: str
    count: int


@pytest.mark.asyncio
async def test_structured_output_validation_and_repair() -> None:
    """output_model validates finish result via Pydantic TypeAdapter with one-shot repair."""
    # Case A: first finish missing required field -> repair -> second finish valid JSON string
    llm_ok = FakeLLM([
        finish_call(result={"title": "Incomplete"}, success=True),
        finish_call(result='{"title": "Complete", "count": 4}', success=True),
    ])
    res_ok = await AgentLoop(
        llm_ok,
        task="Return report",
        output_model=_ArticleReport,
        max_steps=5,
    ).run()

    assert res_ok.status == RunStatus.COMPLETED
    assert res_ok.success is True
    assert res_ok.steps == 2
    assert isinstance(res_ok.output, _ArticleReport)
    assert res_ok.output == _ArticleReport(title="Complete", count=4)
    assert "Required Structured Output Schema" in llm_ok.requests[0]["messages"][0]["content"]
    repair_msgs = [m for m in llm_ok.requests[1]["messages"] if m.get("role") == "tool"]
    assert "schema validation" in repair_msgs[0]["content"].lower()

    # Case B: invalid on both attempts -> RunStatus.ERROR
    llm_fail = FakeLLM([
        finish_call(result={"title": "MissingCount"}, success=True),
        finish_call(result={"title": "StillMissingCount"}, success=True),
    ])
    res_fail = await AgentLoop(
        llm_fail,
        task="Return report",
        output_model=_ArticleReport,
        max_steps=5,
    ).run()
    assert res_fail.status == RunStatus.ERROR
    assert res_fail.success is False
    assert res_fail.error is not None and "validation failed" in res_fail.error.lower()


@pytest.mark.asyncio
async def test_llm_error_degrades_to_error_status_with_partial(tmp_path: Path) -> None:
    """Non-transient LLMError is caught by AgentLoop and returned as RunStatus.ERROR."""
    llm = FakeLLM([
        python_call("checkpoint('saved.json', {'k': 'v'}, partial=True)\nprint('saved')"),
        LLMError("LLM HTTP 400: invalid parameter", status_code=400),
    ])
    loop = AgentLoop(llm, task="Run", workspace=tmp_path, max_steps=5)
    result = await loop.run()

    assert result.status == RunStatus.ERROR
    assert result.success is False
    assert result.error is not None and "400" in result.error
    assert result.partial == {"file": "saved.json", "value": {"k": "v"}}


class _NestedItem(BaseModel):
    name: str
    price: float


@pytest.mark.asyncio
async def test_structured_output_embeds_inlined_schema_in_finish_tool() -> None:
    """Nested Pydantic output_model embeds an inlined JSON schema with no dangling $ref."""
    llm = FakeLLM([
        finish_call(
            result=[{"name": "Book A", "price": 12.5}, {"name": "Book B", "price": 19.0}],
            success=True,
        ),
    ])
    res = await AgentLoop(
        llm,
        task="Extract books",
        output_model=list[_NestedItem],
        max_steps=5,
    ).run()

    assert res.status == RunStatus.COMPLETED
    assert res.success is True
    assert res.output == [
        _NestedItem(name="Book A", price=12.5),
        _NestedItem(name="Book B", price=19.0),
    ]

    sent_tools = llm.requests[0]["tools"]
    assert sent_tools is not None
    finish_schema = next(t for t in sent_tools if t["function"]["name"] == "finish")
    result_prop = finish_schema["function"]["parameters"]["properties"]["result"]
    assert result_prop["type"] == "array"
    assert result_prop["items"]["type"] == "object"
    assert set(result_prop["items"]["properties"].keys()) == {"name", "price"}
    assert "$ref" not in json.dumps(result_prop)
