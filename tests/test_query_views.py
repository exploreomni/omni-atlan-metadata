"""Warehouse lineage through query views (`.query.view` with a `query:` block).

Shapes are taken from real query views on partners.omniapp.co."""

from app.client import ClientClass

CREDS = {"omni_base_url": "https://test.omniapp.co/api", "omni_api_token": "tok-test"}

ORDERS = "table_name: ORDER_ITEMS\nschema: ECOMM\ncatalog: PROD\n"
USERS = "table_name: USERS\nschema: ECOMM\ncatalog: PROD\n"
OPPS = "table_name: OPPORTUNITY_HISTORY\nschema: SAAS\ncatalog: PROD\n"

# base_view plus fields from the same view (user_order_facts on partners).
USER_ORDER_FACTS = """
query:
  fields:
    ecomm__order_items.user_id: user_id
    ecomm__order_items.count: lifetime_order_items
  base_view: ecomm__order_items
  default_group_by: false
dimensions:
  lifetime_order_items: {}
"""
# Fields only, no base_view (logistics_fleet shape), across two views.
FLEET = """
query:
  fields:
    saas__opportunity_history.id: id
    ecomm__users.created_date[date]: created
"""
SQL_VIEW = "sql: SELECT id FROM users\ndimensions:\n  id: {}\n"


def _client() -> ClientClass:
    return ClientClass(credentials=CREDS, rpm=0)


def _files(**extra: str) -> dict:
    files = {
        "ECOMM/order_items.view": ORDERS,
        "ECOMM/users.view": USERS,
        "SAAS/opportunity_history.view": OPPS,
    }
    files.update(extra)
    return files


def _tables(detail: dict) -> list[str]:
    return [v["tableName"] for v in detail["viewSources"]]


def test_topic_joining_a_query_view_gets_its_tables():
    client = _client()
    views = client._views_from_payload(_files(**{"user_order_facts.query.view": USER_ORDER_FACTS}))
    parsed = {"base_view": "ecomm__users", "joins": {"user_order_facts": {}}}
    detail = client._topic_detail_from_views(parsed, "ecomm__users", views, {})
    assert _tables(detail) == ["USERS", "ORDER_ITEMS"]
    assert detail["viewSources"][1]["viewName"] == "ecomm__order_items"


def test_query_view_without_base_view_uses_field_prefixes():
    client = _client()
    views = client._views_from_payload(_files(**{"fleet.query.view": FLEET}))
    detail = client._topic_detail_from_views({"base_view": "fleet"}, "fleet", views, {})
    assert _tables(detail) == ["OPPORTUNITY_HISTORY", "USERS"]


def test_query_view_on_a_query_view_is_followed():
    client = _client()
    outer = "query:\n  fields:\n    user_order_facts.user_id: user_id\n  base_view: user_order_facts\n"
    views = client._views_from_payload(
        _files(**{"user_order_facts.query.view": USER_ORDER_FACTS, "outer.query.view": outer})
    )
    detail = client._topic_detail_from_views({"base_view": "outer"}, "outer", views, {})
    assert _tables(detail) == ["ORDER_ITEMS"]


def test_table_reached_twice_is_listed_once():
    client = _client()
    views = client._views_from_payload(_files(**{"user_order_facts.query.view": USER_ORDER_FACTS}))
    parsed = {"base_view": "ecomm__order_items", "joins": {"user_order_facts": {}}}
    detail = client._topic_detail_from_views(parsed, "ecomm__order_items", views, {})
    assert _tables(detail) == ["ORDER_ITEMS"]


def test_cycle_and_unresolved_sources_are_safe():
    client = _client()
    a = "query:\n  base_view: b\n  fields:\n    missing_view.x: x\n"
    b = "query:\n  base_view: a\n"
    views = client._views_from_payload(_files(**{"a.query.view": a, "b.query.view": b}))
    detail = client._topic_detail_from_views({"base_view": "a"}, "a", views, {})
    assert detail["viewSources"] == []
    assert client._stats["query_view_sources_unresolved"] == 1


def test_sql_query_view_is_still_skipped():
    client = _client()
    views = client._views_from_payload(_files(**{"raw.query.view": SQL_VIEW}))
    detail = client._topic_detail_from_views({"base_view": "raw"}, "raw", views, {})
    assert detail["viewSources"] == []
