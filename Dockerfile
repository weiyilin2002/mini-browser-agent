FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
        chromium \
        ca-certificates \
        fonts-liberation \
        fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src

RUN pip install --no-cache-dir .

RUN groupadd --gid 1000 appuser \
    && useradd --uid 1000 --gid 1000 --create-home --shell /usr/sbin/nologin appuser \
    && mkdir -p /app/workspaces /app/data \
    && chown -R appuser:appuser /app/workspaces /app/data

ENV PYTHONUNBUFFERED=1 \
    CHROME_NO_SANDBOX=1 \
    CHROME_PATH=/usr/bin/chromium \
    HOST=0.0.0.0 \
    PORT=8000 \
    WORKSPACE_ROOT=/app/workspaces \
    DB_PATH=/app/data/runs.db

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=5)"

CMD ["uvicorn", "mini_browser_agent.server:app", "--host", "0.0.0.0", "--port", "8000"]
