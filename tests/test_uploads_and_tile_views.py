"""Uploads are tagged, not traced; topic-less tiles get lineage from their views.

Shapes are taken from partners.omniapp.co: uploads carry only
`uploaded_table_name: <file>::<uuid>`, and a tile with no topic queries a view
by `table` / `fields` or by `${view}` references in hand-written SQL."""

import copy
import json

import httpx
import respx

from app.client import ClientClass
from app.transformer import UPLOAD_TAG, OmniMetadataTransformer

BASE = "https://uploads-test.omniapp.co/api"
CREDS = {"omni_base_url": BASE, "omni_api_token": "tok-test"}
EPOCH = "1700000000000"
SOURCE_MAP = {"c1": "default/snowflake/1700000001"}

ORDERS = "table_name: ORDER_ITEMS\nschema: ECOMM\ncatalog: PROD\n"
UPLOAD = "uploaded_table_name: logistics_fleet.csv::eb7dc731-4616-4565-9718-393b2608f4fb\n"
# A query view over a table and an upload (a CTE joining both).
MIXED_QV = (
    "query:\n  base_view: ecomm__order_items\n  fields:\n"
    "    fleet.truck_id: truck_id\n    ecomm__order_items.id: id\n"
)
FILES = {
    "ECOMM/order_items.view": ORDERS,
    "fleet.view": UPLOAD,
    "mixed.query.view": MIXED_QV,
}


def _client() -> ClientClass:
    return ClientClass(credentials=CREDS, rpm=0)


def _views(client: ClientClass) -> dict:
    return client._views_from_payload(FILES)


# --------------------------------------------------------------------- client


def test_topic_on_an_upload_is_flagged_and_gets_no_table():
    client = _client()
    detail = client._topic_detail_from_views({"base_view": "fleet"}, "fleet", _views(client), {})
    assert detail["usesUpload"] is True
    assert detail["viewSources"] == []


def test_upload_reached_through_a_query_view_is_flagged_and_tables_kept():
    client = _client()
    detail = client._topic_detail_from_views({"base_view": "mixed"}, "mixed", _views(client), {})
    assert detail["usesUpload"] is True
    assert [v["tableName"] for v in detail["viewSources"]] == ["ORDER_ITEMS"]


def test_topic_without_an_upload_keeps_its_record_shape():
    client = _client()
    detail = client._topic_detail_from_views(
        {"base_view": "ecomm__order_items"}, "ecomm__order_items", _views(client), {}
    )
    assert "usesUpload" not in detail


def test_tile_view_names_reads_table_fields_and_sql_refs():
    query = {
        "table": "x",
        "fields": ["x.state", "sales_prior_90.units", "nodot"],
        "userEditedSQL": "SELECT ${ orders.id }, ${users.name} FROM ${orders} JOIN ${x}",
    }
    assert ClientClass._tile_view_names(query) == ["x", "sales_prior_90", "orders", "users"]
    assert ClientClass._tile_view_names({"table": "", "fields": []}) == []


def test_resolve_tile_views_records_tables_uploads_and_unresolved():
    client = _client()
    client._tile_views_wanted = {"m1": {"ecomm__order_items", "fleet", "state_metrics"}}
    client._model_tally.tile_views = {}
    client._resolve_tile_views("m1", _views(client), {})
    assert client._model_tally.tile_views == {
        "ecomm__order_items": {
            "viewSources": [
                {"viewName": "ecomm__order_items", "tableName": "ORDER_ITEMS",
                 "schema": "ECOMM", "catalog": "PROD"}
            ]
        },
        "fleet": {"viewSources": [], "usesUpload": True},
    }
    assert client._stats["tile_views_unresolved"] == 1


# ------------------------------------------------------------- end to end


