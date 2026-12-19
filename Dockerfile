# Verified Delivery Harness: the front door as a linux/amd64 image.
# The same image runs locally (compose.yaml) and, later, in the Sim Hours sandbox.
# Secrets are never baked in: they come from the environment at run time.

FROM python:3.12-slim

# uv, the same version as on the dev machine, to install exactly what uv.lock pins.
COPY --from=ghcr.io/astral-sh/uv:0.12.7 /uv /bin/uv

ENV PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH=/opt/venv/bin:$PATH

# git: the harness commits each product to its own repository and pushes it (SIMHOURS_GIT_REMOTE).
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Dependencies first: this layer is cached until pyproject.toml or uv.lock change.
COPY pyproject.toml uv.lock .python-version ./
# Dev dependencies too: the gate runs the offline tests (pytest) before each release.
RUN uv sync --frozen --no-install-project

COPY harness ./harness
COPY tests ./tests

# Non-root user. uid 1000 matches the host user, so the mounted data/ stays writable.
RUN useradd --uid 1000 --create-home harness \
    && mkdir -p /app/data \
    && chown -R harness:harness /app
USER harness

ENV PORT=8000 \
    HARNESS_DB=/app/data/harness.db
EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=3s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('PORT', '8000') + '/health', timeout=2)"]

CMD ["python", "-m", "harness.main"]
