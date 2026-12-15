"""Collect topic records without keeping every workbook's copy.

A workbook model inherits its shared model's topics, so a large org returns
the same topic once per workbook: one measured org returned 1,312,132 topic
records for 841 published topics. The transformer collapses the copies, but
only at the end of the run, so until then every copy sat in memory.

``TopicCollector`` drops a copy as it arrives when it cannot change the
transformer's output. A copy is a record that a model inherits rather than
defines (``owningModelId`` differs from ``modelId``). It is dropped when an
earlier record has the same fields apart from ``modelId`` and comes from a
model on the same Omni connection. The transformer reads a record's
``modelId`` in three places, and none of them can tell the two apart:

- Topic entities: an inherited copy never replaces the record already chosen
  for its qualifiedName, and the earlier record has the same one.
- Warehouse lineage: inputs depend on the record's fields and on its model's
  connection, both equal; the earlier record already claimed the Process.
- Tile lineage: looks up the owner of ``(modelId, topic name)`` for the pairs
  dashboard tiles reference. Those are known before the model pass, so their
  owners are recorded here for every record, copies included, in arrival
  order (the last record wins, as in the transformer's own lookup).

Records a model defines itself are always kept.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Callable, Collection, Iterable


def _body_digest(row: dict[str, Any]) -> bytes:
    body = {k: v for k, v in row.items() if k != "modelId"}
    return hashlib.sha1(
        json.dumps(body, sort_keys=True, default=str).encode("utf-8")
    ).digest()


class TopicCollector:
    def __init__(
        self,
        connection_of: Callable[[Any], Any],
        tile_pairs: Collection[tuple[Any, Any]] = (),
    ) -> None:
        self._connection_of = connection_of
        self._tile_pairs = set(tile_pairs)
        self._seen: set[tuple[Any, bytes]] = set()
        self.rows: list[dict[str, Any]] = []
        #: (modelId, topic name) -> owningModelId, for tile-referenced pairs.
        self.tile_owner: dict[tuple[Any, Any], Any] = {}
        #: Every record offered, copies included.
        self.records = 0
        self.copies_dropped = 0

    def add(self, row: dict[str, Any]) -> None:
        self.records += 1
        model_id = row.get("modelId")
        name = row.get("name")
        if model_id and name and (model_id, name) in self._tile_pairs:
            self.tile_owner[(model_id, name)] = row.get("owningModelId") or model_id
        owner = row.get("owningModelId") or model_id
        if not model_id or not name or owner == model_id:
            self.rows.append(row)
            return
        key = (self._connection_of(model_id), _body_digest(row))
        if key in self._seen:
            self.copies_dropped += 1
            return
        self._seen.add(key)
        self.rows.append(row)

    def extend(self, rows: Iterable[dict[str, Any]]) -> None:
        for row in rows:
            self.add(row)


def tile_pairs_from_documents(documents: Iterable[dict[str, Any]]) -> set[tuple[Any, Any]]:
    """The (modelId, topic name) pairs that dashboard tiles reference, keyed
    exactly as the transformer looks them up."""
    pairs: set[tuple[Any, Any]] = set()
    for doc in documents:
        for tile in doc.get("tileTopics") or []:
            model_id = tile.get("modelId")
            topic_name = tile.get("topicName")
            if model_id and topic_name:
                pairs.add((model_id, topic_name))
    return pairs