DOC_DETAIL = {
    "modelId": "s1",
    "queryPresentations": [
        # Topic tile: linked through the topic, not as a tile view.
        {"topicName": "orders", "query": {"modelId": "s1", "table": "ecomm__order_items"}},
        # Topic-less tile on a table view.
        {"query": {"modelId": "s1", "table": "ecomm__order_items", "fields": []}},
        # Hand-written SQL on an upload.
        {"query": {"modelId": "s1", "table": "", "userEditedSQL": "SELECT * FROM ${fleet}"}},
        # Empty tab.
        {"query": {"modelId": "s1", "table": "", "fields": []}},
    ],
}


def _mock_org() -> respx.Route:
    respx.get(f"{BASE}/v1/connections").mock(
        return_value=httpx.Response(
            200, json={"connections": [{"id": "c1", "name": "SF", "database": "PROD"}]}
        )
    )
    respx.get(f"{BASE}/v1/models").mock(
        return_value=httpx.Response(
            200,
            json={
                "records": [{"id": "s1", "modelKind": "SHARED", "connectionId": "c1"}],
                "pageInfo": {"hasNextPage": False},
            },
        )
    )
    respx.get(f"{BASE}/v1/folders").mock(
        return_value=httpx.Response(200, json={"records": [], "pageInfo": {"hasNextPage": False}})
    )
    respx.get(f"{BASE}/v1/documents").mock(
        return_value=httpx.Response(
            200,
            json={
                "records": [{"identifier": "d1", "name": "Ops", "hasDashboard": True}],
                "pageInfo": {"hasNextPage": False},
            },
        )
    )
    respx.get(f"{BASE}/v1/documents/d1").mock(return_value=httpx.Response(200, json=DOC_DETAIL))
    files = dict(FILES, **{"orders.topic": "base_view: ecomm__order_items\njoins:\n  fleet: {}\n"})
    return respx.get(url__regex=r".*/v1/models/s1/yaml.*").mock(
        return_value=httpx.Response(200, json={"files": files})
    )


def _transform(snapshot: dict) -> dict:
    t = OmniMetadataTransformer(connection_epoch_ms=EPOCH, atlan_source_connection_map=SOURCE_MAP)
    return {e["attributes"]["qualifiedName"]: e for e in t.transform(snapshot=copy.deepcopy(snapshot))}


@respx.mock
def test_crawl_tags_uploads_and_links_topicless_tiles_and_resume_replays_it():
    yaml_route = _mock_org()
    reports = []
    snapshot = _client().fetch_snapshot(on_model_done=reports.append)
    assert snapshot["tile_view_sources"]["s1"] == {
        "ecomm__order_items": {
            "viewSources": [
                {"viewName": "ecomm__order_items", "tableName": "ORDER_ITEMS",
                 "schema": "ECOMM", "catalog": "PROD"}
            ]
        },
        "fleet": {"viewSources": [], "usesUpload": True},
    }
    # The report is what a checkpoint saves, so it must survive JSON.
    resumed_from = {r["model_id"]: json.loads(json.dumps(r)) for r in reports}
    calls = yaml_route.call_count
    resumed = _client().fetch_snapshot(resume=resumed_from)
    assert yaml_route.call_count == calls
    assert resumed["tile_view_sources"] == snapshot["tile_view_sources"]

    out = _transform(snapshot)
    prefix = f"default/omni/{EPOCH}"
    topic = out[f"{prefix}/model/s1/topic/orders"]
    assert topic["attributes"]["assetTags"] == [UPLOAD_TAG]
    doc = out[f"{prefix}/document/d1"]
    assert doc["attributes"]["assetTags"] == [UPLOAD_TAG]
    proc = out[f"{prefix}/process/source/document/d1"]
    assert [i["attributes"]["arsIdentity"]["components"] for i in proc["attributes"]["inputs"]] == [
        out[f"{prefix}/process/source/topic/s1/orders"]["attributes"]["inputs"][0][
            "attributes"
        ]["arsIdentity"]["components"]
    ]
    assert proc["attributes"]["outputs"] == [
        {"typeName": "OmniV01Document", "uniqueAttributes": {"qualifiedName": f"{prefix}/document/d1"}}
    ]
    assert _transform(resumed) == out


