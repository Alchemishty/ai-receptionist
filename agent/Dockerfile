# syntax=docker/dockerfile:1
# One immutable image for every Python role (Plan 3d Task 7). Build from the repository root:
#   docker build --platform linux/amd64 -f agent/Dockerfile -t receptionist:<release> .
# The layout keeps repository-relative paths (/app/agent, /app/db), which the loaders use.
FROM ghcr.io/astral-sh/uv:0.11.6@sha256:b1e699368d24c57cda93c338a57a8c5a119009ba809305cc8e86986d4a006754 AS uv

FROM python:3.12.13-slim-bookworm@sha256:4766d8b510c428e595d74b9cc5bbb2fae8e26316fffb4adc89908d79aacd58a2

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/agent/.venv

# PortAudio: the voice package imports sounddevice at load (the console path); no audio
# device is ever opened in a container.
RUN apt-get update \
 && apt-get install -y --no-install-recommends libportaudio2 \
 && rm -rf /var/lib/apt/lists/* \
 && groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid app --home-dir /home/app --create-home --shell /usr/sbin/nologin app

COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app/agent

# Locked third-party dependencies first (cached layer), then the project itself.
COPY agent/pyproject.toml agent/uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY agent/src ./src
COPY db/migrations /app/db/migrations
COPY db/seed /app/db/seed
RUN uv sync --frozen --no-dev
COPY deploy/entrypoint.sh /usr/local/bin/receptionist-entrypoint
COPY deploy/download_models.py /tmp/download_models.py

USER app
ENV HOME=/home/app \
    PATH=/app/agent/.venv/bin:$PATH \
    HF_HOME=/home/app/.cache/huggingface
# Model assets in the runtime user's cache at build time; at runtime the hub stays offline.
RUN python /tmp/download_models.py
ENV HF_HUB_OFFLINE=1 \
    TRANSFORMERS_OFFLINE=1

ENTRYPOINT ["/usr/local/bin/receptionist-entrypoint"]
