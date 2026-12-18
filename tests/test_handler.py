"""Tests for app/handler.py: test auth and preflight must actually call Omni."""

from unittest.mock import MagicMock, patch

import pytest
from application_sdk.handler.contracts import (
    AuthInput,
    AuthStatus,
    HandlerCredential,
    PreflightInput,
    PreflightStatus,
)

from app.handler import CONNECTION_CHECK, OmniHandler

CREDENTIALS = [
    HandlerCredential(key="host", value="https://org.omniapp.co/api"),
    HandlerCredential(key="password", value="tok-secret"),
]


def _mock_client(list_connections_raises: Exception | None = None) -> MagicMock:
    client = MagicMock()
    if list_connections_raises is None:
        client.list_connections.return_value = []
    else:
        client.list_connections.side_effect = list_connections_raises
    return client


@pytest.mark.asyncio
async def test_preflight_returns_one_connection_check():
    result = await OmniHandler(client=_mock_client()).preflight_check(PreflightInput())
    assert result.status == PreflightStatus.READY
    assert [c.name for c in result.checks] == [CONNECTION_CHECK]
    assert result.checks[0].passed is True


@pytest.mark.asyncio
async def test_preflight_calls_list_connections():
    """The check must hit Omni; otherwise a bad token passes."""
    client = _mock_client()
    await OmniHandler(client=client).preflight_check(PreflightInput())
    client.list_connections.assert_called_once()


@pytest.mark.asyncio
async def test_preflight_not_ready_when_omni_rejects_the_token():
    client = _mock_client(RuntimeError("401"))
    result = await OmniHandler(client=client).preflight_check(PreflightInput())
    assert result.status == PreflightStatus.NOT_READY
    assert result.checks[0].passed is False


@pytest.mark.asyncio
async def test_auth_success_and_failure():
    ok = await OmniHandler(client=_mock_client()).test_auth(AuthInput())
    assert ok.status == AuthStatus.SUCCESS
    bad = await OmniHandler(client=_mock_client(RuntimeError("401"))).test_auth(
        AuthInput()
    )
    assert bad.status == AuthStatus.FAILED


@pytest.mark.asyncio
async def test_handler_builds_client_from_form_credentials_and_closes_it():
    with patch("app.handler.ClientClass") as ctor:
        ctor.return_value.list_connections.return_value = []
        result = await OmniHandler().preflight_check(
            PreflightInput(credentials=CREDENTIALS)
        )
    assert result.status == PreflightStatus.READY
    loaded = ctor.call_args.kwargs["credentials"]
    assert loaded == {"host": "https://org.omniapp.co/api", "password": "tok-secret"}
    ctor.return_value.close.assert_called_once()
