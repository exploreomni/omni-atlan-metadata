# syntax=docker/dockerfile:1
# Pinned by digest so a rebuild gets the same scanned base; bump deliberately.
ARG BASE_IMAGE=registry.atlan.com/public/app-runtime-base:3@sha256:3a905402b8a0dca4f93b24a40c89a31cf24e24d21a00aa083ec9fdd8a8b0f541
FROM ${BASE_IMAGE}

WORKDIR /app

COPY --chown=appuser:appuser pyproject.toml uv.lock README.md ./
RUN --mount=type=cache,target=/home/appuser/.cache/uv,uid=1000,gid=1000 \
    uv venv .venv && \
    uv sync --locked --no-install-project --no-dev

COPY --chown=appuser:appuser app/ app/

# The base image's CLI imports this class and runs the combined HTTP handler
# and worker.
ENV ATLAN_APP_MODULE=app.omni_app:OmniApp
ENV ATLAN_CONTRACT_GENERATED_DIR=/app/app/generated
