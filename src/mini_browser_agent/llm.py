"""LLM client: OpenAI-compatible chat-completions protocol with transient retry.

Defines the ``LLMClient`` abstract interface (implemented by both production
``OpenAIClient`` and test ``FakeLLM``) and the ``httpx``-based ``OpenAIClient``:
- Configurable base_url, model, vision_model, api_key, timeout, and retry count.
- Transient failure classification (HTTP 408 / 429 / 5xx, timeouts, transport
  errors) with single-shot (or configured) backoff retry respecting
  ``Retry-After`` capped at 10 seconds.
- Immediate fail-fast ``LLMError`` on non-transient HTTP errors (400, 401, etc.).

Design reference: browser-use v1.0.10 ``browser_use/llm/__init__.py``.
All code independently implemented.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import email.utils
import json
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from .config import LLMConfig
from .models import ChatResponse, ToolCall, Usage

# Type alias for chat messages in OpenAI format
Message = dict[str, Any]

MAX_RETRY_DELAY_S = 10.0
DEFAULT_BACKOFF_BASE_S = 1.0
TRANSIENT_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})


class LLMError(RuntimeError):
    """Raised when an LLM request fails permanently or exhausts transient retries."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        transient: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.transient = transient


def is_transient_status(status_code: int) -> bool:
    """Return True if an HTTP status code represents a transient provider fault."""
    return status_code in TRANSIENT_STATUS_CODES or 500 <= status_code < 600


def compute_retry_delay(
    response: httpx.Response | None,
    attempt: int,
    *,
    base_delay_s: float = DEFAULT_BACKOFF_BASE_S,
    max_delay_s: float = MAX_RETRY_DELAY_S,
) -> float:
    """Compute backoff delay in seconds, honoring ``Retry-After`` capped at ``max_delay_s``."""
    if response is not None:
        raw_header = response.headers.get("Retry-After")
        if raw_header:
            stripped = raw_header.strip()
            try:
                parsed_seconds = float(stripped)
                return max(0.0, min(parsed_seconds, max_delay_s))
            except ValueError:
                try:
                    retry_dt = email.utils.parsedate_to_datetime(stripped)
                    if retry_dt.tzinfo is None:
                        retry_dt = retry_dt.replace(tzinfo=dt.UTC)
                    delta = (retry_dt - dt.datetime.now(dt.UTC)).total_seconds()
                    return max(0.0, min(delta, max_delay_s))
                except (TypeError, ValueError, OverflowError):
                    pass

    delay = base_delay_s * (2**attempt)
    return max(0.0, min(delay, max_delay_s))


def _has_image_content(messages: list[Message]) -> bool:
    """Check whether any message in the conversation carries multimodal image parts."""
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    return True
    return False


def _parse_tool_arguments(raw_args: Any) -> dict[str, Any]:
    """Parse tool-call ``function.arguments`` safely into a dictionary."""
    if raw_args is None or raw_args == "":
        return {}
    if isinstance(raw_args, dict):
        return raw_args
    if isinstance(raw_args, str):
        try:
            parsed = json.loads(raw_args)
        except json.JSONDecodeError as exc:
            return {"_raw_arguments": raw_args, "_parse_error": str(exc)}
        if isinstance(parsed, dict):
            return parsed
        return {"value": parsed}
    return {"value": raw_args}


def _extract_message_content(raw_content: Any) -> str | None:
    """Normalize provider message content (string, list of text blocks, or None)."""
    if raw_content is None:
        return None
    if isinstance(raw_content, str):
        return raw_content
    if isinstance(raw_content, list):
        texts = [
            str(part.get("text", ""))
            for part in raw_content
            if isinstance(part, dict) and part.get("type") == "text"
        ]
        return "".join(texts) if texts else None
    return str(raw_content)


class LLMClient(ABC):
    """Abstract interface for LLM chat clients.

    Both the production ``OpenAIClient`` and the test ``FakeLLM`` implement this
    interface, enabling zero-cost deterministic testing.
    """

    @abstractmethod
    async def chat(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
    ) -> ChatResponse:
        """Send a chat-completions request and return a parsed response."""
        ...

    def estimate_cost(self, usage: Usage) -> float:
        """Estimate total monetary cost for ``usage``. Defaults to 0.0."""
        return 0.0


