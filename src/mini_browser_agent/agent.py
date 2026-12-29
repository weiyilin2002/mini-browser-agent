"""Agent main loop: orchestrates LLM tool-calling, REPL execution, and delivery guarantees.

Implements M3 core loop mechanisms:
- ``python(code)`` -> persistent ``Repl.call()`` -> text + optional multimodal screenshots
- ``finish(result, success)`` -> placeholder & Pydantic ``TypeAdapter`` validation -> ``Result``
- Time & step budgets with ``delivery_at`` delivery-only turn (``python`` removed & refused)
- One-shot repair turns for placeholder deliverables and structured schema mismatches
- ``partial.json`` fallback on timeout / max_steps, and graceful ``RunStatus.ERROR`` on LLM faults

Context engineering (image pruning & summary compaction) will be added in M4.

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

        self._output_adapter: TypeAdapter[Any] | None = (
            TypeAdapter(output_model) if output_model is not None else None
        )
        self._output_schema: dict[str, Any] | None = (
            self._output_adapter.json_schema() if self._output_adapter is not None else None
        )

        self.messages: list[Message] = []
        self.steps = 0
        self.usage = Usage()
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
        finish_tool["function"]["parameters"]["properties"]["result"] = {
            "description": "Final result conforming to the required JSON schema.",
        }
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
