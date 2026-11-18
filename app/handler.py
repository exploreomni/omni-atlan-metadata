"""HTTP handler for the Omni setup form: test auth and preflight.

The SDK serves these at ``/workflows/v1/auth`` and ``/workflows/v1/check``.
Both prove the same thing, that the base URL and token can list Omni
connections: a check that does not call Omni would pass a bad token.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from application_sdk.handler import Handler
from application_sdk.handler.contracts import (
    ApiMetadataOutput,
    AuthInput,
    AuthOutput,
    AuthStatus,
    HandlerCredential,
    MetadataInput,
    PreflightCheck,
    PreflightInput,
    PreflightOutput,
    PreflightStatus,
)
from application_sdk.observability.logger_adaptor import get_logger

from app.client import ClientClass
from app.credentials import flatten_credentials

logger = get_logger(__name__)

CONNECTION_CHECK = "connection"
FAILURE_MESSAGE = "Could not reach Omni with the provided base URL / token."


class OmniHandler(Handler):
    def __init__(self, client: ClientClass | None = None) -> None:
        # A pre-built client is for unit tests; otherwise one is built per call.
        self.client = client

    async def _list_connections(
        self, credentials: list[HandlerCredential] | dict[str, Any]
    ) -> None:
        if self.client is not None:
            await asyncio.to_thread(self.client.list_connections)
            return
        client = ClientClass(credentials=flatten_credentials(credentials))
        try:
            await asyncio.to_thread(client.list_connections)
        finally:
            client.close()

    async def test_auth(self, input: AuthInput) -> AuthOutput:
        try:
            await self._list_connections(input.credentials)
        except Exception as exc:
            # Type name only, no exc_info: the frame locals hold the token. DEBUG
            # because the auth result itself carries the failure to the caller.
            logger.debug("Omni auth failed: %s", type(exc).__name__)
            return AuthOutput(status=AuthStatus.FAILED, message=FAILURE_MESSAGE)
        return AuthOutput(status=AuthStatus.SUCCESS, message="Omni connection validated.")

    async def preflight_check(self, input: PreflightInput) -> PreflightOutput:
        start = time.perf_counter()
        passed = True
        try:
            await self._list_connections(input.credentials)
        except Exception as exc:
            logger.debug("Omni preflight failed: %s", type(exc).__name__)
            passed = False
        check = PreflightCheck(
            name=CONNECTION_CHECK,
            passed=passed,
            message="Omni connection validated." if passed else FAILURE_MESSAGE,
            duration_ms=round((time.perf_counter() - start) * 1000, 2),
        )
        return PreflightOutput(
            status=PreflightStatus.READY if passed else PreflightStatus.NOT_READY,
            checks=[check],
        )

    async def fetch_metadata(self, input: MetadataInput) -> ApiMetadataOutput:
        # The setup form has no tree-picker widget, so there is nothing to browse.
        return ApiMetadataOutput(objects=[])
