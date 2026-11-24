"""Which workbook models the connector leaves out.

The client uses this to skip a model's topic fetch, and the transformer uses
it to leave the model out of the catalog. Both must agree: a model the client
skipped but the transformer emitted would land in Atlan with no topics.
"""

from __future__ import annotations

from typing import Any, Collection


def is_workbook_without_content(
    model: dict[str, Any],
    content_model_ids: Collection[str],
    aggressive: bool = True,
) -> bool:
    """True for a WORKBOOK model that no document, dashboard or app uses.

    Omni creates a workbook model for every open session, and on a large org
    these outnumber real workbooks by about 100 to 1. `content_model_ids` holds
    the ids of models that documents are built on, as strings.

    With `aggressive` (the default), every content-less workbook is left out.
    Without it, only unnamed ones are, for the rare org whose named workbooks
    are missing from the document list.

    `modelKind` is compared case-insensitively and `id` as a string, so the
    answer does not depend on how the API happened to format either.
    """
    if str(model.get("modelKind") or "").strip().upper() != "WORKBOOK":
        return False
    if str(model.get("id") or "") in content_model_ids:
        return False
    if not aggressive and model.get("name"):
        return False
    return True
