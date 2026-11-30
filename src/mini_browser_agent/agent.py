"""Agent main loop: orchestrates LLM tool-calling to accomplish browser tasks.

This is the M0 skeleton. The full implementation (tool execution, delivery
guarantees, context engineering) will be built in M1-M4.

Design reference: browser_use/agent/loop.py (Session, python, delivery_at, check_delivery)
All code independently implemented.
"""

from __future__ import annotations

import json
import time
from typing import Any

from .llm import LLMClient, Message
from .models import ChatResponse, Result, RunStatus, ToolCall, Usage
from .prompt import SYSTEM_PROMPT

# ── Tool definitions (OpenAI function-calling format) ──────────────

PYTHON_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "python",
        "description": "Execute Python code in the persistent REPL.",
        "parameters": {
            "type": "object",
            "properties": {"code": {"type": "string", "description": "Python code to execute."}},
            "required": ["code"],
        },
    },
}

FINISH_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "finish",
        "description": "Deliver the final result and end the task.",
        "parameters": {
            "type": "object",
            "properties": {
                "result": {"description": "The final result to deliver."},
                "success": {"type": "boolean", "description": "Whether the task succeeded."},
            },
            "required": ["result", "success"],
        },
    },
}

ALL_TOOLS: list[dict[str, Any]] = [PYTHON_TOOL, FINISH_TOOL]
DELIVERY_ONLY_TOOLS: list[dict[str, Any]] = [FINISH_TOOL]

# ── Placeholder result for partial fallback ────────────────────────

PLACEHOLDER_RESULTS = {"", "...", "…", "N/A", "null", "None"}


def is_placeholder(value: Any) -> bool:
    """Check if a finish result is a placeholder (empty, ellipsis, etc.).

    Used by the delivery repair logic (fully implemented in M3).
    """
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() in PLACEHOLDER_RESULTS or value.strip() == ""
    return False


class AgentLoop:
    """Minimal Agent main loop (M0 skeleton).

    Full implementation in M3 will add:
    - python(code) → Repl execution → text + screenshots
    - Delivery budget and delivery-only turn
    - Placeholder delivery repair
    - Structured output validation
    - partial.json fallback
    - Image pruning and context compaction (M4)
    """

    def __init__(
        self,
        client: LLMClient,
        task: str,
        *,
        max_steps: int = 50,
        timeout_s: float = 300.0,
        cell_timeout_s: float = 60.0,
        vision: bool = False,
    ):
        self.client = client
        self.task = task
        self.max_steps = max_steps
        self.timeout_s = timeout_s
        self.cell_timeout_s = cell_timeout_s
        self.vision = vision

        self.messages: list[Message] = []
        self.steps = 0
        self.usage = Usage()
        self._start_time: float = 0.0

    def _init_messages(self) -> None:
        """Build the initial message list: system prompt + user task."""
        self.messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": self.task},
        ]

    def _accumulate_usage(self, resp: ChatResponse) -> None:
        self.usage = self.usage + resp.usage

    def _handle_finish(self, call: ToolCall) -> Result:
        """Handle a finish tool call: extract result and build Result."""
        result_value = call.arguments.get("result")
        success = call.arguments.get("success", False)
        elapsed = time.monotonic() - self._start_time

        return Result(
            status=RunStatus.COMPLETED,
            output=result_value,
            success=success,
            steps=self.steps,
            duration_s=elapsed,
            usage=self.usage,
        )

    async def run(self) -> Result:
        """Run the agent loop until finish, timeout, or max_steps.

        M0 skeleton: handles finish calls directly. python() calls are not
        yet wired to a REPL (M1) — they raise NotImplementedError.
        """
        self._start_time = time.monotonic()
        self._init_messages()

        while self.steps < self.max_steps:
            elapsed = time.monotonic() - self._start_time
            if elapsed >= self.timeout_s:
                return Result(
                    status=RunStatus.TIMEOUT,
                    steps=self.steps,
                    duration_s=elapsed,
                    usage=self.usage,
                )

            self.steps += 1
            resp = await self.client.chat(
                messages=self.messages,
                tools=ALL_TOOLS,
            )
            self._accumulate_usage(resp)

            # Append assistant message to history
            assistant_msg: Message = {"role": "assistant", "content": resp.content or ""}
            if resp.tool_calls:
                assistant_msg["tool_calls"] = [
                    {
                        "id": tc.id or f"call_{i}",
                        "type": "function",
                        "function": {
                            "name": tc.name,
                            "arguments": json.dumps(tc.arguments, ensure_ascii=False),
                        },
                    }
                    for i, tc in enumerate(resp.tool_calls)
                ]
            self.messages.append(assistant_msg)

            # Process tool calls
            if not resp.tool_calls:
                # Pure text response — treat as implicit finish (M3 will refine)
                elapsed = time.monotonic() - self._start_time
                return Result(
                    status=RunStatus.COMPLETED,
                    output=resp.content,
                    success=True,
                    steps=self.steps,
                    duration_s=elapsed,
                    usage=self.usage,
                )

            for call in resp.tool_calls:
                if call.name == "finish":
                    return self._handle_finish(call)
                elif call.name == "python":
                    # M1 will wire this to the REPL engine.
                    # For M0, raise to make clear it's not yet implemented.
                    raise NotImplementedError(
                        "python() tool execution requires REPL engine (M1). "
                        "Use finish() in the smoke test."
                    )

        # Max steps reached
        elapsed = time.monotonic() - self._start_time
        return Result(
            status=RunStatus.MAX_STEPS,
            steps=self.steps,
            duration_s=elapsed,
            usage=self.usage,
        )