# ---------------------------------------------------------------- transformer


def _snapshot(**overrides) -> dict:
    snap = {
        "connections": [{"id": "c1", "name": "SF", "database": "PROD"}],
        "models": [{"id": "s1", "modelKind": "SHARED", "connectionId": "c1"},
                   {"id": "w1", "modelKind": "WORKBOOK", "connectionId": "c1", "baseModelId": "s1"}],
        "topics": [],
        "folders": [],
        "documents": [{"identifier": "d1", "name": "Ops", "tileTopics": [],
                       "tileViews": [{"modelId": "s1", "viewName": "orders"}]}],
        "document_model_ids": ["w1"],
        "tile_view_sources": {},
    }
    snap.update(overrides)
    return snap


def test_topic_is_tagged_when_any_record_uses_an_upload():
    rows = [
        {"modelId": "w1", "owningModelId": "s1", "name": "t", "viewSources": []},
        {"modelId": "s1", "owningModelId": "s1", "name": "t", "viewSources": [], "usesUpload": True},
        {"modelId": "s1", "owningModelId": "s1", "name": "plain", "viewSources": []},
    ]
    for order in (rows, rows[::-1]):
        out = _transform(_snapshot(topics=order))
        assert out[f"default/omni/{EPOCH}/model/s1/topic/t"]["attributes"]["assetTags"] == [UPLOAD_TAG]
        assert "assetTags" not in out[f"default/omni/{EPOCH}/model/s1/topic/plain"]["attributes"]


def test_document_without_resolved_tile_views_is_untouched():
    out = _transform(_snapshot())
    doc = out[f"default/omni/{EPOCH}/document/d1"]
    assert "assetTags" not in doc["attributes"]
    assert f"default/omni/{EPOCH}/process/source/document/d1" not in out


def test_no_source_map_means_no_tile_lineage_but_still_a_tag():
    snap = _snapshot(tile_view_sources={"s1": {"orders": {
        "viewSources": [{"viewName": "orders", "tableName": "ORDERS", "schema": "E", "catalog": "P"}],
        "usesUpload": True,
    }}})
    entities = OmniMetadataTransformer(connection_epoch_ms=EPOCH).transform(snapshot=snap)
    out = {e["attributes"]["qualifiedName"]: e for e in entities}
    assert out[f"default/omni/{EPOCH}/document/d1"]["attributes"]["assetTags"] == [UPLOAD_TAG]
    assert not [q for q in out if "/process/source/" in q]


def test_tables_from_several_tiles_are_one_process_without_duplicates():
    table = {"viewName": "orders", "tableName": "ORDERS", "schema": "E", "catalog": "P"}
    other = {"viewName": "users", "tableName": "USERS", "schema": "E", "catalog": None}
    snap = _snapshot(
        documents=[{"identifier": "d1", "name": "Ops", "tileTopics": [], "tileViews": [
            {"modelId": "s1", "viewName": "orders"},
            {"modelId": "w1", "viewName": "orders"},
            {"modelId": "w1", "viewName": "users"},
            {"modelId": "w1", "viewName": "gone"},
        ]}],
        tile_view_sources={"s1": {"orders": {"viewSources": [table]}},
                           "w1": {"orders": {"viewSources": [table]},
                                  "users": {"viewSources": [other]}}},
    )
    proc = _transform(snap)[f"default/omni/{EPOCH}/process/source/document/d1"]
    qns = [i["attributes"]["arsIdentity"]["fallbackQualifiedName"]
           for i in proc["attributes"]["inputs"]]
    # A null catalog falls back to the connection's database, as for topics.
    assert qns == ["default/snowflake/1700000001/P/E/ORDERS",
                   "default/snowflake/1700000001/PROD/E/USERS"]
