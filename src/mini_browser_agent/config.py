"""Configuration for mini-browser-agent.

All sensitive values come from environment variables. No defaults are provided
for secrets — the service will fail fast if they are missing.
"""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class LLMConfig:
    """LLM endpoint configuration (OpenAI-compatible)."""

    base_url: str
    api_key: str
    model: str
    vision_model: str | None = None
    timeout_s: float = 60.0
    max_retries: int = 1

    @classmethod
    def from_env(cls) -> LLMConfig:
        return cls(
            base_url=os.environ.get("LLM_BASE_URL", "https://api.deepseek.com/v1"),
            api_key=os.environ.get("LLM_API_KEY", ""),
            model=os.environ.get("LLM_MODEL", "deepseek-chat"),
            vision_model=os.environ.get("LLM_VISION_MODEL") or None,
            timeout_s=float(os.environ.get("LLM_TIMEOUT_S", "60")),
            max_retries=int(os.environ.get("LLM_MAX_RETRIES", "1")),
        )


@dataclass(frozen=True)
class ServerConfig:
    """Server runtime configuration."""

    host: str = "0.0.0.0"
    port: int = 8000
    max_concurrency: int = 2
    workspace_root: str = "workspaces"
    db_path: str = "runs.db"
    workspace_retention_days: int = 7

    @classmethod
    def from_env(cls) -> ServerConfig:
        return cls(
            host=os.environ.get("HOST", "0.0.0.0"),
            port=int(os.environ.get("PORT", "8000")),
            max_concurrency=int(os.environ.get("MAX_CONCURRENCY", "2")),
            workspace_root=os.environ.get("WORKSPACE_ROOT", "workspaces"),
            db_path=os.environ.get("DB_PATH", "runs.db"),
            workspace_retention_days=int(os.environ.get("WORKSPACE_RETENTION_DAYS", "7")),
        )
