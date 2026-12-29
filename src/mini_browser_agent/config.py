"""Configuration for mini-browser-agent.

All sensitive values come from environment variables. No defaults are provided
for secrets — the service will fail fast if they are missing.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from .models import Usage

# Reference prices in USD (or configured currency) per 1M tokens: (input, output).
# Overridable via LLM_INPUT_COST_PER_1M / LLM_OUTPUT_COST_PER_1M environment variables.
DEFAULT_MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "deepseek-chat": (0.27, 1.10),
    "deepseek-reasoner": (0.55, 2.19),
    "glm-4-flash": (0.0, 0.0),
    "qwen-plus": (0.40, 1.20),
    "qwen-vl-plus": (0.80, 2.00),
}


@dataclass(frozen=True)
class LLMConfig:
    """LLM endpoint configuration (OpenAI-compatible)."""

    base_url: str
    api_key: str
    model: str
    vision_model: str | None = None
    timeout_s: float = 60.0
    max_retries: int = 1
    input_cost_per_1m: float | None = None
    output_cost_per_1m: float | None = None

    @classmethod
    def from_env(cls) -> LLMConfig:
        raw_in = os.environ.get("LLM_INPUT_COST_PER_1M", "").strip()
        raw_out = os.environ.get("LLM_OUTPUT_COST_PER_1M", "").strip()
        return cls(
            base_url=os.environ.get("LLM_BASE_URL", "https://api.deepseek.com/v1"),
            api_key=os.environ.get("LLM_API_KEY", ""),
            model=os.environ.get("LLM_MODEL", "deepseek-chat"),
            vision_model=os.environ.get("LLM_VISION_MODEL") or None,
            timeout_s=float(os.environ.get("LLM_TIMEOUT_S", "60")),
            max_retries=int(os.environ.get("LLM_MAX_RETRIES", "1")),
            input_cost_per_1m=float(raw_in) if raw_in else None,
            output_cost_per_1m=float(raw_out) if raw_out else None,
        )

    def estimate_cost(self, usage: Usage) -> float:
        """Estimate monetary cost for ``usage`` from configured or preset per-1M rates."""
        default_in, default_out = DEFAULT_MODEL_PRICING_PER_1M.get(self.model.lower(), (0.0, 0.0))
        in_rate = default_in if self.input_cost_per_1m is None else self.input_cost_per_1m
        out_rate = default_out if self.output_cost_per_1m is None else self.output_cost_per_1m
        cost = (usage.input_tokens * in_rate + usage.output_tokens * out_rate) / 1_000_000.0
        return round(cost, 8)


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
