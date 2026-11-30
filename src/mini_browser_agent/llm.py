"""LLM client: OpenAI-compatible chat-completions protocol.

This module defines the LLMClient interface and a production implementation
using httpx. The interface is also implemented by FakeLLM in tests for
deterministic, zero-cost testing.

Production implementation (OpenAIClient) and retry logic will be added in M3.
For M0, only the interface is defined.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from .models import ChatResponse

# Type alias for chat messages in OpenAI format
Message = dict[str, Any]


class LLMClient(ABC):
    """Abstract interface for LLM chat clients.

    Both the production OpenAIClient and the test FakeLLM implement this
    interface, enabling zero-cost deterministic testing.
    """

    @abstractmethod
    async def chat(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
    ) -> ChatResponse:
        """Send a chat-completions request and return a parsed response.

        Args:
            messages: List of message dicts in OpenAI format
                ({"role": "system"/"user"/"assistant"/"tool", ...}).
            tools: List of tool definitions in OpenAI function-calling format.
            tool_choice: "auto", "required", "none", or a specific tool selection.

        Returns:
            Parsed ChatResponse with content, tool_calls, finish_reason, and usage.
        """
        ...
