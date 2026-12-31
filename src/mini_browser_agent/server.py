"""FastAPI service layer for mini-browser-agent (M5).

Provides:
- ``RunStore``: async SQLite persistence (``aiosqlite``, WAL mode)
- ``RunManager``: bounded concurrency (429 on saturation), per-run workspace &
  independent Chromium tab isolation, graceful cleanup & restart recovery
- ``create_app(...)`` factory (injectable config/LLM/browser for zero-cost tests)
  and module-level ``app`` for ``uvicorn mini_browser_agent.server:app``
- REST routes: ``POST /runs``, ``GET /runs``, ``GET /runs/{run_id}``,
  ``GET /runs/{run_id}/files``, ``GET /runs/{run_id}/files/{file_path:path}``,
  and ``GET /health``
"""

import asyncio
import contextlib
import datetime as dt
import inspect
import json
import logging
import shutil
import time
import uuid
from collections.abc import AsyncIterator, Callable, Collection
from contextlib import asynccontextmanager
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Annotated, Any

import aiosqlite
import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from .agent import AgentLoop
from .cdp import BrowserTab, HeadlessBrowser
from .config import LLMConfig, ServerConfig
from .llm import LLMClient, OpenAIClient
from .models import Result, RunStatus, Usage

logger = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).resolve().parent / "static"


def _utc_now() -> str:
    return dt.datetime.now(dt.UTC).isoformat()


# ── API request / response models ──────────────────────────────────


class CreateRunRequest(BaseModel):
    """Payload for ``POST /runs``."""

    task: str = Field(..., min_length=1)
    max_steps: int = Field(default=50, ge=1, le=500)
    timeout: float = Field(default=300.0, gt=0.0, le=3600.0)
    cell_timeout: float = Field(default=60.0, gt=0.0, le=600.0)
    vision: bool = False

    @field_validator("task")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("task must not be empty")
        return cleaned


class CreateRunResponse(BaseModel):
    """Immediate response returned when a run is accepted."""

    run_id: str
    status: str = "running"


class DeleteRunResponse(BaseModel):
    """Confirmation returned after deleting a terminal run."""

    run_id: str
    deleted: bool = True


class RunRecord(BaseModel):
    """Persisted representation of a single run."""

    run_id: str
    task: str
    status: str
    output: Any = None
    success: bool = False
    steps: int = 0
    duration_s: float = 0.0
    usage: Usage = Field(default_factory=Usage)
    cost: float = 0.0
    partial: dict[str, Any] | None = None
    error: str | None = None
    created_at: str
    finished_at: str | None = None


class RunListResponse(BaseModel):
    """Paginated list of run records."""

    runs: list[RunRecord]
    total: int
    limit: int
    offset: int


class FileEntry(BaseModel):
    """Metadata for a single file inside a run workspace."""

    path: str
    size: int
    modified_at: str


class RunFilesResponse(BaseModel):
    """Listing of files generated inside a run workspace."""

    run_id: str
    files: list[FileEntry]


class HealthResponse(BaseModel):
    """Service liveness and browser readiness status."""

    status: str
    browser_alive: bool
    active_runs: int
    max_concurrency: int


# ── SQLite persistence (aiosqlite, WAL mode) ───────────────────────


def _row_to_record(row: aiosqlite.Row) -> RunRecord:
    output = json.loads(row["output_json"]) if row["output_json"] is not None else None
    usage_data = json.loads(row["usage_json"]) if row["usage_json"] else {}
    partial = json.loads(row["partial_json"]) if row["partial_json"] is not None else None
    return RunRecord(
        run_id=str(row["run_id"]),
        task=str(row["task"]),
        status=str(row["status"]),
        output=output,
        success=bool(row["success"]),
        steps=int(row["steps"]),
        duration_s=float(row["duration_s"]),
        usage=Usage.model_validate(usage_data),
        cost=float(row["cost"]),
        partial=partial,
        error=row["error"],
        created_at=str(row["created_at"]),
        finished_at=row["finished_at"],
    )


