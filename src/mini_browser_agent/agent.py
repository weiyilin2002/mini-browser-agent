"""Agent main loop: orchestrates LLM tool-calling, REPL execution, and delivery guarantees.

Implements M3 core loop & M4 context engineering mechanisms:
- ``python(code)`` -> persistent ``Repl.call()`` -> text + optional multimodal screenshots
- ``finish(result, success)`` -> placeholder & Pydantic ``TypeAdapter`` validation -> ``Result``
- Time & step budgets with ``delivery_at`` delivery-only turn (``python`` removed & refused)
- One-shot repair turns for placeholder deliverables and structured schema mismatches
- ``partial.json`` fallback on timeout / max_steps, and graceful ``RunStatus.ERROR`` on LLM faults
- Batch image pruning (> 20 image messages -> keep latest 2, preserving prompt prefix cache)
- Client-side summary compaction (> 75% char budget) with size-reduction rollback guard

Design reference: browser-use v1.0.10 ``browser_use/agent/loop.py``.
All code independently implemented.
"""

from __future__ import annotations

import asyncio
import copy
import json
import tempfile
import time
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter, ValidationError

from .llm import LLMClient, LLMError, Message
from .models import ChatResponse, Result, RunStatus, ToolCall, Usage
from .prompt import (
    CHECKPOINT_MESSAGE_TEMPLATE,
    COMPACTION_SYSTEM_PROMPT,
    COMPACTION_USER_TEMPLATE,
    DELIVERY_ONLY_PROMPT,
    PLACEHOLDER_REPAIR_PROMPT,
    SCHEMA_REPAIR_PROMPT,
    build_system_prompt,
)
from .repl import Repl, read_partial

# ── Tool definitions (OpenAI function-calling format) ──────────────

PYTHON_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "python",
        "description": (
            "Execute synchronous Python code in the persistent REPL. "
            "Variables persist across calls; pre-imported browser helpers and "
            "checkpoint() are available."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "Python code to execute."},
            },
            "required": ["code"],
        },
    },
}

FINISH_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "finish",
        "description": "Deliver the final verified result and end the task.",
        "parameters": {
            "type": "object",
            "properties": {
                "result": {"description": "The final result to deliver."},
                "success": {
                    "type": "boolean",
                    "description": "Whether the task succeeded based on observed evidence.",
                },
            },
            "required": ["result", "success"],
        },
    },
}

ALL_TOOLS: list[dict[str, Any]] = [PYTHON_TOOL, FINISH_TOOL]
DELIVERY_ONLY_TOOLS: list[dict[str, Any]] = [FINISH_TOOL]

# ── Context engineering constants & helpers (M4) ───────────────────
#
# Prompt prefix-cache tradeoff for batch image pruning (browser-use benchmark):
# Rewriting an earlier message invalidates the LLM provider's prompt prefix cache
# from that point onward. Dropping old screenshots on *every* new image turns
# every visual step into a cache miss (browser-use internal benchmark: 705 steps,
# 27.8M input tokens with only 1.6M cached). Accumulating up to PRUNE_IMAGES_AT
# (20) image-bearing messages and pruning all older ones down to KEEP_IMAGE_MESSAGES
# (2) in a single batch amortizes cache invalidation while bounding request size.
PRUNE_IMAGES_AT = 20
KEEP_IMAGE_MESSAGES = 2
PRUNED_IMAGE_PLACEHOLDER = "[older screenshot removed]"

DEFAULT_CONTEXT_CHAR_BUDGET = 90_000
COMPACTION_TRIGGER_RATIO = 0.75
KEEP_RECENT_TURNS = 2
_IMAGE_CHAR_ESTIMATE = 1_500


def _is_image_part(part: Any) -> bool:
    return isinstance(part, dict) and part.get("type") == "image_url"


def _message_has_image(msg: Message) -> bool:
    content = msg.get("content")
    return isinstance(content, list) and any(_is_image_part(part) for part in content)


