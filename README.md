# mini-browser-agent

> Lightweight reimplementation of [browser-use](https://github.com/browser-use/browser-use) 1.0 core execution pipeline.
> All code independently implemented. Architecture reference: browser-use (MIT License).

## Overview

A browser automation agent that lets an LLM write Python code in a persistent
REPL to drive a real headless Chromium browser via raw CDP protocol.

```
Task → Agent Loop (LLM tool-calling) → REPL (Python cell execution)
    → CDP (headless Chromium) → text + screenshots → finish → Result
    → HTTP API → Docker deployment
```

## Architecture

| Module | File | Responsibility |
|--------|------|----------------|
| LLM Client | `llm.py` | OpenAI-compatible chat-completions, retry |
| CDP Driver | `cdp.py` | Headless Chromium, CDP helpers |
| REPL Engine | `repl.py` | Parent/worker process, timeout recovery |
| Agent Loop | `agent.py` | Tool loop, delivery guarantees, context engineering |
| Server | `server.py` | FastAPI API, SQLite records, concurrency |
| Frontend | `static/` | Static HTML/CSS/JS UI |

## Quick Start

```bash
# Install dependencies
uv sync --extra dev

# Run tests (zero paid API calls)
uv run pytest

# Start server (M5 — not yet implemented)
# uv run uvicorn mini_browser_agent.server:app --host 0.0.0.0 --port 8000
```

## Tech Stack

- **Python 3.12+** / asyncio
- **httpx** — LLM API client
- **websockets** — CDP protocol
- **Pillow** — screenshot processing
- **pydantic** — data validation
- **FastAPI + uvicorn** — HTTP service
- **aiosqlite** — run records
- **pytest + FakeLLM** — deterministic testing

## Safety Declaration

Model-generated code executes in a container with resource limits.
Runtime guardrails prevent hangs (cell timeout → kill process tree),
not malicious code. Security is enforced at the deployment layer (Docker).

## Status

See `TASK_TRACKER.md` for current development progress.

## License

MIT