class OpenAIClient(LLMClient):
    """OpenAI-compatible chat-completions client using ``httpx``."""

    def __init__(
        self,
        config: LLMConfig | None = None,
        *,
        http_client: httpx.AsyncClient | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.config = config or LLMConfig.from_env()
        self._client = http_client
        self._owns_client = http_client is None
        self._sleep_fn = sleep_fn

    async def __aenter__(self) -> OpenAIClient:
        self._ensure_client()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.config.timeout_s)
            self._owns_client = True
        return self._client

    async def close(self) -> None:
        """Close the underlying HTTP client if owned by this instance."""
        client, self._client = self._client, None
        if client is not None and self._owns_client:
            await client.aclose()

    def estimate_cost(self, usage: Usage) -> float:
        return self.config.estimate_cost(usage)

    def _select_model(self, messages: list[Message]) -> str:
        if self.config.vision_model and _has_image_content(messages):
            return self.config.vision_model
        return self.config.model

    def _parse_response(self, data: dict[str, Any]) -> ChatResponse:
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise LLMError(f"Malformed chat-completions response: missing choices ({data!r})")

        first = choices[0] if isinstance(choices[0], dict) else {}
        msg = first.get("message") if isinstance(first.get("message"), dict) else {}
        content = _extract_message_content(msg.get("content"))

        parsed_calls: list[ToolCall] = []
        raw_calls = msg.get("tool_calls")
        if isinstance(raw_calls, list):
            for idx, item in enumerate(raw_calls):
                if not isinstance(item, dict):
                    continue
                fn = item.get("function") if isinstance(item.get("function"), dict) else {}
                name = str(fn.get("name") or "")
                if not name:
                    continue
                call_id = str(item.get("id") or f"call_{idx}")
                parsed_calls.append(
                    ToolCall(
                        id=call_id,
                        name=name,
                        arguments=_parse_tool_arguments(fn.get("arguments")),
                    )
                )

        usage_obj = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        usage = Usage(
            input_tokens=int(usage_obj.get("prompt_tokens", 0) or 0),
            output_tokens=int(usage_obj.get("completion_tokens", 0) or 0),
            requests=1,
        )

        return ChatResponse(
            content=content,
            tool_calls=parsed_calls,
            finish_reason=str(first.get("finish_reason") or ""),
            usage=usage,
        )

    async def chat(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
    ) -> ChatResponse:
        """Send a chat-completions request with transient single-backoff retry."""
        client = self._ensure_client()
        url = f"{self.config.base_url.rstrip('/')}/chat/completions"

        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"

        payload: dict[str, Any] = {
            "model": self._select_model(messages),
            "messages": messages,
        }
        if tools:
            payload["tools"] = tools
        if tool_choice is not None:
            payload["tool_choice"] = tool_choice

        max_attempts = max(1, 1 + self.config.max_retries)
        last_error: LLMError | None = None

        for attempt in range(max_attempts):
            response: httpx.Response | None = None
            try:
                response = await client.post(url, headers=headers, json=payload)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = LLMError(
                    f"LLM transport error ({type(exc).__name__}): {exc}",
                    transient=True,
                )
                if attempt + 1 < max_attempts:
                    delay = compute_retry_delay(None, attempt)
                    await self._sleep_fn(delay)
                    continue
                raise last_error from exc

            if response.status_code == 200:
                try:
                    body = response.json()
                except ValueError as exc:
                    raise LLMError(
                        f"LLM returned invalid JSON body: {response.text[:300]}",
                        status_code=response.status_code,
                    ) from exc
                if not isinstance(body, dict):
                    raise LLMError(
                        f"LLM returned non-object JSON payload: {type(body).__name__}",
                        status_code=response.status_code,
                    )
                return self._parse_response(body)

            detail = response.text[:500].strip()
            transient = is_transient_status(response.status_code)
            last_error = LLMError(
                f"LLM HTTP {response.status_code}: {detail or response.reason_phrase}",
                status_code=response.status_code,
                transient=transient,
            )
            if transient and attempt + 1 < max_attempts:
                delay = compute_retry_delay(response, attempt)
                await self._sleep_fn(delay)
                continue
            raise last_error

        assert last_error is not None
        raise last_error
