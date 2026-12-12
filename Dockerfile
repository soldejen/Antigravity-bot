FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DRY_RUN=true \
    LOG_FORMAT=json \
    STATE_DB_PATH=/app/data/bot_state.db

WORKDIR /app

# git is needed to install quant-trading-math from GitHub
RUN apt-get update && \
    apt-get install -y --no-install-recommends git ca-certificates && \
    rm -rf /var/lib/apt/lists/*

COPY pyproject.toml requirements.txt README.md ./
COPY src ./src

RUN pip install --upgrade pip && \
    pip install -r requirements.txt && \
    pip install --no-deps .

# Run as non-root user with writable data directory
RUN useradd --create-home --uid 10001 botuser && \
    mkdir -p /app/data && \
    chown -R botuser:botuser /app

USER botuser

EXPOSE 8080

# Default entrypoint executes one 4h cycle (ideal for Cloud Run Jobs + Cloud Scheduler).
# Override CMD to ["antigravity-bot", "daemon"] for always-on container deployments.
CMD ["antigravity-bot", "run-once"]
