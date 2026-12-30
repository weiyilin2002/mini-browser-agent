"""Unit and integration tests for M4 context engineering.

Covers:
- Batch image pruning (threshold 20, keep newest 2, prefix-cache preservation)
- Client-side summary compaction (> 75% char budget, keeping recent 2 turns)
- Rollback guard (oversized summary, empty summary, LLMError)
- AgentLoop end-to-end wiring with FakeLLM (zero paid API calls)
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from mini_browser_agent.agent import (
    KEEP_IMAGE_MESSAGES,
    PRUNE_IMAGES_AT,
    PRUNED_IMAGE_PLACEHOLDER,
    AgentLoop,
    compact_messages,
    estimate_messages_chars,
    prune_images,
)
from mini_browser_agent.llm import LLMError, Message
from mini_browser_agent.models import RunStatus, Usage

from .conftest import FakeLLM, finish_call, python_call, text_response


def _image_message(label: str) -> Message:
    return {
        "role": "user",
        "content": [
            {"type": "text", "text": f"screenshot {label}"},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{label}"}},
        ],
    }


def _make_turn(step: int, tool_output: str) -> list[Message]:
    call_id = f"call_{step}"
    return [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": "python",
                        "arguments": json.dumps({"code": f"print('step {step}')"}),
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": call_id,
            "content": tool_output,
        },
    ]


def _count_image_blocks(messages: list[Message]) -> int:
    total = 0
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, list):
            total += sum(
                1 for part in content if isinstance(part, dict) and part.get("type") == "image_url"
            )
    return total


def _count_pruned_placeholders(messages: list[Message]) -> int:
    total = 0
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, list):
            total += sum(
                1
                for part in content
                if isinstance(part, dict) and part.get("text") == PRUNED_IMAGE_PLACEHOLDER
            )
    return total


def _build_conversation(num_turns: int, output_len: int = 800) -> list[Message]:
    msgs: list[Message] = [
        {"role": "system", "content": "System instructions."},
        {"role": "user", "content": "Collect product prices."},
    ]
    for step in range(1, num_turns + 1):
        msgs.extend(_make_turn(step, f"turn-{step} " + ("x" * output_len)))
    return msgs


# ── Batch image pruning tests ──────────────────────────────────────


def test_prune_images_noop_at_or_below_threshold() -> None:
    """At or below PRUNE_IMAGES_AT (20), prune_images returns None to protect prefix cache."""
    msgs: list[Message] = [{"role": "system", "content": "sys"}]
    msgs.extend(_image_message(str(i)) for i in range(PRUNE_IMAGES_AT))

    assert prune_images(msgs) is None
    assert _count_image_blocks(msgs) == PRUNE_IMAGES_AT


def test_prune_images_replaces_old_and_keeps_latest_two() -> None:
    """Above 20 image messages, old images become placeholder text and newest 2 survive."""
    total_images = PRUNE_IMAGES_AT + 1
    msgs: list[Message] = [{"role": "system", "content": "sys"}]
    msgs.extend(_image_message(str(i)) for i in range(total_images))
    snapshot = copy.deepcopy(msgs)

    pruned = prune_images(msgs)
    assert pruned is not None
    # Original input list must remain unmutated.
    assert msgs == snapshot

    assert _count_image_blocks(pruned) == KEEP_IMAGE_MESSAGES
    assert _count_pruned_placeholders(pruned) == total_images - KEEP_IMAGE_MESSAGES

    # Oldest pruned message keeps its non-image text part intact.
    first_img_msg = pruned[1]
    assert first_img_msg["content"] == [
        {"type": "text", "text": "screenshot 0"},
        {"type": "text", "text": PRUNED_IMAGE_PLACEHOLDER},
    ]
    # Newest two image messages keep original image_url blocks.
    assert pruned[-2] == snapshot[-2]
    assert pruned[-1] == snapshot[-1]


# ── Summary compaction & rollback tests ────────────────────────────


@pytest.mark.asyncio
async def test_compact_messages_replaces_older_history_and_keeps_recent_two_turns() -> None:
    """Over 75% char budget, older turns collapse into a checkpoint; last 2 turns stay intact."""
    msgs = _build_conversation(num_turns=4, output_len=900)
    before_chars = estimate_messages_chars(msgs)
    summary_usage = Usage(input_tokens=300, output_tokens=80, requests=1)
    llm = FakeLLM([
        text_response("1. Goal: prices\n2. Done: turns 1-2\n3. Files: none\n4. Next: turn 3", usage=summary_usage)
    ])

    compacted, used, did_compact = await compact_messages(
        msgs,
        llm,
        task="Collect product prices.",
        char_budget=4_000,
    )

    assert did_compact is True
    assert used == summary_usage
    assert llm.call_count == 1
    assert llm.requests[0]["tools"] is None

    assert compacted[0] == msgs[0]
    assert compacted[1]["role"] == "user"
    assert "Context Checkpoint" in compacted[1]["content"]
    assert "turns 1-2" in compacted[1]["content"]

    # Last 2 complete assistant/tool groups (4 messages) remain byte-identical.
    assert compacted[2:] == msgs[-4:]
    assert len(compacted) < len(msgs)
    assert estimate_messages_chars(compacted) < before_chars


@pytest.mark.asyncio
async def test_compact_messages_skips_when_under_budget_or_too_few_turns() -> None:
    """No summarizer call when under 75% threshold or when <= 2 assistant turns exist."""
    small_msgs = _build_conversation(num_turns=4, output_len=50)
    llm = FakeLLM([])
    result, usage, did_compact = await compact_messages(
        small_msgs,
        llm,
        task="task",
        char_budget=90_000,
    )
    assert did_compact is False
    assert usage == Usage()
    assert result is small_msgs
    assert llm.call_count == 0

    few_turns = _build_conversation(num_turns=2, output_len=2_000)
    result2, usage2, did_compact2 = await compact_messages(
        few_turns,
        llm,
        task="task",
        char_budget=1_000,
    )
    assert did_compact2 is False
    assert usage2 == Usage()
    assert result2 is few_turns
    assert llm.call_count == 0


@pytest.mark.asyncio
async def test_compact_messages_rolls_back_when_summary_is_larger() -> None:
    """If the compacted history is not strictly smaller, roll back to original messages."""
    msgs = _build_conversation(num_turns=4, output_len=400)
    snapshot = copy.deepcopy(msgs)
    bloated_summary = "verbose " * 500
    summary_usage = Usage(input_tokens=200, output_tokens=600, requests=1)
    llm = FakeLLM([text_response(bloated_summary, usage=summary_usage)])

    result, used, did_compact = await compact_messages(
        msgs,
        llm,
        task="Collect product prices.",
        char_budget=1_000,
    )

    assert did_compact is False
    assert result == snapshot
    assert used == summary_usage


@pytest.mark.asyncio
async def test_compact_messages_rolls_back_on_empty_summary_or_llm_error() -> None:
    """Empty summaries and LLMError failures roll back cleanly without crashing."""
    msgs = _build_conversation(num_turns=4, output_len=500)
    snapshot = copy.deepcopy(msgs)

    empty_usage = Usage(input_tokens=150, output_tokens=0, requests=1)
    llm_empty = FakeLLM([text_response("   \n  ", usage=empty_usage)])
    res_empty, used_empty, did_empty = await compact_messages(
        msgs,
        llm_empty,
        task="task",
        char_budget=1_000,
    )
    assert did_empty is False
    assert res_empty == snapshot
    assert used_empty == empty_usage

    llm_err = FakeLLM([LLMError("HTTP 503", status_code=503, transient=True)])
    res_err, used_err, did_err = await compact_messages(
        msgs,
        llm_err,
        task="task",
        char_budget=1_000,
    )
    assert did_err is False
    assert res_err == snapshot
    assert used_err == Usage()


# ── AgentLoop integration tests ────────────────────────────────────


@pytest.mark.asyncio
async def test_agent_loop_triggers_compaction_and_completes(tmp_path: Path) -> None:
    """AgentLoop compacts history mid-run when >75% of budget, accounting summary usage."""
    summary_usage = Usage(input_tokens=500, output_tokens=100, requests=1)
    llm = FakeLLM([
        python_call("print('A' * 600)"),
        python_call("print('B' * 600)"),
        python_call("print('C' * 600)"),
        # Before step 4, compaction triggers and consumes this summary response (tools=None).
        text_response("Summary: printed A, B, C."),
        finish_call(result="All done after compaction", success=True),
    ])
    # Replace the summary script with explicit usage to verify accumulation.
    llm._scripts[3] = text_response("Summary: printed A, B, C.", usage=summary_usage)

    loop = AgentLoop(
        llm,
        task="Print three batches",
        workspace=tmp_path,
        max_steps=6,
        context_char_budget=1_500,
    )
    result = await loop.run()

    assert result.status == RunStatus.COMPLETED
    assert result.output == "All done after compaction"
    assert loop.compactions >= 1
    assert any(req["tools"] is None for req in llm.requests)
    # 4 agent turns (10+5 tokens each) + 1 compaction turn (500+100 tokens)
    assert result.usage.input_tokens == 4 * 10 + 500
    assert result.usage.output_tokens == 4 * 5 + 100
    assert result.usage.requests == 5


@pytest.mark.asyncio
async def test_agent_loop_rolls_back_oversized_compaction_and_still_completes(
    tmp_path: Path,
) -> None:
    """When compaction produces an oversized summary, AgentLoop rolls back and finishes."""
    llm = FakeLLM([
        python_call("print('A' * 600)"),
        python_call("print('B' * 600)"),
        python_call("print('C' * 600)"),
        text_response("bloated " * 400),
        finish_call(result="Finished with original history", success=True),
    ])

    loop = AgentLoop(
        llm,
        task="Print three batches",
        workspace=tmp_path,
        max_steps=6,
        context_char_budget=1_500,
    )
    result = await loop.run()

    assert result.status == RunStatus.COMPLETED
    assert result.output == "Finished with original history"
    assert loop.compactions == 0


@pytest.mark.asyncio
async def test_agent_loop_batch_prunes_images_in_vision_run(tmp_path: Path) -> None:
    """AgentLoop batch-prunes images only after exceeding prune_images_at, keeping newest 2."""
    img_path = tmp_path / "shot.png"
    Image.new("RGB", (32, 32), color=(0, 128, 255)).save(img_path, format="PNG")

    llm = FakeLLM([
        python_call("show_image('shot.png'); print('1')"),
        python_call("show_image('shot.png'); print('2')"),
        python_call("show_image('shot.png'); print('3')"),
        python_call("show_image('shot.png'); print('4')"),
        finish_call(result="Inspected 4 screenshots", success=True),
    ])

    loop = AgentLoop(
        llm,
        task="Inspect 4 shots",
        workspace=tmp_path,
        vision=True,
        max_steps=6,
        prune_images_at=3,
        keep_image_messages=2,
    )
    result = await loop.run()

    assert result.status == RunStatus.COMPLETED
    assert loop.image_prunes == 1
    # Step 4 (index 3) had 3 image messages (<= prune_at=3), so nothing pruned yet.
    assert _count_pruned_placeholders(llm.requests[3]["messages"]) == 0
    assert _count_image_blocks(llm.requests[3]["messages"]) == 3
    # Step 5 (index 4) had 4 image messages (> prune_at=3), so oldest 2 pruned and newest 2 kept.
    final_req_msgs: list[dict[str, Any]] = llm.requests[4]["messages"]
    assert _count_pruned_placeholders(final_req_msgs) == 2
    assert _count_image_blocks(final_req_msgs) == 2
