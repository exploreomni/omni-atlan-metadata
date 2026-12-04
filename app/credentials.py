"""Normalise every inbound Omni credential shape into the client's dict.

The Omni credential is a base URL plus an API token. It is stored by the
credential form as ``host`` / ``password``; the handler receives it as
``[{key, value}]`` pairs, and a resolved credential ref can nest optional
fields under ``extra``. ``ClientClass.load_credentials`` accepts the flat
``host`` / ``password`` keys, so everything is flattened to that.
"""

from __future__ import annotations

import json
from typing import Any

from application_sdk.handler.contracts import HandlerCredential


def flatten_credentials(
    raw: list[HandlerCredential] | dict[str, Any] | None,
) -> dict[str, Any]:
    if not raw:
        return {}
    if isinstance(raw, list):
        flat: dict[str, Any] = {}
        for cred in raw:
            key = cred.key[len("extra.") :] if cred.key.startswith("extra.") else cred.key
            flat[key] = cred.value
        return flat

    flat = dict(raw)
    extra = flat.pop("extra", None) or {}
    if isinstance(extra, str):
        try:
            extra = json.loads(extra) or {}
        except ValueError:
            extra = {}
    if isinstance(extra, dict):
        for key, value in extra.items():
            flat.setdefault(key, value)
    return flat
