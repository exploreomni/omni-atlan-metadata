"""Tests for app/workflow.py — activity timeout constants.

Keeps the fetch timeout honest against Temporal's 24h workflow
execution_timeout. Without a fence the next bump could push past the
ceiling and silently never fire, since Temporal would hit the workflow
timeout first.
"""

from datetime import timedelta

from app.workflow import (
    FETCH_HEARTBEAT_TIMEOUT,
    FETCH_START_TO_CLOSE_TIMEOUT,
    SHORT_ACTIVITY_TIMEOUT,
)


# Temporal workflow execution_timeout on the SDK's default is 24h. The
# activity's start_to_close must fit UNDER it with headroom for the
# publish step that follows (write to object store, scan, release,
# install). Four hours of headroom is what Atlan asked for on
# 2026-12-04.
_WORKFLOW_EXECUTION_TIMEOUT = timedelta(hours=24)
_PUBLISH_HEADROOM = timedelta(hours=4)


def test_fetch_timeout_fits_under_workflow_execution_timeout():
    """A fetch timeout that exceeds the workflow timeout never fires —
    Temporal would kill the whole workflow first, losing the chance to
    observe which step actually hung."""
    assert (
        FETCH_START_TO_CLOSE_TIMEOUT + _PUBLISH_HEADROOM
        <= _WORKFLOW_EXECUTION_TIMEOUT
    ), (
        f"fetch={FETCH_START_TO_CLOSE_TIMEOUT} + publish headroom="
        f"{_PUBLISH_HEADROOM} must be <= workflow {_WORKFLOW_EXECUTION_TIMEOUT}"
    )


def test_fetch_timeout_is_at_least_the_measured_customer_ceiling():
    """A customer tenant with ~38.4k content-backed models takes ~13h at the
    60 rpm Omni cap. Pre-0.4.8 we were at 8h and timed out mid-model-pass
    twice. Keeping this fence so an accidental revert below the measured
    ceiling doesn't silently reintroduce the regression."""
    assert FETCH_START_TO_CLOSE_TIMEOUT >= timedelta(hours=13)


def test_heartbeat_is_well_under_fetch_timeout():
    """A heartbeat timeout near or above the fetch timeout defeats the
    whole point — Temporal only delivers cancellation on a heartbeat, and
    a 20h-timing-out activity with a 20h heartbeat would die unobserved."""
    assert FETCH_HEARTBEAT_TIMEOUT < timedelta(minutes=10)
    assert FETCH_START_TO_CLOSE_TIMEOUT >= FETCH_HEARTBEAT_TIMEOUT * 100


def test_short_timeout_is_short():
    """SHORT_ACTIVITY_TIMEOUT is for get_workflow_args — reads from state
    store, returns a dict. Should be seconds, not minutes."""
    assert SHORT_ACTIVITY_TIMEOUT <= timedelta(minutes=2)
