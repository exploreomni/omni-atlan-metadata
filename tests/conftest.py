"""Shared pytest configuration."""

import os

# Unit tests must never attempt an object-store metric flush: the SDK's
# observability sink resolves a Dapr `objectstore` component that does not
# exist in a test run, and its retry warning lands after pytest has closed its
# streams. The flag is read on first `application_sdk` import, so it is set at
# conftest import time rather than in a fixture.
os.environ.setdefault("ATLAN_ENABLE_OBSERVABILITY_STORE_SINK", "false")

import pytest  # noqa: E402 — must follow the env var above


class _InlineTaskContext:
    """Stand-in for the SDK's activity wrapper, so @task methods can be called
    directly. Blocking work runs inline instead of on a thread."""

    async def run_in_thread(self, func, *args, **kwargs):
        return func(*args, **kwargs)

    def heartbeat(self, *details):
        pass

    def get_last_heartbeat_details(self):
        return ()

    def get_heartbeat_details(self, cls):
        return None


@pytest.fixture(autouse=True)
def _task_execution_context(monkeypatch):
    from application_sdk.app.base import App

    monkeypatch.setattr(App, "_task_context", _InlineTaskContext())


@pytest.fixture(autouse=True)
def _fresh_host_rate_limiters():
    """Each test starts with no per-host rate limiter.

    The limiter is shared per host and keeps the strictest rpm it has seen, so
    a test that sets a low rpm otherwise throttles every later test on the same
    host for the rest of the session (one test took 22 minutes in the suite and
    10 seconds alone)."""
    from app import client

    with client._HOST_RATE_LIMITERS_LOCK:
        client._HOST_RATE_LIMITERS.clear()
    yield