def prune_images(
    messages: list[Message],
    *,
    prune_at: int = PRUNE_IMAGES_AT,
    keep: int = KEEP_IMAGE_MESSAGES,
) -> list[Message] | None:
    """Batch-prune older ``image_url`` blocks once image messages exceed ``prune_at``.

    Returns ``None`` when ``count <= prune_at`` (or nothing changes) so the caller
    keeps the exact same history and preserves the provider's prompt prefix cache.
    When triggered, replaces ``image_url`` blocks in all image-bearing messages
    except the newest ``keep`` with ``PRUNED_IMAGE_PLACEHOLDER``.
    """
    image_indices = [i for i, msg in enumerate(messages) if _message_has_image(msg)]
    if len(image_indices) <= prune_at:
        return None

    keep_count = max(0, keep)
    to_prune = set(image_indices[:-keep_count] if keep_count else image_indices)
    if not to_prune:
        return None

    pruned: list[Message] = list(messages)
    for idx in to_prune:
        orig = pruned[idx]
        content = orig.get("content")
        assert isinstance(content, list)
        new_parts = [
            {"type": "text", "text": PRUNED_IMAGE_PLACEHOLDER} if _is_image_part(part) else part
            for part in content
        ]
        pruned[idx] = {**orig, "content": new_parts}
    return pruned


def estimate_messages_chars(messages: list[Message]) -> int:
    """Estimate character footprint of ``messages`` for compaction budgeting.

    Counts text content and serialized tool calls directly, and assigns a fixed
    budget weight per active image block so raw base64 payloads do not falsely
    trigger text compaction on step 1 (images are governed by ``prune_images``).
    """
    total = 0
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str):
            total += len(content)
        elif isinstance(content, list):
            for part in content:
                if _is_image_part(part):
                    total += _IMAGE_CHAR_ESTIMATE
                elif isinstance(part, dict):
                    total += len(str(part.get("text", "")))
                else:
                    total += len(str(part))
        elif content is not None:
            total += len(str(content))

        tool_calls = msg.get("tool_calls")
        if isinstance(tool_calls, list):
            for tc in tool_calls:
                if isinstance(tc, dict):
                    fn = tc.get("function") or {}
                    total += len(str(fn.get("name", "")))
                    total += len(str(fn.get("arguments", "")))
    return total


def _serialize_for_summary(messages: list[Message]) -> str:
    """Render messages into compact plain JSON for the compaction summarizer."""
    sanitized: list[dict[str, Any]] = []
    for msg in messages:
        entry: dict[str, Any] = {"role": msg.get("role", "")}
        content = msg.get("content")
        if isinstance(content, list):
            parts = [
                "[screenshot]" if _is_image_part(p) else str(p.get("text", ""))
                if isinstance(p, dict)
                else str(p)
                for p in content
            ]
            entry["content"] = "\n".join(p for p in parts if p)
        elif content is not None:
            entry["content"] = content
        if "tool_calls" in msg:
            entry["tool_calls"] = msg["tool_calls"]
        if "tool_call_id" in msg:
            entry["tool_call_id"] = msg["tool_call_id"]
        sanitized.append(entry)
    return json.dumps(sanitized, ensure_ascii=False)


