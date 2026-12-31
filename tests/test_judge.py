"""Zero-cost unit tests for M6-2 post-run LLM-as-a-Judge evaluator."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mini_browser_agent.judge import evaluate_run
from mini_browser_agent.llm import LLMError
from mini_browser_agent.models import Result, RunStatus, Usage

from .conftest import FakeLLM, text_response


@pytest.mark.asyncio
async def test_judge_passes_valid_json_and_tracks_cost() -> None:
    """Valid JSON response parses into JudgeVerdict with usage and cost."""
    verdict_json = json.dumps({
        "passed": True,
        "score": 0.95,
        "reason": "Output matches all required fields.",
        "issues": [],
    })
    llm = FakeLLM(
        [text_response(verdict_json, usage=Usage(input_tokens=500, output_tokens=100, requests=1))],
        input_cost_per_1m=1.0,
        output_cost_per_1m=2.0,
    )
    res = Result(status=RunStatus.COMPLETED, output={"title": "Example"}, success=True, steps=2)
    verdict = await evaluate_run(llm, task="Get title of example.com", result=res)

    assert verdict.passed is True
    assert verdict.score == pytest.approx(0.95)
    assert verdict.issues == []
    assert verdict.error is None
    assert verdict.usage == Usage(input_tokens=500, output_tokens=100, requests=1)
    assert verdict.cost == pytest.approx(0.0007)
    assert llm.requests[0]["tools"] is None


@pytest.mark.asyncio
async def test_judge_parses_fenced_json_and_includes_workspace_preview(tmp_path: Path) -> None:
    """Markdown-fenced JSON is parsed and workspace text files (not cells/) are previewed."""
    (tmp_path / "result.json").write_text('{"title": "Hello"}', encoding="utf-8")
    cells_dir = tmp_path / "cells"
    cells_dir.mkdir()
    (cells_dir / "0001.txt").write_text("NOISY_CELL_LOG", encoding="utf-8")

    fenced = (
        "Here is my audit:\n```json\n"
        '{"passed": false, "score": 0.4, "reason": "Missing h1", "issues": ["h1 absent"]}\n'
        "```"
    )
    llm = FakeLLM([text_response(fenced)])
    res = Result(status=RunStatus.COMPLETED, output={"title": "Hello"}, success=True, steps=3)
    verdict = await evaluate_run(
        llm,
        task="Get title and h1",
        result=res,
        workspace=tmp_path,
    )

    assert verdict.passed is False
    assert verdict.score == pytest.approx(0.4)
    assert verdict.issues == ["h1 absent"]
    prompt_text = llm.requests[0]["messages"][1]["content"]
    assert isinstance(prompt_text, str)
    assert "result.json" in prompt_text
    assert '{"title": "Hello"}' in prompt_text
    assert "NOISY_CELL_LOG" not in prompt_text


@pytest.mark.asyncio
async def test_judge_attaches_screenshots_only_when_vision_enabled(tmp_path: Path) -> None:
    """Screenshots are sent as image_url parts only when vision=True."""
    shots = tmp_path / "screenshots"
    shots.mkdir()
    (shots / "01.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")

    payload = '{"passed": true, "score": 1.0, "reason": "ok", "issues": []}'
    res = Result(status=RunStatus.COMPLETED, output="ok", success=True, steps=1)

    llm_no_vis = FakeLLM([text_response(payload)])
    await evaluate_run(llm_no_vis, task="t", result=res, workspace=tmp_path, vision=False)
    assert isinstance(llm_no_vis.requests[0]["messages"][1]["content"], str)

    llm_vis = FakeLLM([text_response(payload)])
    await evaluate_run(llm_vis, task="t", result=res, workspace=tmp_path, vision=True)
    vis_content = llm_vis.requests[0]["messages"][1]["content"]
    assert isinstance(vis_content, list)
    assert any(p.get("type") == "image_url" for p in vis_content)


@pytest.mark.asyncio
async def test_judge_handles_llm_error_and_malformed_json_gracefully() -> None:
    """LLM failures and invalid JSON return failed verdicts without raising."""
    res = Result(status=RunStatus.COMPLETED, output="x", success=True, steps=1)

    llm_err = FakeLLM([LLMError("503 down", status_code=503)])
    v1 = await evaluate_run(llm_err, task="t", result=res)
    assert v1.passed is False
    assert v1.score == 0.0
    assert v1.error is not None and "503 down" in v1.error

    llm_bad = FakeLLM([text_response("not valid json at all")])
    v2 = await evaluate_run(llm_bad, task="t", result=res)
    assert v2.passed is False
    assert v2.error is not None
