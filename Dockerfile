# syntax=docker/dockerfile:1
# Floating tag, per Atlan's standard, so CVE fixes ship. Rebuild each release
# and scan the image you ship.
ARG BASE_IMAGE=registry.atlan.com/public/app-runtime-base:3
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