async def compact_messages(
    messages: list[Message],
    client: LLMClient,
    *,
    task: str,
    char_budget: int = DEFAULT_CONTEXT_CHAR_BUDGET,
    trigger_ratio: float = COMPACTION_TRIGGER_RATIO,
    keep_recent_turns: int = KEEP_RECENT_TURNS,
    timeout_s: float | None = None,
) -> tuple[list[Message], Usage, bool]:
    """Summarize older turns into a checkpoint message when over budget.

    Keeps the system message and the newest ``keep_recent_turns`` complete
    assistant/tool interaction groups intact (no orphaned ``tool_call_id``).
    Rolls back to the original ``messages`` if the summary is empty, the LLM
    call fails/times out, or the compacted history is not strictly smaller.
    """
    if char_budget <= 0 or len(messages) < 2:
        return messages, Usage(), False

    before_chars = estimate_messages_chars(messages)
    threshold = int(char_budget * trigger_ratio)
    if before_chars < threshold:
        return messages, Usage(), False

    assistant_indices = [
        i for i, msg in enumerate(messages) if i > 0 and msg.get("role") == "assistant"
    ]
    if len(assistant_indices) <= keep_recent_turns:
        return messages, Usage(), False

    cut = assistant_indices[-keep_recent_turns]
    older_slice = messages[1:cut]
    if not older_slice:
        return messages, Usage(), False

    summary_messages: list[Message] = [
        {"role": "system", "content": COMPACTION_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": COMPACTION_USER_TEMPLATE.format(
                transcript=_serialize_for_summary(older_slice)
            ),
        },
    ]

    try:
        chat_coro = client.chat(messages=summary_messages, tools=None)
        resp = (
            await asyncio.wait_for(chat_coro, timeout=timeout_s)
            if timeout_s is not None
            else await chat_coro
        )
    except (LLMError, TimeoutError):
        return messages, Usage(), False

    summary_usage = resp.usage
    summary_text = (resp.content or "").strip()
    if not summary_text:
        return messages, summary_usage, False

    checkpoint_msg: Message = {
        "role": "user",
        "content": CHECKPOINT_MESSAGE_TEMPLATE.format(task=task, summary=summary_text),
    }
    candidate = [messages[0], checkpoint_msg, *messages[cut:]]

    # Rollback guard: compaction must strictly reduce context size.
    if estimate_messages_chars(candidate) >= before_chars:
        return messages, summary_usage, False

    return candidate, summary_usage, True


# ── Placeholder detection & budget math ────────────────────────────

PLACEHOLDER_RESULTS = frozenset({
    "",
    "...",
    "…",
    "N/A",
    "n/a",
    "TBD",
    "tbd",
    "TODO",
    "todo",
    "null",
    "None",
    "none",
})


def is_placeholder(value: Any) -> bool:
    """Return True if ``value`` is empty or a placeholder rather than a real result."""
    if value is None:
        return True
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped or stripped in PLACEHOLDER_RESULTS:
            return True
        return not any(ch.isalnum() for ch in stripped)
    if isinstance(value, dict) and value:
        return all(is_placeholder(v) for v in value.values())
    return False


def compute_delivery_at(timeout_s: float) -> float:
    """Elapsed seconds at which the run enters the delivery-only turn.

    Formula (PROJECT.md §5.4): ``timeout - max(10% * timeout, min(30s, 50% * timeout))``.
    """
    reserve = max(0.1 * timeout_s, min(30.0, 0.5 * timeout_s))
    return max(0.0, timeout_s - reserve)


def _preview_value(value: Any, max_len: int = 40) -> str:
    text = value if isinstance(value, str) else repr(value)
    return text if len(text) <= max_len else f"{text[:max_len]}..."