class RunStore:
    """Async SQLite repository for run history."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    @asynccontextmanager
    async def _connect(self) -> AsyncIterator[aiosqlite.Connection]:
        async with aiosqlite.connect(self.db_path) as conn:
            conn.row_factory = aiosqlite.Row
            await conn.execute("PRAGMA busy_timeout=5000")
            await conn.execute("PRAGMA synchronous=NORMAL")
            yield conn

    async def init(self) -> None:
        """Create database parent directory, enable WAL mode, and initialize schema."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        async with self._connect() as conn:
            await conn.execute("PRAGMA journal_mode=WAL")
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    task TEXT NOT NULL,
                    status TEXT NOT NULL,
                    output_json TEXT,
                    success INTEGER NOT NULL DEFAULT 0,
                    steps INTEGER NOT NULL DEFAULT 0,
                    duration_s REAL NOT NULL DEFAULT 0.0,
                    usage_json TEXT NOT NULL,
                    cost REAL NOT NULL DEFAULT 0.0,
                    partial_json TEXT,
                    error TEXT,
                    created_at TEXT NOT NULL,
                    finished_at TEXT
                )
                """
            )
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_runs_created_at ON runs (created_at DESC)"
            )
            await conn.commit()

    async def mark_stale_running_as_error(self) -> None:
        """Mark runs left in ``running`` state after an unclean shutdown as ``error``."""
        async with self._connect() as conn:
            await conn.execute(
                """
                UPDATE runs
                SET status = ?, error = ?, finished_at = ?
                WHERE status = 'running'
                """,
                (str(RunStatus.ERROR), "Interrupted by server restart", _utc_now()),
            )
            await conn.commit()

    async def create_run(self, run_id: str, task: str, created_at: str) -> None:
        """Insert a new run row in ``running`` status."""
        async with self._connect() as conn:
            await conn.execute(
                """
                INSERT INTO runs (
                    run_id, task, status, output_json, success, steps,
                    duration_s, usage_json, cost, partial_json, error,
                    created_at, finished_at
                ) VALUES (?, ?, 'running', NULL, 0, 0, 0.0, ?, 0.0, NULL, NULL, ?, NULL)
                """,
                (run_id, task, Usage().model_dump_json(), created_at),
            )
            await conn.commit()

    async def finish_run(self, run_id: str, result: Result, finished_at: str) -> None:
        """Persist the terminal ``Result`` for ``run_id``."""
        output_json = (
            json.dumps(result.output, ensure_ascii=False, default=str)
            if result.output is not None
            else None
        )
        partial_json = (
            json.dumps(result.partial, ensure_ascii=False, default=str)
            if result.partial is not None
            else None
        )
        async with self._connect() as conn:
            await conn.execute(
                """
                UPDATE runs
                SET status = ?, output_json = ?, success = ?, steps = ?,
                    duration_s = ?, usage_json = ?, cost = ?, partial_json = ?,
                    error = ?, finished_at = ?
                WHERE run_id = ?
                """,
                (
                    str(result.status),
                    output_json,
                    int(result.success),
                    result.steps,
                    result.duration_s,
                    result.usage.model_dump_json(),
                    result.cost,
                    partial_json,
                    result.error,
                    finished_at,
                    run_id,
                ),
            )
            await conn.commit()

    async def get_run(self, run_id: str) -> RunRecord | None:
        """Fetch a single run record by ID, or ``None`` if absent."""
        async with (
            self._connect() as conn,
            conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)) as cursor,
        ):
            row = await cursor.fetchone()
        return _row_to_record(row) if row is not None else None

    async def delete_run(self, run_id: str) -> bool:
        """Delete a single run row by ID. Returns ``True`` if a row was removed."""
        async with self._connect() as conn:
            cursor = await conn.execute("DELETE FROM runs WHERE run_id = ?", (run_id,))
            await conn.commit()
            return (cursor.rowcount or 0) > 0

    async def list_runs(self, limit: int = 20, offset: int = 0) -> tuple[list[RunRecord], int]:
        """List run records ordered newest-first with total count."""
        async with self._connect() as conn:
            async with conn.execute("SELECT COUNT(*) FROM runs") as cursor:
                count_row = await cursor.fetchone()
                total = int(count_row[0]) if count_row is not None else 0
            async with conn.execute(
                "SELECT * FROM runs ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ) as cursor:
                rows = await cursor.fetchall()
        return [_row_to_record(row) for row in rows], total


# ── Workspace file listing & traversal guard ───────────────────────


def _resolve_workspace_file(workspace_root: Path, run_id: str, file_path: str) -> Path:
    """Resolve ``file_path`` inside ``workspace_root/run_id`` rejecting traversal."""
    if not file_path or "\x00" in file_path:
        raise HTTPException(status_code=400, detail="Invalid file path")
    if file_path.startswith(("/", "\\")) or PureWindowsPath(file_path).is_absolute():
        raise HTTPException(status_code=400, detail="Invalid file path")

    normalized_parts = PurePosixPath(file_path.replace("\\", "/")).parts
    if ".." in normalized_parts:
        raise HTTPException(status_code=400, detail="Path traversal is not allowed")

    root_resolved = workspace_root.resolve()
    ws_root = (root_resolved / run_id).resolve()
    if not ws_root.is_relative_to(root_resolved) or ws_root == root_resolved:
        raise HTTPException(status_code=400, detail="Invalid run workspace")

    target = (ws_root / file_path).resolve()
    if target == ws_root or not target.is_relative_to(ws_root):
        raise HTTPException(status_code=400, detail="Path escapes workspace")
    if not target.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    return target


def _list_workspace_files(workspace_root: Path, run_id: str) -> list[FileEntry]:
    """List all regular files inside ``workspace_root/run_id`` sorted by relative POSIX path."""
    root_resolved = workspace_root.resolve()
    ws_root = (root_resolved / run_id).resolve()
    if not ws_root.is_relative_to(root_resolved) or not ws_root.is_dir():
        return []

    entries: list[FileEntry] = []
    for item in ws_root.rglob("*"):
        if not item.is_file():
            continue
        resolved = item.resolve()
        if not resolved.is_relative_to(ws_root):
            continue
        stat = resolved.stat()
        entries.append(
            FileEntry(
                path=item.relative_to(ws_root).as_posix(),
                size=stat.st_size,
                modified_at=dt.datetime.fromtimestamp(stat.st_mtime, tz=dt.UTC).isoformat(),
            )
        )
    entries.sort(key=lambda e: e.path)
    return entries


# ── Workspace expiration cleanup (M6-1) ────────────────────────────


def _latest_tree_mtime(directory: Path) -> float:
    """Return newest mtime across ``directory`` and its non-symlink descendants."""
    latest = directory.stat().st_mtime
    for entry in directory.rglob("*"):
        if entry.is_symlink():
            continue
        with contextlib.suppress(OSError):
            mtime = entry.stat().st_mtime
            if mtime > latest:
                latest = mtime
    return latest


def cleanup_expired_workspaces(
    workspace_root: Path | str,
    *,
    retention_days: int = 7,
    active_run_ids: Collection[str] = (),
    now: float | None = None,
    dry_run: bool = False,
) -> list[str]:
    """Delete run workspace directories older than ``retention_days``.

    Skips regular files, symlinks, and any directory whose name is in
    ``active_run_ids``. Returns sorted names of removed (or matched in
    ``dry_run`` mode) directories.
    """
    if retention_days <= 0:
        return []

    root = Path(workspace_root).resolve()
    if not root.is_dir():
        return []

    cutoff = (time.time() if now is None else now) - retention_days * 86_400.0
    active_set = set(active_run_ids)
    removed: list[str] = []

    for child in root.iterdir():
        if child.is_symlink() or not child.is_dir():
            continue
        if child.name in active_set:
            continue
        try:
            latest_mtime = _latest_tree_mtime(child)
        except OSError:
            continue
        if latest_mtime >= cutoff:
            continue
        if dry_run:
            removed.append(child.name)
            continue
        try:
            shutil.rmtree(child)
        except OSError as exc:
            logger.warning("Failed to remove expired workspace %s: %s", child, exc)
            continue
        removed.append(child.name)

    return sorted(removed)


# ── Run lifecycle & concurrency manager ────────────────────────────


class ConcurrencyLimitError(RuntimeError):
    """Raised when ``POST /runs`` arrives while ``max_concurrency`` slots are occupied."""


class RunActiveError(RuntimeError):
    """Raised when attempting to delete a run that is still executing."""


class RunManager:
    """Coordinates SQLite history, bounded concurrency, workspaces, and browser tabs."""

    def __init__(
        self,
        config: ServerConfig,
        *,
        llm_client_factory: Callable[[], LLMClient] | None = None,
        browser: HeadlessBrowser | None = None,
        manage_browser: bool | None = None,
        cleanup_interval_s: float = 21_600.0,
    ) -> None:
        self.config = config
        self.workspace_root = Path(config.workspace_root).resolve()
        self.store = RunStore(Path(config.db_path))
        self._llm_client_factory = llm_client_factory or (
            lambda: OpenAIClient(LLMConfig.from_env())
        )
        self._browser = browser
        self._owns_browser = (browser is None) if manage_browser is None else manage_browser
        self._cleanup_interval_s = cleanup_interval_s
        self._cleanup_task: asyncio.Task[None] | None = None
        self._browser_lock = asyncio.Lock()
        self._active_run_ids: set[str] = set()
        self._active_tasks: dict[str, asyncio.Task[None]] = {}
        self._started = False

    @property
    def active_run_count(self) -> int:
        return len(self._active_run_ids)

    def _run_workspace_cleanup(self) -> list[str]:
        removed = cleanup_expired_workspaces(
            self.workspace_root,
            retention_days=self.config.workspace_retention_days,
            active_run_ids=self._active_run_ids,
        )
        if removed:
            logger.info(
                "Cleaned up %d expired workspace(s) (retention=%dd)",
                len(removed),
                self.config.workspace_retention_days,
            )
        return removed

    async def _periodic_cleanup_loop(self) -> None:
        while True:
            await asyncio.sleep(self._cleanup_interval_s)
            self._run_workspace_cleanup()

    async def start(self) -> None:
        """Initialize SQLite store, workspace root, cleanup, and owned headless Chromium."""
        await self.store.init()
        await self.store.mark_stale_running_as_error()
        self.workspace_root.mkdir(parents=True, exist_ok=True)
        self._run_workspace_cleanup()
        if self._cleanup_interval_s > 0 and self.config.workspace_retention_days > 0:
            self._cleanup_task = asyncio.create_task(
                self._periodic_cleanup_loop(),
                name="workspace-cleanup",
            )
        if self._owns_browser:
            async with self._browser_lock:
                self._browser = HeadlessBrowser()
                await self._browser.start()
        self._started = True

    async def close(self) -> None:
        """Cancel background cleanup & active runs, and shut down owned Chromium."""
        cleanup_task, self._cleanup_task = self._cleanup_task, None
        if cleanup_task is not None:
            cleanup_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await cleanup_task

        tasks = list(self._active_tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._active_tasks.clear()
        self._active_run_ids.clear()

        if self._owns_browser and self._browser is not None:
            browser, self._browser = self._browser, None
            await browser.close()
        self._started = False

    async def is_browser_alive(self) -> bool:
        """Check whether the managed Chromium process is running and responsive."""
        browser = self._browser
        if browser is None or browser._proc is None or browser._proc.poll() is not None:
            return False
        try:
            await asyncio.wait_for(browser.list_tabs(), timeout=3.0)
            return True
        except Exception:
            return False

    async def _ensure_browser(self) -> HeadlessBrowser:
        async with self._browser_lock:
            if await self.is_browser_alive():
                assert self._browser is not None
                return self._browser
            if not self._owns_browser:
                raise RuntimeError("Injected browser is not running")
            if self._browser is not None:
                with contextlib.suppress(Exception):
                    await self._browser.close()
            self._browser = HeadlessBrowser()
            await self._browser.start()
            return self._browser

    async def submit(self, req: CreateRunRequest) -> CreateRunResponse:
        """Reserve a concurrency slot, persist a ``running`` row, and launch the task."""
        # Check and reserve synchronously before any await to avoid race conditions.
        if len(self._active_run_ids) >= self.config.max_concurrency:
            raise ConcurrencyLimitError(
                f"Max concurrency limit ({self.config.max_concurrency}) reached. Retry later."
            )

        run_id = uuid.uuid4().hex
        self._active_run_ids.add(run_id)
        try:
            ws_dir = self.workspace_root / run_id
            ws_dir.mkdir(parents=True, exist_ok=True)
            await self.store.create_run(run_id, req.task, _utc_now())
            task = asyncio.create_task(
                self._execute_run(run_id, req),
                name=f"run-{run_id[:8]}",
            )
            self._active_tasks[run_id] = task
        except BaseException:
            self._active_run_ids.discard(run_id)
            raise

        return CreateRunResponse(run_id=run_id, status="running")

    async def delete_run(self, run_id: str) -> bool:
        """Delete a terminal run record and its workspace directory.

        Raises ``RunActiveError`` if the run is still active. Returns ``False``
        when ``run_id`` does not exist.
        """
        if run_id in self._active_run_ids:
            raise RunActiveError("Cannot delete a running task")

        record = await self.store.get_run(run_id)
        if record is None:
            return False
        if record.status == "running" or run_id in self._active_run_ids:
            raise RunActiveError("Cannot delete a running task")

        deleted = await self.store.delete_run(run_id)
        if not deleted:
            return False

        root_resolved = self.workspace_root.resolve()
        ws_dir = (root_resolved / run_id).resolve()
        if (
            ws_dir != root_resolved
            and ws_dir.is_relative_to(root_resolved)
            and ws_dir.is_dir()
            and not ws_dir.is_symlink()
        ):
            try:
                shutil.rmtree(ws_dir)
            except OSError as exc:
                logger.warning("Failed to remove workspace %s for deleted run %s: %s", ws_dir, run_id, exc)

        return True

    async def _execute_run(self, run_id: str, req: CreateRunRequest) -> None:
        t0 = time.monotonic()
        tab: BrowserTab | None = None
        client: LLMClient | None = None
        try:
            browser = await self._ensure_browser()
            tab = await browser.new_tab("about:blank")
            ws_dir = (self.workspace_root / run_id).resolve()
            client = self._llm_client_factory()
            loop = AgentLoop(
                client,
                task=req.task,
                workspace=ws_dir,
                cdp_ws_url=tab.ws_url,
                max_steps=req.max_steps,
                timeout_s=req.timeout,
                cell_timeout_s=req.cell_timeout,
                vision=req.vision,
            )
            result = await loop.run()
            await self.store.finish_run(run_id, result, _utc_now())
            logger.info(
                "Run %s finished status=%s steps=%d duration_s=%.2f",
                run_id,
                result.status,
                result.steps,
                result.duration_s,
            )
        except asyncio.CancelledError:
            cancel_res = Result(
                status=RunStatus.ERROR,
                success=False,
                duration_s=max(0.0, time.monotonic() - t0),
                error="Run cancelled during server shutdown",
            )
            with contextlib.suppress(Exception):
                await self.store.finish_run(run_id, cancel_res, _utc_now())
            raise
        except Exception as exc:
            logger.exception("Run %s failed unexpectedly", run_id)
            err_res = Result(
                status=RunStatus.ERROR,
                success=False,
                duration_s=max(0.0, time.monotonic() - t0),
                error=f"{type(exc).__name__}: {exc}",
            )
            await self.store.finish_run(run_id, err_res, _utc_now())
        finally:
            if tab is not None and self._browser is not None:
                with contextlib.suppress(Exception):
                    await self._browser.close_tab(tab.target_id)
            if client is not None:
                close_fn = getattr(client, "close", None)
                if callable(close_fn):
                    with contextlib.suppress(Exception):
                        res = close_fn()
                        if inspect.isawaitable(res):
                            await res
            self._active_tasks.pop(run_id, None)
            self._active_run_ids.discard(run_id)


# ── FastAPI application factory ────────────────────────────────────


def create_app(
    *,
    config: ServerConfig | None = None,
    llm_client_factory: Callable[[], LLMClient] | None = None,
    browser: HeadlessBrowser | None = None,
    manage_browser: bool | None = None,
    load_env: bool = True,
) -> FastAPI:
    """Create a configured FastAPI application instance."""
    if load_env:
        load_dotenv(override=False)

    server_config = config or ServerConfig.from_env()
    manager = RunManager(
        server_config,
        llm_client_factory=llm_client_factory,
        browser=browser,
        manage_browser=manage_browser,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        await manager.start()
        app.state.run_manager = manager
        try:
            yield
        finally:
            await manager.close()

    app = FastAPI(
        title="mini-browser-agent",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.run_manager = manager

    @app.post("/runs", status_code=202, response_model=CreateRunResponse)
    async def create_run(req: CreateRunRequest) -> CreateRunResponse:
        try:
            return await manager.submit(req)
        except ConcurrencyLimitError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc

    @app.get("/runs", response_model=RunListResponse)
    async def list_runs(
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> RunListResponse:
        runs, total = await manager.store.list_runs(limit=limit, offset=offset)
        return RunListResponse(runs=runs, total=total, limit=limit, offset=offset)

    @app.get("/runs/{run_id}", response_model=RunRecord)
    async def get_run(run_id: str) -> RunRecord:
        record = await manager.store.get_run(run_id)
        if record is None:
            raise HTTPException(status_code=404, detail="Run not found")
        return record

    @app.delete("/runs/{run_id}", response_model=DeleteRunResponse)
    async def delete_run(run_id: str) -> DeleteRunResponse:
        try:
            deleted = await manager.delete_run(run_id)
        except RunActiveError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not deleted:
            raise HTTPException(status_code=404, detail="Run not found")
        return DeleteRunResponse(run_id=run_id, deleted=True)

    @app.get("/runs/{run_id}/files", response_model=RunFilesResponse)
    async def list_run_files(run_id: str) -> RunFilesResponse:
        record = await manager.store.get_run(run_id)
        if record is None:
            raise HTTPException(status_code=404, detail="Run not found")
        files = _list_workspace_files(manager.workspace_root, run_id)
        return RunFilesResponse(run_id=run_id, files=files)

    @app.get("/runs/{run_id}/files/{file_path:path}")
    async def download_run_file(run_id: str, file_path: str) -> FileResponse:
        record = await manager.store.get_run(run_id)
        if record is None:
            raise HTTPException(status_code=404, detail="Run not found")
        target = _resolve_workspace_file(manager.workspace_root, run_id, file_path)
        return FileResponse(path=target, filename=target.name)

    @app.get("/health", response_model=HealthResponse)
    async def health() -> HealthResponse:
        alive = await manager.is_browser_alive()
        return HealthResponse(
            status="ok" if alive else "degraded",
            browser_alive=alive,
            active_runs=manager.active_run_count,
            max_concurrency=manager.config.max_concurrency,
        )

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        index_file = STATIC_DIR / "index.html"
        if not index_file.is_file():
            raise HTTPException(status_code=404, detail="Web UI assets not found")
        return FileResponse(index_file, media_type="text/html")

    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    return app


app = create_app()


if __name__ == "__main__":
    cfg = ServerConfig.from_env()
    uvicorn.run(app, host=cfg.host, port=cfg.port)
