FROM python:3.12-slim

# bgsage wheels are built with AVX2; the worker requires an AVX2-capable
# host (any current x86-64 server CPU).

WORKDIR /app

COPY pyproject.toml README.md LICENSE ./
COPY src ./src

RUN pip install --no-cache-dir .

# Health + metrics endpoint (BGSAGE_METRICS_PORT).
EXPOSE 9109

# Everything else is configured via BGSAGE_* environment variables — see
# src/bgsage_worker/config.py for the full list.
ENTRYPOINT ["bgsage-worker"]