def _inline_json_schema(schema: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Inline ``#/$defs/*`` references so a schema can sit inside ``finish.parameters``.

    Pydantic's ``TypeAdapter.json_schema()`` places referenced model definitions
    at the schema root under ``$defs``. When that schema is nested under
    ``parameters.properties.result``, JSON Pointer ``#/$defs/...`` no longer
    resolves relative to the tool parameters root. This helper expands all
    non-recursive references inline and returns any recursive definitions to be
    hoisted to ``parameters["$defs"]``.
    """
    defs: dict[str, Any] = copy.deepcopy(schema.get("$defs") or {})
    root = {k: copy.deepcopy(v) for k, v in schema.items() if k != "$defs"}
    remaining_defs: dict[str, Any] = {}

    def resolve(node: Any, active: frozenset[str]) -> Any:
        if isinstance(node, list):
            return [resolve(item, active) for item in node]
        if not isinstance(node, dict):
            return node

        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/$defs/"):
            name = ref.removeprefix("#/$defs/")
            if name in defs and name not in active:
                expanded = resolve(copy.deepcopy(defs[name]), active | {name})
                siblings = {k: resolve(v, active) for k, v in node.items() if k != "$ref"}
                if siblings and isinstance(expanded, dict):
                    return {**expanded, **siblings}
                return expanded
            if name in defs:
                remaining_defs[name] = copy.deepcopy(defs[name])
            return copy.deepcopy(node)

        return {k: resolve(v, active) for k, v in node.items()}

    return resolve(root, frozenset()), remaining_defs


class AgentLoop:
    """Main tool-calling execution loop for browser automation tasks."""

    def __init__(
        self,
        client: LLMClient,
        task: str,
        *,
        repl: Repl | None = None,
        workspace: Path | str | None = None,
        cdp_ws_url: str | None = None,
        output_model: Any | None = None,
        max_steps: int = 50,
        timeout_s: float = 300.0,
        cell_timeout_s: float = 60.0,
        vision: bool = False,
        context_char_budget: int = DEFAULT_CONTEXT_CHAR_BUDGET,
        prune_images_at: int = PRUNE_IMAGES_AT,
        keep_image_messages: int = KEEP_IMAGE_MESSAGES,
    ) -> None:
        self.client = client
        self.task = task
        self._borrowed_repl = repl
        self._workspace = Path(workspace).resolve() if workspace is not None else None
        self._cdp_ws_url = cdp_ws_url
        self.output_model = output_model
        self.max_steps = max_steps
        self.timeout_s = timeout_s
        self.cell_timeout_s = cell_timeout_s
        self.vision = vision
        self.context_char_budget = context_char_budget
        self.prune_images_at = prune_images_at
        self.keep_image_messages = keep_image_messages

        self._output_adapter: TypeAdapter[Any] | None = (
            TypeAdapter(output_model) if output_model is not None else None
        )
        self._output_schema: dict[str, Any] | None = (
            self._output_adapter.json_schema() if self._output_adapter is not None else None
        )

        self.messages: list[Message] = []
        self.steps = 0
        self.usage = Usage()
        self.image_prunes = 0
        self.compactions = 0
        self._start_time: float = 0.0
        self._finalizing: bool = False
        self._budget_hit: RunStatus | None = None
        self._placeholder_repaired: bool = False
        self._schema_repaired: bool = False
        self._owned_repl: Repl | None = None
        self._temp_dir: tempfile.TemporaryDirectory[str] | None = None

    @property
    def delivery_at(self) -> float:
        return compute_delivery_at(self.timeout_s)

    def _active_repl(self) -> Repl | None:
        return self._borrowed_repl or self._owned_repl

    def _ensure_repl(self) -> Repl:
        if self._borrowed_repl is not None:
            return self._borrowed_repl
        if self._owned_repl is None:
            if self._workspace is None:
                self._temp_dir = tempfile.TemporaryDirectory(prefix="mba-agent-")
                ws = Path(self._temp_dir.name)
            else:
                ws = self._workspace
            self._owned_repl = Repl(ws, cdp_ws_url=self._cdp_ws_url)
        return self._owned_repl

    async def _cleanup_owned_resources(self) -> None:
        owned, self._owned_repl = self._owned_repl, None
        if owned is not None:
            await owned.close()
        temp_dir, self._temp_dir = self._temp_dir, None
        if temp_dir is not None:
            temp_dir.cleanup()

    def _read_partial(self) -> dict[str, Any] | None:
        repl = self._active_repl()
        if repl is not None:
            return repl.read_partial()
        if self._workspace is not None:
            return read_partial(self._workspace)
        return None

    def _build_tools(self, *, delivery_only: bool) -> list[dict[str, Any]]:
        if self._output_schema is None:
            return DELIVERY_ONLY_TOOLS if delivery_only else ALL_TOOLS
        finish_tool = copy.deepcopy(FINISH_TOOL)
        result_schema, remaining_defs = _inline_json_schema(self._output_schema)
        result_schema["description"] = (
            "Final result conforming strictly to the required JSON schema. "
            "Pass only the structured value with no surrounding prose."
        )
        finish_tool["function"]["parameters"]["properties"]["result"] = result_schema
        if remaining_defs:
            finish_tool["function"]["parameters"]["$defs"] = remaining_defs
        return [finish_tool] if delivery_only else [PYTHON_TOOL, finish_tool]

    def _init_messages(self) -> None:
        self.messages = [
            {"role": "system", "content": build_system_prompt(self._output_schema)},
            {"role": "user", "content": self.task},
        ]

    def _accumulate_usage(self, resp: ChatResponse) -> None:
        self.usage = self.usage + resp.usage

    def _build_result(
        self,
        *,
        status: RunStatus,
        output: Any = None,
        success: bool = False,
        partial: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> Result:
        elapsed = max(0.0, time.monotonic() - self._start_time)
        return Result(
            status=status,
            output=output,
            success=success,
            steps=self.steps,
            duration_s=elapsed,
            usage=self.usage,
            cost=self.client.estimate_cost(self.usage),
            partial=partial,
            error=error,
        )

    def _build_budget_exhausted_result(self, status: RunStatus) -> Result:
        partial_data = self._read_partial()
        fallback_output = partial_data.get("value") if partial_data is not None else None
        return self._build_result(
            status=status,
            output=fallback_output,
            success=False,
            partial=partial_data,
        )

    def _validate_structured_output(self, raw_value: Any) -> Any:
        assert self._output_adapter is not None
        if isinstance(raw_value, str) and self.output_model is not str:
            return self._output_adapter.validate_json(raw_value)
        return self._output_adapter.validate_python(raw_value)

    def _evaluate_finish(self, call: ToolCall) -> tuple[Result | None, str | None]:
        """Validate a ``finish`` tool call.

        Returns ``(Result, None)`` when the run should complete, or
        ``(None, repair_message)`` when a one-shot repair turn should be requested.
        """
        if "_parse_error" in call.arguments:
            err = f"Invalid JSON arguments for finish(): {call.arguments['_parse_error']}"
            if not self._schema_repaired and self.steps < self.max_steps:
                self._schema_repaired = True
                return None, err
            return (
                self._build_result(
                    status=RunStatus.ERROR,
                    output=call.arguments.get("_raw_arguments"),
                    success=False,
                    partial=self._read_partial(),
                    error=err,
                ),
                None,
            )

        result_value = call.arguments.get("result")
        success = bool(call.arguments.get("success", False))

        # 1. Placeholder check (one-shot repair; accepted as-is on second attempt)
        if is_placeholder(result_value):
            if not self._placeholder_repaired and self.steps < self.max_steps:
                self._placeholder_repaired = True
                return None, PLACEHOLDER_REPAIR_PROMPT.format(preview=_preview_value(result_value))
            if self._output_adapter is None:
                return (
                    self._build_result(
                        status=RunStatus.COMPLETED,
                        output=result_value,
                        success=success,
                    ),
                    None,
                )

        # 2. Structured output validation (one-shot repair)
        if self._output_adapter is not None:
            try:
                validated = self._validate_structured_output(result_value)
            except (ValidationError, ValueError) as exc:
                if not self._schema_repaired and self.steps < self.max_steps:
                    self._schema_repaired = True
                    return None, SCHEMA_REPAIR_PROMPT.format(error=str(exc))
                return (
                    self._build_result(
                        status=RunStatus.ERROR,
                        output=result_value,
                        success=False,
                        partial=self._read_partial(),
                        error=f"Structured output validation failed: {exc}",
                    ),
                    None,
                )
            return (
                self._build_result(
                    status=RunStatus.COMPLETED,
                    output=validated,
                    success=success,
                ),
                None,
            )

        return (
            self._build_result(
                status=RunStatus.COMPLETED,
                output=result_value,
                success=success,
            ),
            None,
        )

    def _compute_cell_timeout(self) -> float:
        elapsed = time.monotonic() - self._start_time
        hard_remaining = max(0.1, self.timeout_s - elapsed)
        if self.timeout_s >= 10.0:
            delivery_remaining = self.delivery_at - elapsed
            if delivery_remaining > 1.0:
                return min(self.cell_timeout_s, delivery_remaining)
        return min(self.cell_timeout_s, hard_remaining)

    async def _execute_python_call(self, call: ToolCall) -> tuple[str, list[dict[str, str]]]:
        if self._finalizing:
            return (
                "Not executed: python() is disabled during the delivery-only turn. "
                "Call finish(result, success) now with what you have.",
                [],
            )

        if "_parse_error" in call.arguments:
            return (
                f"Error: invalid JSON arguments for python(): {call.arguments['_parse_error']}",
                [],
            )

        code = call.arguments.get("code")
        if not isinstance(code, str) or not code.strip():
            return "Error: python() requires a non-empty string 'code' argument.", []

        repl = self._ensure_repl()
        cell_timeout = self._compute_cell_timeout()
        cell_res = await repl.call(code, timeout=cell_timeout)
        text = cell_res.to_tool_text()

        if cell_res.images and not self.vision:
            text = (
                f"{text}\n"
                "[Screenshot saved to workspace; vision=False so image was not sent to model.]"
            )
            return text, []

        return text, list(cell_res.images)

    def _append_vision_message(self, images: list[dict[str, str]]) -> None:
        if not images or not self.vision:
            return
        content_parts: list[dict[str, Any]] = [
            {
                "type": "text",
                "text": f"[Attached {len(images)} screenshot(s) from the previous python() call]",
            }
        ]
        for img in images:
            media_type = img.get("media_type", "image/jpeg")
            data_b64 = img.get("data", "")
            content_parts.append({
                "type": "image_url",
                "image_url": {"url": f"data:{media_type};base64,{data_b64}"},
            })
        self.messages.append({"role": "user", "content": content_parts})

    async def run(self) -> Result:
        """Run the agent loop until finish, timeout, max_steps, or unrecoverable error."""
        self._start_time = time.monotonic()
        self._init_messages()

        try:
            while self.steps < self.max_steps:
                elapsed = time.monotonic() - self._start_time
                if elapsed >= self.timeout_s:
                    return self._build_budget_exhausted_result(RunStatus.TIMEOUT)

                self.steps += 1

                # Enter delivery-only turn at step budget boundary or delivery_at threshold.
                if not self._finalizing:
                    if self.max_steps > 1 and self.steps >= self.max_steps:
                        self._finalizing = True
                        self._budget_hit = RunStatus.MAX_STEPS
                    elif elapsed >= self.delivery_at:
                        self._finalizing = True
                        self._budget_hit = RunStatus.TIMEOUT

                    if self._finalizing:
                        self.messages.append({"role": "user", "content": DELIVERY_ONLY_PROMPT})

                # M4 context engineering: batch image pruning first, then client-side compaction.
                pruned = prune_images(
                    self.messages,
                    prune_at=self.prune_images_at,
                    keep=self.keep_image_messages,
                )
                if pruned is not None:
                    self.messages = pruned
                    self.image_prunes += 1

                remaining_s = max(0.05, self.timeout_s - (time.monotonic() - self._start_time))
                if not self._finalizing and remaining_s > 2.0:
                    compacted_msgs, summary_usage, did_compact = await compact_messages(
                        self.messages,
                        self.client,
                        task=self.task,
                        char_budget=self.context_char_budget,
                        timeout_s=min(60.0, remaining_s * 0.5),
                    )
                    self.usage = self.usage + summary_usage
                    if did_compact:
                        self.messages = compacted_msgs
                        self.compactions += 1

                tools = self._build_tools(delivery_only=self._finalizing)
                remaining_s = max(0.05, self.timeout_s - (time.monotonic() - self._start_time))

                try:
                    resp = await asyncio.wait_for(
                        self.client.chat(messages=self.messages, tools=tools),
                        timeout=remaining_s,
                    )
                except TimeoutError:
                    return self._build_budget_exhausted_result(RunStatus.TIMEOUT)
                except LLMError as exc:
                    return self._build_result(
                        status=RunStatus.ERROR,
                        success=False,
                        partial=self._read_partial(),
                        error=str(exc),
                    )

                self._accumulate_usage(resp)

                # Assign deterministic unique tool_call_ids for OpenAI history replay.
                resolved_calls: list[tuple[str, ToolCall]] = []
                for idx, tc in enumerate(resp.tool_calls):
                    call_id = tc.id or f"call_{self.steps}_{idx}"
                    resolved_calls.append((call_id, tc))

                assistant_msg: Message = {"role": "assistant", "content": resp.content or ""}
                if resolved_calls:
                    assistant_msg["tool_calls"] = [
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {
                                "name": tc.name,
                                "arguments": json.dumps(tc.arguments, ensure_ascii=False),
                            },
                        }
                        for call_id, tc in resolved_calls
                    ]
                self.messages.append(assistant_msg)

                # Pure text response (no tool calls)
                if not resolved_calls:
                    plain_text = resp.content
                    if (
                        is_placeholder(plain_text)
                        and not self._placeholder_repaired
                        and self.steps < self.max_steps
                    ):
                        self._placeholder_repaired = True
                        self.messages.append({
                            "role": "user",
                            "content": PLACEHOLDER_REPAIR_PROMPT.format(
                                preview=_preview_value(plain_text)
                            ),
                        })
                        continue
                    if self._output_adapter is not None:
                        try:
                            validated = self._validate_structured_output(plain_text)
                        except (ValidationError, ValueError) as exc:
                            if not self._schema_repaired and self.steps < self.max_steps:
                                self._schema_repaired = True
                                self.messages.append({
                                    "role": "user",
                                    "content": SCHEMA_REPAIR_PROMPT.format(error=str(exc)),
                                })
                                continue
                            return self._build_result(
                                status=RunStatus.ERROR,
                                output=plain_text,
                                success=False,
                                partial=self._read_partial(),
                                error=f"Structured output validation failed: {exc}",
                            )
                        return self._build_result(
                            status=RunStatus.COMPLETED,
                            output=validated,
                            success=True,
                        )
                    return self._build_result(
                        status=RunStatus.COMPLETED,
                        output=plain_text,
                        success=True,
                    )

                # Process tool calls sequentially, maintaining strict tool_call_id pairing.
                step_images: list[dict[str, str]] = []
                repair_requested = False

                for call_id, call in resolved_calls:
                    if repair_requested:
                        self.messages.append({
                            "role": "tool",
                            "tool_call_id": call_id,
                            "content": "Skipped because an earlier finish() call in this turn required repair.",
                        })
                        continue

                    if call.name == "finish":
                        final_result, repair_msg = self._evaluate_finish(call)
                        if final_result is not None:
                            return final_result
                        assert repair_msg is not None
                        self.messages.append({
                            "role": "tool",
                            "tool_call_id": call_id,
                            "content": repair_msg,
                        })
                        repair_requested = True
                    elif call.name == "python":
                        tool_text, cell_images = await self._execute_python_call(call)
                        self.messages.append({
                            "role": "tool",
                            "tool_call_id": call_id,
                            "content": tool_text,
                        })
                        step_images.extend(cell_images)
                    else:
                        self.messages.append({
                            "role": "tool",
                            "tool_call_id": call_id,
                            "content": f"Error: unknown tool '{call.name}'. Available tools: python, finish.",
                        })

                if step_images:
                    self._append_vision_message(step_images)

                # If this was a timeout-triggered delivery-only turn and the model
                # still did not deliver a final result, terminate with TIMEOUT fallback.
                if self._finalizing and self._budget_hit == RunStatus.TIMEOUT:
                    return self._build_budget_exhausted_result(RunStatus.TIMEOUT)

            return self._build_budget_exhausted_result(self._budget_hit or RunStatus.MAX_STEPS)
        finally:
            await self._cleanup_owned_resources()
