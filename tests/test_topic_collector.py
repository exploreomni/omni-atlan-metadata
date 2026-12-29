"""Dropping inherited topic copies must not change the transformer's output."""

import copy
import json
import random

import pytest

from app.checkpoint import _share_topic_bodies, topic_records
from app.topic_collector import TopicCollector, tile_pairs_from_documents
from app.transformer import OmniMetadataTransformer

EPOCH = "1747156800000"
SOURCE_MAP = {"c1": "default/snowflake/1700000000", "c2": "default/redshift/1700000001"}


def _views(rng: random.Random, tag: str) -> list[dict]:
    return [
        {
            "viewName": f"{tag}_v{i}",
            "tableName": f"{tag}_t{i}",
            "schema": rng.choice(["public", "mart", None]),
            "catalog": rng.choice(["db", None]),
        }
        for i in range(rng.randint(0, 3))
    ]


def _org(seed: int) -> dict:
    """A random org: shared models, workbooks that inherit, override or
    re-point their topics, a few on another connection, and tiles that
    reference shared models, workbooks and topics that do not exist."""
    rng = random.Random(seed)
    connections = [
        {"id": "c1", "name": "SF", "database": "db"},
        {"id": "c2", "name": "RS", "database": "wh"},
    ]
    models, topics = [], []
    shared = {}
    for s in range(3):
        sid = f"S{s}"
        conn = rng.choice(["c1", "c2"])
        models.append({"id": sid, "name": sid, "modelKind": "SHARED", "connectionId": conn})
        shared[sid] = []
        for t in range(rng.randint(1, 5)):
            row = {
                "modelId": sid,
                "owningModelId": sid,
                "name": f"topic{t}",
                "label": rng.choice([None, f"Topic {t}"]),
                "baseViewName": f"{sid}_v0",
                "viewSources": _views(rng, f"{sid}{t}"),
            }
            if rng.random() < 0.2:
                row["usesUpload"] = True
            shared[sid].append(row)
            topics.append(row)
    workbooks = []
    for w in range(rng.randint(5, 40)):
        wid = f"W{w}"
        base = rng.choice(list(shared))
        base_conn = next(m["connectionId"] for m in models if m["id"] == base)
        conn = base_conn if rng.random() < 0.85 else rng.choice(["c1", "c2"])
        models.append(
            {"id": wid, "name": rng.choice([None, wid]), "modelKind": "WORKBOOK",
             "connectionId": conn, "baseModelId": base}
        )
        workbooks.append(wid)
        for parent in shared[base]:
            row = copy.deepcopy(parent)
            row["modelId"] = wid
            roll = rng.random()
            if roll < 0.1:
                # Workbook redefines the topic: its own copy.
                row["owningModelId"] = wid
                row["label"] = f"{wid} override"
            elif roll < 0.2:
                # Inherited topic whose view the workbook re-points, possibly
                # onto (or off) an upload.
                row["viewSources"] = _views(rng, f"{wid}x")
                if rng.random() < 0.5:
                    row["usesUpload"] = not row.get("usesUpload")
            topics.append(row)
        if rng.random() < 0.1:
            # Two files with the same stem in one model.
            dup = copy.deepcopy(topics[-1])
            dup["owningModelId"] = wid
            topics.append(dup)
    rng.shuffle(topics)
    candidates = [m["id"] for m in models] + ["missing"]
    documents = []
    for d in range(rng.randint(1, 8)):
        tiles = [
            {"modelId": rng.choice(candidates), "topicName": f"topic{rng.randint(0, 5)}"}
            for _ in range(rng.randint(0, 6))
        ]
        documents.append({"identifier": f"doc{d}", "name": f"Doc {d}", "tileTopics": tiles})
    return {
        "connections": connections,
        "models": models,
        "topics": topics,
        "folders": [],
        "documents": documents,
        "document_model_ids": rng.sample(workbooks, k=max(1, len(workbooks) * 3 // 4)),
    }


def _collect(snapshot: dict) -> tuple[dict, TopicCollector]:
    by_id = {m["id"]: m for m in snapshot["models"]}
    collector = TopicCollector(
        connection_of=lambda mid: (by_id.get(str(mid)) or {}).get("connectionId"),
        tile_pairs=tile_pairs_from_documents(snapshot["documents"]),
    )
    collector.extend(copy.deepcopy(snapshot["topics"]))
    compact = dict(snapshot, topics=collector.rows, topic_owner=collector.tile_owner)
    return compact, collector


def _transform(snapshot: dict, source_map: dict | None) -> list[dict]:
    t = OmniMetadataTransformer(connection_epoch_ms=EPOCH, atlan_source_connection_map=source_map)
    return t.transform(snapshot=copy.deepcopy(snapshot))


@pytest.mark.parametrize("source_map", [SOURCE_MAP, None])
@pytest.mark.parametrize("seed", range(60))
def test_dropping_copies_leaves_output_identical(seed, source_map):
    full = _org(seed)
    compact, collector = _collect(full)
    assert collector.records == len(full["topics"])
    assert json.dumps(_transform(compact, source_map)) == json.dumps(
        _transform(full, source_map)
    )


def test_copies_are_actually_dropped():
    dropped = sum(_collect(_org(seed))[1].copies_dropped for seed in range(20))
    assert dropped > 0


def test_copy_on_another_connection_is_kept():
    base = {"modelId": "W1", "owningModelId": "S", "name": "t", "viewSources": []}
    other = dict(base, modelId="W2")
    conn = {"W1": "c1", "W2": "c2"}
    collector = TopicCollector(connection_of=conn.get)
    collector.extend([base, other])
    assert collector.rows == [base, other]


def test_own_topics_are_always_kept():
    row = {"modelId": "S", "owningModelId": "S", "name": "t"}
    collector = TopicCollector(connection_of=lambda _: "c1")
    collector.extend([row, dict(row)])
    assert len(collector.rows) == 2


def test_tile_owner_last_record_wins_and_covers_dropped_copies():
    first = {"modelId": "W", "owningModelId": "S", "name": "t"}
    copy_ = {"modelId": "W2", "owningModelId": "S", "name": "t"}
    override = {"modelId": "W", "owningModelId": "W", "name": "t"}
    collector = TopicCollector(
        connection_of=lambda _: "c1", tile_pairs={("W", "t"), ("W2", "t")}
    )
    collector.extend([first, copy_, override])
    assert copy_ not in collector.rows
    assert collector.tile_owner == {("W", "t"): "W", ("W2", "t"): "S"}


def test_checkpoint_shares_bodies_and_replays_in_order():
    body = {"owningModelId": "S", "name": "t", "viewSources": [{"tableName": "x"}]}
    reports = [
        {"model_id": "W1", "topics": [dict(body, modelId="W1"), {"modelId": "W1", "name": "u"}]},
        {"model_id": "W2", "topics": [dict(body, modelId="W2")]},
    ]
    originals = copy.deepcopy(reports)
    bodies: dict = {}
    for report in reports:
        _share_topic_bodies(report, bodies)
    assert reports[0]["topic_bodies"][0] is reports[1]["topic_bodies"][0]
    for report, original in zip(reports, originals):
        assert list(topic_records(report)) == original["topics"]


def test_checkpoint_leaves_mixed_model_reports_alone():
    report = {"model_id": "W1", "topics": [{"modelId": "W1"}, {"modelId": "W9"}]}
    _share_topic_bodies(report, {})
    assert list(topic_records(report)) == [{"modelId": "W1"}, {"modelId": "W9"}]
