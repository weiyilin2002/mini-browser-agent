"""Unit and integration tests for M6-1 workspace expiration cleanup."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from mini_browser_agent.cdp import HeadlessBrowser
from mini_browser_agent.config import ServerConfig
from mini_browser_agent.server import RunManager, cleanup_expired_workspaces

from .conftest import FakeLLM

DAY_S = 86_400.0


def _set_mtime(path: Path, ts: float) -> None:
    os.utime(path, (ts, ts))


def test_cleanup_removes_expired_and_keeps_fresh_and_active(tmp_path: Path) -> None:
    """Expired inactive dirs are deleted; fresh dirs, active dirs, and files remain."""
    now = time.time()
    root = tmp_path / "workspaces"
    root.mkdir()

    expired = root / "run-expired"
    expired.mkdir()
    expired_file = expired / "result.json"
    expired_file.write_text("{}", encoding="utf-8")
    _set_mtime(expired_file, now - 10 * DAY_S)
    _set_mtime(expired, now - 10 * DAY_S)

    fresh = root / "run-fresh"
    fresh.mkdir()
    fresh_file = fresh / "result.json"
    fresh_file.write_text("{}", encoding="utf-8")
    _set_mtime(fresh_file, now - 1 * DAY_S)
    _set_mtime(fresh, now - 1 * DAY_S)

    active = root / "run-active"
    active.mkdir()
    _set_mtime(active, now - 10 * DAY_S)

    stray_file = root / "notes.txt"
    stray_file.write_text("keep", encoding="utf-8")
    _set_mtime(stray_file, now - 30 * DAY_S)

    dry = cleanup_expired_workspaces(
        root,
        retention_days=7,
        active_run_ids={"run-active"},
        now=now,
        dry_run=True,
    )
    assert dry == ["run-expired"]
    assert expired.exists()

    removed = cleanup_expired_workspaces(
        root,
        retention_days=7,
        active_run_ids={"run-active"},
        now=now,
    )
    assert removed == ["run-expired"]
    assert not expired.exists()
    assert fresh.exists()
    assert active.exists()
    assert stray_file.exists()


def test_cleanup_respects_recent_nested_file_mtime(tmp_path: Path) -> None:
    """A workspace with a recently updated nested file must not be removed."""
    now = time.time()
    root = tmp_path / "workspaces"
    ws = root / "run-nested-fresh"
    nested = ws / "sub"
    nested.mkdir(parents=True)
    recent_file = nested / "latest.txt"
    recent_file.write_text("fresh", encoding="utf-8")

    _set_mtime(ws, now - 12 * DAY_S)
    _set_mtime(nested, now - 12 * DAY_S)
    _set_mtime(recent_file, now - 0.5 * DAY_S)

    removed = cleanup_expired_workspaces(root, retention_days=7, now=now)
    assert removed == []
    assert ws.exists()


def test_cleanup_disabled_when_retention_non_positive(tmp_path: Path) -> None:
    """Setting retention_days <= 0 disables cleanup completely."""
    now = time.time()
    root = tmp_path / "workspaces"
    old_dir = root / "run-very-old"
    old_dir.mkdir(parents=True)
    _set_mtime(old_dir, now - 90 * DAY_S)

    assert cleanup_expired_workspaces(root, retention_days=0, now=now) == []
    assert old_dir.exists()


@pytest.mark.asyncio
async def test_run_manager_start_triggers_workspace_cleanup(tmp_path: Path) -> None:
    """RunManager.start() cleans expired workspaces while preserving fresh ones."""
    now = time.time()
    root = tmp_path / "workspaces"
    expired = root / "old-run"
    expired.mkdir(parents=True)
    _set_mtime(expired, now - 15 * DAY_S)

    fresh = root / "new-run"
    fresh.mkdir(parents=True)
    _set_mtime(fresh, now - 1 * DAY_S)

    cfg = ServerConfig(
        workspace_root=str(root),
        db_path=str(tmp_path / "runs.db"),
        workspace_retention_days=7,
    )
    manager = RunManager(
        cfg,
        llm_client_factory=FakeLLM,
        browser=HeadlessBrowser(),
        manage_browser=False,
        cleanup_interval_s=0,
    )
    await manager.start()
    try:
        assert not expired.exists()
        assert fresh.exists()
    finally:
        await manager.close()
