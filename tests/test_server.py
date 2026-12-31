"""Integration tests for the M5 FastAPI service layer.

Uses ``httpx.ASGITransport``, ``FakeLLM``, and a local headless Chrome/Chromium
instance with ``data:`` URLs — zero external network access and zero paid API calls.
"""

from __future__ import annotations

import asyncio
import json
import os
import urllib.parse
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import HTTPException

from mini_browser_agent.cdp import HeadlessBrowser
from mini_browser_agent.config import ServerConfig
from mini_browser_agent.llm import LLMClient, LLMError, Message
from mini_browser_agent.models import ChatResponse, Usage
from mini_browser_agent.server import _resolve_workspace_file, create_app

from .conftest import FakeLLM, finish_call, python_call

pytestmark = pytest.mark.asyncio(loop_scope="module")

TERMINAL_STATUSES = frozenset({"completed", "timeout", "max_steps", "error"})


def _data_url(html: str) -> str:
    return "data:text/html;charset=utf-8," + urllib.parse.quote(html, safe="")


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def shared_browser() -> AsyncIterator[HeadlessBrowser]:
    async with HeadlessBrowser() as browser:
        yield browser


@asynccontextmanager
async def _running_client(app: Any) -> AsyncIterator[httpx.AsyncClient]:
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client,
    ):
        yield client


