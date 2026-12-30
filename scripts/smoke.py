"""Smoke test script for a running mini-browser-agent HTTP server.

Submits a task, polls until completion, prints status/steps/usage/cost/output
and workspace file listing, and exits 0 only when the run finishes successfully.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from typing import Any

import httpx

TERMINAL_STATUSES = frozenset({"completed", "timeout", "max_steps", "error"})


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run a smoke task against mini-browser-agent.")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000", help="Server base URL")
    parser.add_argument(
        "--task",
        default="Open https://example.com, read the page title and h1 heading, save them to result.json, and finish with that JSON.",
        help="Task prompt to submit",
    )
    parser.add_argument("--max-steps", type=int, default=15, help="Max agent steps")
    parser.add_argument("--timeout", type=float, default=180.0, help="Run timeout in seconds")
    parser.add_argument("--cell-timeout", type=float, default=60.0, help="REPL cell timeout (s)")
    parser.add_argument("--vision", action="store_true", help="Enable screenshot sending to LLM")
    parser.add_argument("--poll-interval", type=float, default=2.0, help="Polling interval (s)")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    base_url = args.base_url.rstrip("/")

    with httpx.Client(base_url=base_url, timeout=30.0, trust_env=False) as client:
        health_resp = client.get("/health")
        health_resp.raise_for_status()
        print(f"Health: {json.dumps(health_resp.json(), ensure_ascii=False)}")

        submit_payload: dict[str, Any] = {
            "task": args.task,
            "max_steps": args.max_steps,
            "timeout": args.timeout,
            "cell_timeout": args.cell_timeout,
            "vision": args.vision,
        }
        submit_resp = client.post("/runs", json=submit_payload)
        submit_resp.raise_for_status()
        run_id = submit_resp.json()["run_id"]
        print(f"Submitted run_id={run_id}")

        deadline = time.monotonic() + args.timeout + 60.0
        record: dict[str, Any] = {}
        while time.monotonic() < deadline:
            poll_resp = client.get(f"/runs/{run_id}")
            poll_resp.raise_for_status()
            record = poll_resp.json()
            status = record.get("status")
            if status in TERMINAL_STATUSES:
                break
            time.sleep(args.poll_interval)
        else:
            print(f"Timed out waiting for run_id={run_id} to reach terminal status.")
            return 1

        files_resp = client.get(f"/runs/{run_id}/files")
        files_resp.raise_for_status()
        files = files_resp.json().get("files", [])

    print(f"status:     {record.get('status')}")
    print(f"success:    {record.get('success')}")
    print(f"steps:      {record.get('steps')}")
    print(f"duration_s: {record.get('duration_s')}")
    print(f"usage:      {json.dumps(record.get('usage'), ensure_ascii=False)}")
    print(f"cost:       {record.get('cost')}")
    print(f"output:     {json.dumps(record.get('output'), ensure_ascii=False)}")
    if record.get("error"):
        print(f"error:      {record.get('error')}")
    print(f"files:      {[f['path'] for f in files]}")

    return 0 if record.get("status") == "completed" and record.get("success") else 1


if __name__ == "__main__":
    sys.exit(main())
