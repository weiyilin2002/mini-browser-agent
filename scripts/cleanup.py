"""Maintenance script to clean up expired run workspace directories (M6-1)."""

from __future__ import annotations

import argparse
import sys

from dotenv import load_dotenv

from mini_browser_agent.config import ServerConfig
from mini_browser_agent.server import cleanup_expired_workspaces


def parse_args() -> argparse.Namespace:
    load_dotenv(override=False)
    cfg = ServerConfig.from_env()
    parser = argparse.ArgumentParser(description="Remove expired mini-browser-agent workspaces.")
    parser.add_argument(
        "--workspace-root",
        default=cfg.workspace_root,
        help=f"Workspace root directory (default: {cfg.workspace_root})",
    )
    parser.add_argument(
        "--retention-days",
        type=int,
        default=cfg.workspace_retention_days,
        help=f"Retention period in days (default: {cfg.workspace_retention_days})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="List matching directories without deleting them",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    matched = cleanup_expired_workspaces(
        args.workspace_root,
        retention_days=args.retention_days,
        dry_run=args.dry_run,
    )
    prefix = "Would remove" if args.dry_run else "Removed"
    if not matched:
        print(
            f"No expired workspaces in {args.workspace_root!r} "
            f"(retention={args.retention_days}d)."
        )
        return 0
    print(f"{prefix} {len(matched)} expired workspace(s):")
    for name in matched:
        print(f"  - {name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