async def _poll_until_done(
    client: httpx.AsyncClient,
    run_id: str,
    *,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while loop.time() < deadline:
        resp = await client.get(f"/runs/{run_id}")
        assert resp.status_code == 200
        body = resp.json()
        if body["status"] in TERMINAL_STATUSES:
            return body
        await asyncio.sleep(0.05)
    raise AssertionError(f"Timed out waiting for run {run_id} to reach terminal status")


def _make_config(tmp_path: Path, *, max_concurrency: int = 2) -> ServerConfig:
    return ServerConfig(
        host="127.0.0.1",
        port=8000,
        max_concurrency=max_concurrency,
        workspace_root=str(tmp_path / "workspaces"),
        db_path=str(tmp_path / "runs.db"),
    )


async def test_health_endpoint_ok_and_degraded(
    tmp_path: Path,
    shared_browser: HeadlessBrowser,
) -> None:
    """/health reports ok when Chromium is alive and degraded when browser is stopped."""
    cfg = _make_config(tmp_path)
    app_ok = create_app(
        config=cfg,
        llm_client_factory=FakeLLM,
        browser=shared_browser,
        manage_browser=False,
        load_env=False,
    )
    async with _running_client(app_ok) as client:
        resp = await client.get("/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data == {
            "status": "ok",
            "browser_alive": True,
            "active_runs": 0,
            "max_concurrency": 2,
        }

    unstarted = HeadlessBrowser()
    app_degraded = create_app(
        config=cfg,
        llm_client_factory=FakeLLM,
        browser=unstarted,
        manage_browser=False,
        load_env=False,
    )
    async with _running_client(app_degraded) as client:
        resp = await client.get("/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "degraded"
        assert data["browser_alive"] is False
        assert data["active_runs"] == 0


async def test_submit_poll_files_and_path_traversal_protection(
    tmp_path: Path,
    shared_browser: HeadlessBrowser,
) -> None:
    """End-to-end submit -> poll -> file list/download, rejecting traversal attempts."""
    cfg = _make_config(tmp_path)
    secret_file = tmp_path / "workspaces" / "secret.txt"
    secret_file.parent.mkdir(parents=True, exist_ok=True)
    secret_file.write_text("TOP-SECRET-VALUE", encoding="utf-8")

    page_url = _data_url(
        "<!doctype html><html><head><title>Server Smoke</title></head>"
        "<body><h1>Hello M5</h1></body></html>"
    )
    code = (
        "import json, pathlib\n"
        f"info = goto({page_url!r})\n"
        "heading = js(\"document.querySelector('h1').textContent\")\n"
        "pathlib.Path('report.json').write_text("
        "json.dumps({'title': info['title'], 'heading': heading}), encoding='utf-8')\n"
        "pathlib.Path('nested').mkdir(exist_ok=True)\n"
        "pathlib.Path('nested/note.txt').write_text('nested-ok', encoding='utf-8')\n"
        "print(info['title'], heading)\n"
    )
    llm = FakeLLM(
        [
            python_call(code, usage=Usage(input_tokens=100, output_tokens=50, requests=1)),
            finish_call(
                result={"title": "Server Smoke", "heading": "Hello M5"},
                success=True,
                usage=Usage(input_tokens=120, output_tokens=30, requests=1),
            ),
        ],
        input_cost_per_1m=1.0,
        output_cost_per_1m=2.0,
    )

    app = create_app(
        config=cfg,
        llm_client_factory=lambda: llm,
        browser=shared_browser,
        manage_browser=False,
        load_env=False,
    )
    async with _running_client(app) as client:
        create_resp = await client.post("/runs", json={"task": "Read data URL", "max_steps": 5})
        assert create_resp.status_code == 202
        created = create_resp.json()
        run_id = created["run_id"]
        assert created["status"] == "running"

        record = await _poll_until_done(client, run_id)
        assert record["status"] == "completed"
        assert record["success"] is True
        assert record["steps"] == 2
        assert record["output"] == {"title": "Server Smoke", "heading": "Hello M5"}
        assert record["usage"] == {"input_tokens": 220, "output_tokens": 80, "requests": 2}
        assert record["cost"] == pytest.approx(0.00038)
        assert record["finished_at"] is not None
        assert record["error"] is None

        files_resp = await client.get(f"/runs/{run_id}/files")
        assert files_resp.status_code == 200
        paths = [entry["path"] for entry in files_resp.json()["files"]]
        assert "report.json" in paths
        assert "nested/note.txt" in paths

        report_resp = await client.get(f"/runs/{run_id}/files/report.json")
        assert report_resp.status_code == 200
        assert report_resp.json() == {"title": "Server Smoke", "heading": "Hello M5"}

        note_resp = await client.get(f"/runs/{run_id}/files/nested/note.txt")
        assert note_resp.status_code == 200
        assert note_resp.text == "nested-ok"

        # Path traversal defenses via URL-encoded payloads and direct resolver check
        for bad_path in (
            "%2e%2e/secret.txt",
            "nested/%2e%2e/%2e%2e/secret.txt",
            "..%5csecret.txt",
        ):
            bad_resp = await client.get(f"/runs/{run_id}/files/{bad_path}")
            assert bad_resp.status_code == 400
            assert "TOP-SECRET-VALUE" not in bad_resp.text

        with pytest.raises(HTTPException) as exc_info:
            _resolve_workspace_file(Path(cfg.workspace_root), run_id, "nested/../../secret.txt")
        assert exc_info.value.status_code == 400

        assert (await client.get(f"/runs/{run_id}/files/missing.txt")).status_code == 404
        assert (await client.get("/runs/nonexistent")).status_code == 404
        assert (await client.get("/runs/nonexistent/files")).status_code == 404
        assert (await client.get("/runs/nonexistent/files/a.txt")).status_code == 404


class _GatedLLM(LLMClient):
    """Test LLM that executes one python cell, waits on a barrier, then finishes."""

    def __init__(
        self,
        marker: str,
        page_url: str,
        entered_count: list[int],
        both_entered: asyncio.Event,
        release: asyncio.Event,
    ) -> None:
        self.marker = marker
        self.page_url = page_url
        self._entered_count = entered_count
        self._both_entered = both_entered
        self._release = release
        self._step = 0

    async def chat(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
    ) -> ChatResponse:
        self._step += 1
        if self._step == 1:
            code = (
                "import pathlib\n"
                f"info = goto({self.page_url!r})\n"
                f"pathlib.Path('marker.txt').write_text(info['title'], encoding='utf-8')\n"
                "print(info['title'])\n"
            )
            return python_call(code)

        self._entered_count[0] += 1
        if self._entered_count[0] >= 2:
            self._both_entered.set()
        await self._release.wait()
        return finish_call(result={"marker": self.marker}, success=True)


async def test_concurrency_isolation_and_429_limit(
    tmp_path: Path,
    shared_browser: HeadlessBrowser,
) -> None:
    """Two concurrent runs stay isolated, a 3rd gets 429, and tabs are closed on exit."""
    baseline_tabs = len(await shared_browser.list_tabs())
    entered_count = [0]
    both_entered = asyncio.Event()
    release = asyncio.Event()
    markers = iter(["alpha", "beta", "gamma"])

    def factory() -> LLMClient:
        marker = next(markers)
        if marker == "gamma":
            return FakeLLM([finish_call(result={"marker": "gamma"}, success=True)])
        url = _data_url(f"<!doctype html><html><head><title>tab-{marker}</title></head></html>")
        return _GatedLLM(marker, url, entered_count, both_entered, release)

    cfg = _make_config(tmp_path, max_concurrency=2)
    app = create_app(
        config=cfg,
        llm_client_factory=factory,
        browser=shared_browser,
        manage_browser=False,
        load_env=False,
    )
    async with _running_client(app) as client:
        r1 = await client.post("/runs", json={"task": "Run 1"})
        r2 = await client.post("/runs", json={"task": "Run 2"})
        assert r1.status_code == 202
        assert r2.status_code == 202
        run_id_1 = r1.json()["run_id"]
        run_id_2 = r2.json()["run_id"]

        await asyncio.wait_for(both_entered.wait(), timeout=20.0)

        health = (await client.get("/health")).json()
        assert health["active_runs"] == 2

        r3 = await client.post("/runs", json={"task": "Run 3 overflow"})
        assert r3.status_code == 429

        release.set()

        rec1, rec2 = await asyncio.gather(
            _poll_until_done(client, run_id_1),
            _poll_until_done(client, run_id_2),
        )
        assert rec1["status"] == "completed"
        assert rec2["status"] == "completed"
        assert {rec1["output"]["marker"], rec2["output"]["marker"]} == {"alpha", "beta"}

        file1 = (await client.get(f"/runs/{run_id_1}/files/marker.txt")).text
        file2 = (await client.get(f"/runs/{run_id_2}/files/marker.txt")).text
        assert file1 == f"tab-{rec1['output']['marker']}"
        assert file2 == f"tab-{rec2['output']['marker']}"

        # Give asyncio a moment to run finally cleanup after finish_run committed.
        await asyncio.sleep(0.1)
        assert len(await shared_browser.list_tabs()) == baseline_tabs

        r4 = await client.post("/runs", json={"task": "Run 4 after free"})
        assert r4.status_code == 202
        rec4 = await _poll_until_done(client, r4.json()["run_id"])
        assert rec4["status"] == "completed"
        assert rec4["output"] == {"marker": "gamma"}


async def test_sqlite_persistence_across_restart_and_pagination(
    tmp_path: Path,
    shared_browser: HeadlessBrowser,
) -> None:
    """Completed runs survive app restart and paginate newest-first."""
    cfg = _make_config(tmp_path)
    run_ids: list[str] = []

    app1 = create_app(
        config=cfg,
        llm_client_factory=lambda: FakeLLM([finish_call(result="ok", success=True)]),
        browser=shared_browser,
        manage_browser=False,
        load_env=False,
    )
    async with _running_client(app1) as client:
        for idx in range(1, 4):
            resp = await client.post("/runs", json={"task": f"Task #{idx}"})
            assert resp.status_code == 202
            run_id = resp.json()["run_id"]
            rec = await _poll_until_done(client, run_id)
            assert rec["status"] == "completed"
            run_ids.append(run_id)

    # Restart a fresh app instance pointing at the same SQLite database.
    app2 = create_app(
        config=cfg,
        llm_client_factory=FakeLLM,
        browser=shared_browser,
        manage_browser=False,
        load_env=False,
    )
    async with _running_client(app2) as client:
        single = await client.get(f"/runs/{run_ids[0]}")
        assert single.status_code == 200
        assert single.json()["task"] == "Task #1"
        assert single.json()["output"] == "ok"

        page1 = (await client.get("/runs?limit=2&offset=0")).json()
        assert page1["total"] == 3
        assert page1["limit"] == 2
        assert page1["offset"] == 0
        assert [r["run_id"] for r in page1["runs"]] == [run_ids[2], run_ids[1]]

        page2 = (await client.get("/runs?limit=2&offset=2")).json()
        assert page2["total"] == 3
        assert [r["run_id"] for r in page2["runs"]] == [run_ids[0]]


async def test_worker_env_excludes_llm_api_key(
    tmp_path: Path,
    shared_browser: HeadlessBrowser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """API key stays in the server process and never leaks into the REPL worker."""
    secret_key = "sk-secret-server-only-999"
    monkeypatch.setenv("LLM_API_KEY", secret_key)
    assert os.environ.get("LLM_API_KEY") == secret_key

    code = (
        "import json, os, pathlib\n"
        "leaked = {\n"
        "    'llm_api_key': os.environ.get('LLM_API_KEY'),\n"
        "    'secret_keys': [k for k in os.environ if 'KEY' in k.upper() or 'TOKEN' in k.upper()],\n"
        "}\n"
        "pathlib.Path('env_check.json').write_text(json.dumps(leaked), encoding='utf-8')\n"
        "print('checked')\n"
    )
    llm = FakeLLM([
        python_call(code),
        finish_call(result="checked", success=True),
    ])

    cfg = _make_config(tmp_path)
    app = create_app(
        config=cfg,
        llm_client_factory=lambda: llm,
        browser=shared_browser,
        manage_browser=False,
        load_env=False,
    )
    async with _running_client(app) as client:
        resp = await client.post("/runs", json={"task": "Inspect worker env"})
        assert resp.status_code == 202
        run_id = resp.json()["run_id"]
        rec = await _poll_until_done(client, run_id)
        assert rec["status"] == "completed"

        env_resp = await client.get(f"/runs/{run_id}/files/env_check.json")
        assert env_resp.status_code == 200
        env_data = json.loads(env_resp.text)
        assert env_data["llm_api_key"] is None
        assert "LLM_API_KEY" not in env_data["secret_keys"]

    # Parent server process retains its key.
    assert os.environ.get("LLM_API_KEY") == secret_key


async def test_validation_and_llm_error_cleanup(
    tmp_path: Path,
    shared_browser: HeadlessBrowser,
) -> None:
    """Blank tasks return 422; LLMError marks run error and still closes the browser tab."""
    baseline_tabs = len(await shared_browser.list_tabs())
    cfg = _make_config(tmp_path)
    app = create_app(
        config=cfg,
        llm_client_factory=lambda: FakeLLM([LLMError("upstream 500 boom", status_code=500)]),
        browser=shared_browser,
        manage_browser=False,
        load_env=False,
    )
    async with _running_client(app) as client:
        bad = await client.post("/runs", json={"task": "   "})
        assert bad.status_code == 422

        resp = await client.post("/runs", json={"task": "Trigger LLM failure"})
        assert resp.status_code == 202
        run_id = resp.json()["run_id"]
        rec = await _poll_until_done(client, run_id)
        assert rec["status"] == "error"
        assert rec["success"] is False
        assert rec["error"] is not None
        assert "upstream 500 boom" in rec["error"]

        await asyncio.sleep(0.1)
        assert len(await shared_browser.list_tabs()) == baseline_tabs


async def test_static_web_ui_served_without_shadowing_api(
    tmp_path: Path,
    shared_browser: HeadlessBrowser,
) -> None:
    """Static Web UI assets are served at / and /static without shadowing API routes."""
    cfg = _make_config(tmp_path)
    app = create_app(
        config=cfg,
        llm_client_factory=FakeLLM,
        browser=shared_browser,
        manage_browser=False,
        load_env=False,
    )
    async with _running_client(app) as client:
        index_resp = await client.get("/")
        assert index_resp.status_code == 200
        assert "text/html" in index_resp.headers.get("content-type", "")
        assert "mini-browser-agent" in index_resp.text
        assert 'id="run-form"' in index_resp.text
        assert "/static/style.css" in index_resp.text
        assert "/static/app.js" in index_resp.text

        css_resp = await client.get("/static/style.css")
        assert css_resp.status_code == 200
        assert "text/css" in css_resp.headers.get("content-type", "")

        js_resp = await client.get("/static/app.js")
        assert js_resp.status_code == 200
        assert "javascript" in js_resp.headers.get("content-type", "")
        assert "/runs" in js_resp.text
        assert "/health" in js_resp.text
        assert "DELETE" in js_resp.text
        assert "操作" in index_resp.text

        # Ensure API endpoints remain unshadowed.
        health_resp = await client.get("/health")
        assert health_resp.status_code == 200
        assert health_resp.json()["browser_alive"] is True

        runs_resp = await client.get("/runs")
        assert runs_resp.status_code == 200
        assert runs_resp.json()["total"] == 0


async def test_delete_run_completed_running_conflict_and_missing(
    tmp_path: Path,
    shared_browser: HeadlessBrowser,
) -> None:
    """DELETE /runs/{id} returns 404 for missing, 409 for active, and deletes terminal runs."""
    entered_count = [0]
    both_entered = asyncio.Event()
    release = asyncio.Event()
    page_url = _data_url("<!doctype html><html><head><title>delete-me</title></head></html>")

    def factory() -> LLMClient:
        # Mark immediately on first llm call after python cell executes.
        class _SingleGateLLM(_GatedLLM):
            async def chat(
                self,
                messages: list[Message],
                tools: list[dict[str, Any]] | None = None,
                tool_choice: str | dict[str, Any] | None = None,
            ) -> ChatResponse:
                self._step += 1
                if self._step == 1:
                    code = (
                        "import pathlib\n"
                        f"info = goto({self.page_url!r})\n"
                        "pathlib.Path('marker.txt').write_text(info['title'], encoding='utf-8')\n"
                    )
                    return python_call(code)
                self._entered_count[0] += 1
                self._both_entered.set()
                await self._release.wait()
                return finish_call(result={"deleted": False}, success=True)

        return _SingleGateLLM("del", page_url, entered_count, both_entered, release)

    cfg = _make_config(tmp_path)
    app = create_app(
        config=cfg,
        llm_client_factory=factory,
        browser=shared_browser,
        manage_browser=False,
        load_env=False,
    )
    async with _running_client(app) as client:
        assert (await client.delete("/runs/nonexistent")).status_code == 404

        create_resp = await client.post("/runs", json={"task": "Task to delete"})
        assert create_resp.status_code == 202
        run_id = create_resp.json()["run_id"]

        await asyncio.wait_for(both_entered.wait(), timeout=20.0)

        conflict = await client.delete(f"/runs/{run_id}")
        assert conflict.status_code == 409
        assert (await client.get(f"/runs/{run_id}")).status_code == 200

        release.set()
        rec = await _poll_until_done(client, run_id)
        assert rec["status"] == "completed"

        ws_dir = Path(cfg.workspace_root) / run_id
        assert (ws_dir / "marker.txt").is_file()

        # Give asyncio a moment to run finally cleanup and release _active_run_ids.
        await asyncio.sleep(0.1)

        del_resp = await client.delete(f"/runs/{run_id}")
        assert del_resp.status_code == 200
        assert del_resp.json() == {"run_id": run_id, "deleted": True}

        assert (await client.get(f"/runs/{run_id}")).status_code == 404
        assert (await client.get("/runs")).json()["total"] == 0
        assert not ws_dir.exists()
