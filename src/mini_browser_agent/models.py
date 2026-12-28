"""Data models for mini-browser-agent.

Defines the core data structures used across the LLM client, Agent loop, and
service layer. All models are pydantic BaseModel for validation and serialization.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class Usage(BaseModel):
    """Token and request usage tracking for a single run."""

    input_tokens: int = 0
    output_tokens: int = 0
    requests: int = 0

    def __add__(self, other: Usage) -> Usage:
        return Usage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            requests=self.requests + other.requests,
        )


class ToolCall(BaseModel):
    """A single tool call requested by the LLM."""

    id: str = ""
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ChatResponse(BaseModel):
    """Parsed response from an OpenAI-compatible chat-completions endpoint.

    Attributes:
        content: Text content of the assistant message (may be None for
            pure tool-call responses).
        tool_calls: List of tool calls the model wants to execute.
        finish_reason: Raw finish reason from the API (stop, tool_calls, length, etc.).
        usage: Token usage for this request.
    """

    content: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    finish_reason: str = ""
    usage: Usage = Field(default_factory=Usage)


class RunStatus(StrEnum):
    """Terminal status of an agent run."""

    COMPLETED = "completed"
    TIMEOUT = "timeout"
    MAX_STEPS = "max_steps"
    ERROR = "error"


class Result(BaseModel):
    """Final result of an agent run.

    This is the top-level deliverable returned by the Agent loop and exposed
    via the HTTP API.
    """

    status: RunStatus = RunStatus.COMPLETED
    output: Any = None
    success: bool = False
    steps: int = 0
    duration_s: float = 0.0
    usage: Usage = Field(default_factory=Usage)
    cost: float = 0.0
    partial: dict[str, Any] | None = None
    error: str | None = None


class CellResult(BaseModel):
    """Structured result returned by executing a single REPL cell."""

    n: int
    output: str = ""
    error: str | None = None
    error_type: str | None = None
    value: Any = None
    images: list[dict[str, str]] = Field(default_factory=list)
    output_file: str = ""
    timed_out: bool = False
    restarted: bool = False
    truncated: bool = False

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)

    def to_tool_text(self) -> str:
        """Format cell output and error text for sending back to the LLM."""
        parts: list[str] = []
        if self.output:
            trimmed = self.output.rstrip()
            if trimmed:
                parts.append(trimmed)
        if self.error:
            parts.append(self.error)
        return "\n".join(parts) if parts else "(no output)"
