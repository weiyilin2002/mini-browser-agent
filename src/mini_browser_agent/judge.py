"""Post-run LLM-as-a-Judge evaluator (M6-2).

Independently evaluates whether an agent run's delivered output and workspace
artifacts actually satisfy the original task, rather than trusting the model's
self-reported ``success`` flag.

Design reference: browser-use v1.0.10 ``browser_use/agent/judge.py``.
All code independently implemented.
"""

from __future__ import annotations

import asyncio
import base64
import json
import mimetypes
import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from .llm import LLMClient, LLMError, Message
from .models import Result, Usage

TEXT_PREVIEW_EXTS = frozenset({".json", ".txt", ".md", ".csv"})
IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg"})
MAX_JUDGE_IMAGES = 2
_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)

JUDGE_SYSTEM_PROMPT = """You are an independent evaluator auditing the result of a browser automation agent.
Do NOT blindly trust the agent's self-reported success flag. Judge strictly against the original task and the observed evidence (delivered output, run status, error, and workspace artifacts).

Respond ONLY with a valid JSON object matching this exact schema:
{
  "passed": true or false,
  "score": number between 0.0 and 1.0,
  "reason": "concise explanation grounded in evidence",
  "issues": ["list of concrete problems or empty list if passed"]
}"""


class _RawJudgePayload(BaseModel):
    passed: bool
    score: float = Field(ge=0.0, le=1.0)
    reason: str
    issues: list[str] = Field(default_factory=list)


class JudgeVerdict(BaseModel):
    """Structured verdict returned by ``evaluate_run()``."""

    passed: bool
    score: float = Field(ge=0.0, le=1.0)
    reason: str
    issues: list[str] = Field(default_factory=list)
    usage: Usage = Field(default_factory=Usage)
    cost: float = 0.0
    error: str | None = None


def _extract_json_text(raw: str) -> str:
    """Strip optional Markdown code fences and isolate the JSON object body."""
    stripped = raw.strip()
    fence_match = _FENCE_RE.search(stripped)
    if fence_match:
        stripped = fence_match.group(1).strip()

    start = stripped.find("{")
    end = stripped.rfind("}")
    if start != -1 and end != -1 and end > start:
        return stripped[start : end + 1]
    return stripped


def _collect_workspace_evidence(
    workspace: Path | None,
    *,
    vision: bool,
    max_files: int = 20,
    max_preview_chars: int = 2000,
) -> tuple[str, list[dict[str, str]]]:
    """Summarize workspace files and optionally encode recent screenshots."""
    if workspace is None or not workspace.is_dir():
        return "(no workspace artifacts)", []

    all_files = sorted(
        (p for p in workspace.rglob("*") if p.is_file() and p.resolve().is_relative_to(workspace)),
        key=lambda p: p.relative_to(workspace).as_posix(),
    )
    if not all_files:
        return "(workspace is empty)", []

    rel_paths = [p.relative_to(workspace).as_posix() for p in all_files]
    listed = rel_paths[:max_files]
    lines = ["Workspace files: " + ", ".join(listed)]
    if len(rel_paths) > max_files:
        lines.append(f"... ({len(rel_paths) - max_files} more files omitted)")

    previews_added = 0
    for path in all_files:
        rel = path.relative_to(workspace).as_posix()
        if rel.startswith("cells/"):
            continue
        if path.suffix.lower() not in TEXT_PREVIEW_EXTS:
            continue
        if previews_added >= 5:
            break
        try:
            content = path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if not content:
            continue
        snippet = (
            content
            if len(content) <= max_preview_chars
            else f"{content[:max_preview_chars]}\n... [truncated]"
        )
        lines.append(f"\n--- File: {rel} ---\n{snippet}")
        previews_added += 1

    images: list[dict[str, str]] = []
    if vision:
        img_candidates = sorted(
            (p for p in all_files if p.suffix.lower() in IMAGE_EXTS),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:MAX_JUDGE_IMAGES]
        for img_path in reversed(img_candidates):
            try:
                raw_bytes = img_path.read_bytes()
            except OSError:
                continue
            mime, _ = mimetypes.guess_type(img_path.name)
            media_type = mime or "image/png"
            images.append({
                "media_type": media_type,
                "data": base64.b64encode(raw_bytes).decode("ascii"),
            })

    return "\n".join(lines), images


async def evaluate_run(
    client: LLMClient,
    *,
    task: str,
    result: Result,
    workspace: Path | str | None = None,
    vision: bool = False,
    timeout_s: float = 60.0,
) -> JudgeVerdict:
    """Evaluate a completed (or failed) agent run using an independent LLM call."""
    ws_path = Path(workspace).resolve() if workspace is not None else None
    evidence_text, images = _collect_workspace_evidence(ws_path, vision=vision)

    output_rendered = (
        json.dumps(result.output, ensure_ascii=False, indent=2, default=str)
        if not isinstance(result.output, str)
        else result.output
    )
    user_text = (
        f"## Original Task\n{task}\n\n"
        f"## Agent Run Summary\n"
        f"- status: {result.status}\n"
        f"- self_reported_success: {result.success}\n"
        f"- steps: {result.steps}\n"
        f"- duration_s: {result.duration_s:.2f}\n"
        f"- error: {result.error or 'None'}\n\n"
        f"## Delivered Output\n{output_rendered}\n\n"
        f"## Workspace Evidence\n{evidence_text}\n"
    )

    user_content: str | list[dict[str, Any]]
    if vision and images:
        parts: list[dict[str, Any]] = [{"type": "text", "text": user_text}]
        for img in images:
            parts.append({
                "type": "image_url",
                "image_url": {"url": f"data:{img['media_type']};base64,{img['data']}"},
            })
        user_content = parts
    else:
        user_content = user_text

    messages: list[Message] = [
        {"role": "system", "content": JUDGE_SYSTEM_PROMPT},
        {"role": "user", "content": user_content},
    ]

    usage = Usage()
    cost = 0.0
    try:
        resp = await asyncio.wait_for(
            client.chat(messages=messages, tools=None),
            timeout=timeout_s,
        )
        usage = resp.usage
        cost = client.estimate_cost(usage)
        raw_content = (resp.content or "").strip()
        if not raw_content:
            raise ValueError("Judge returned empty content")
        json_text = _extract_json_text(raw_content)
        parsed = _RawJudgePayload.model_validate_json(json_text)
        return JudgeVerdict(
            passed=parsed.passed,
            score=parsed.score,
            reason=parsed.reason,
            issues=parsed.issues,
            usage=usage,
            cost=cost,
        )
    except (LLMError, TimeoutError, ValueError, ValidationError) as exc:
        return JudgeVerdict(
            passed=False,
            score=0.0,
            reason="Judge evaluation failed",
            issues=[str(exc)],
            usage=usage,
            cost=cost,
            error=str(exc),
        )
