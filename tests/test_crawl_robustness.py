"""Failures that would otherwise cost a whole attempt: a model that raises
mid-pass, and rate limiting on the listings every attempt starts with."""

import httpx
import pytest
import respx

from app.client import ClientClass, OmniApiError

BASE = "https://robustness-test.omniapp.co/api"
EMPTY = {"records": [], "pageInfo": {"hasNextPage": False}}


def _client() -> ClientClass:
    return ClientClass(
        credentials={"omni_base_url": BASE, "omni_api_token": "t"}, rpm=0
    )


@pytest.fixture
def sleeps(monkeypatch):
    delays: list[float] = []
    monkeypatch.setattr("app.client.time.sleep", delays.append)
    return delays


def _listings(models: list[dict]) -> None:
    respx.get(f"{BASE}/v1/connections").mock(
        return_value=httpx.Response(200, json={"connections": []})
    )
    respx.get(f"{BASE}/v1/models").mock(
        return_value=httpx.Response(
            200, json={"records": models, "pageInfo": {"hasNextPage": False}}
        )
    )
    respx.get(f"{BASE}/v1/folders").mock(return_value=httpx.Response(200, json=EMPTY))
    respx.get(f"{BASE}/v1/documents").mock(return_value=httpx.Response(200, json=EMPTY))


@respx.mock
def test_a_model_that_raises_stops_the_pass_instead_of_draining_it(monkeypatch, sleeps):
    models = [{"id": f"s{i}", "modelKind": "SHARED", "connectionId": "c1"} for i in range(50)]
    _listings(models)
    crawled: list[str] = []

    def crawl(self, model):
        crawled.append(model["id"])
        if model["id"] == "s0":
            raise OmniApiError("boom", retryable=True)
        return {"model_id": model["id"], "topics": [], "failures": {}, "complete": True}

    monkeypatch.setattr(ClientClass, "_crawl_model", crawl)
    with pytest.raises(OmniApiError, match="boom"):
        _client().fetch_snapshot(max_concurrency=1)
    # One worker: s0 raises, and at most the model already running finishes.
    assert len(crawled) <= 2


@respx.mock
def test_a_listing_rides_out_a_minute_of_rate_limiting(sleeps):
    route = respx.get(f"{BASE}/v1/models").mock(
        side_effect=[httpx.Response(429)] * 6 + [httpx.Response(200, json=EMPTY)]
    )
    assert _client().list_models() == EMPTY
    assert route.call_count == 7
    # sleeps also holds the rate limiter's waits; the backoff is the large part.
    assert sum(sleeps) > 60
    assert max(sleeps) <= 30.5


@respx.mock
def test_a_per_object_fetch_keeps_the_short_ladder(sleeps):
    route = respx.get(f"{BASE}/v1/models/m1/yaml").mock(return_value=httpx.Response(429))
    with pytest.raises(OmniApiError, match="rate-limited after retries"):
        _client().get_model_yaml("m1")
    # One request and three retries: a failed model is fetched again on resume.
    assert route.call_count == 4
