"""Resuming a crawl after a failed attempt.

The model pass is the long part of a crawl (hours on a large org). These tests
cover the three pieces that let a retry pick up where the last attempt
stopped instead of starting from zero:

- the client reports each finished model with the failures it caused, and
  can be handed those reports back to skip the models on the next attempt;
- the checkpointer saves the reports to object storage and reads them back;
- the crawl task wires the two together and is allowed to retry.
"""

import asyncio
import json

import httpx
import pytest
import respx
from application_sdk.storage import create_memory_store

from app.checkpoint import (
    CrawlCheckpoint,
    ModelCheckpointer,
    load_finished_models,
    topic_records,
)
from app.client import ClientClass, OmniApiError

BASE = "https://test.omniapp.co/api"
CREDS = {"omni_base_url": BASE, "omni_api_token": "tok-test"}
EMPTY = {"records": [], "pageInfo": {"hasNextPage": False}}
TOPIC = "label: Orders\nbase_view: orders_view\n"

MODELS = [
    {"id": "ok1", "modelKind": "SHARED", "connectionId": "c1"},
    {"id": "ok2", "modelKind": "SHARED", "connectionId": "c1"},
    # Enough readable models that one failing YAML stays under the client's
    # 20% abort threshold.
    *({"id": f"ok{i}", "modelKind": "SHARED", "connectionId": "c1"} for i in range(3, 7)),
    {"id": "nope", "name": "Locked", "modelKind": "SHARED", "connectionId": "c2"},
    {"id": "flaky", "modelKind": "SHARED", "connectionId": "c1"},
]


def _client(monkeypatch) -> ClientClass:
    monkeypatch.setattr("app.client.time.sleep", lambda _s: None)
    return ClientClass(credentials=CREDS, rpm=0)


def _mock_org(
    models=MODELS, flaky_status=500, topic_status=404, forbidden_body="You do not have permission"
) -> dict[str, respx.Route]:
    """Listings plus one YAML route per model; returns the YAML routes.

    ``topic_status`` is what every topic-detail request answers: 404 (Omni
    cannot compile the topic, a permanent answer) or e.g. 500 (transient).
    """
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
    respx.get(url__regex=r".*/v1/models/[^/]+/topic/.*").mock(
        return_value=httpx.Response(topic_status, text="boom")
    )
    routes = {}
    for m in models:
        mid = m["id"]
        if mid == "nope":
            response = httpx.Response(403, text=forbidden_body)
        elif mid == "flaky":
            response = (
                httpx.Response(200, json={"files": {}})
                if flaky_status == 200
                else httpx.Response(flaky_status, text="boom")
            )
        else:
            response = httpx.Response(
                200, json={"files": {f"{mid}_orders.topic": TOPIC}}
            )
        routes[mid] = respx.get(
            f"{BASE}/v1/models/{mid}/yaml", params={"mode": "combined"}
        ).mock(return_value=response)
    return routes


def _crawl(client, **kwargs):
    reports: list[dict] = []
    # These tests inject failures on purpose to see what a resume does with them.
    kwargs.setdefault("max_transient_failure_rate", 1.0)
    snapshot = client.fetch_snapshot(
        max_concurrency=2,
        crawl_only_content_backed_workbooks=False,
        on_model_done=reports.append,
        **kwargs,
    )
    return snapshot, {r["model_id"]: r for r in reports}


# --- the client ---------------------------------------------------------------


@respx.mock
def test_each_finished_model_is_reported_with_its_own_failures(monkeypatch):
    """Failure tallies must be attributable to one model: a resumed run adds
    back only the tallies of the models it skips, so the abort threshold and
    the run's reported counts come out the same as an uninterrupted run."""
    _mock_org()
    _, reports = _crawl(_client(monkeypatch))

    assert set(reports) == {m["id"] for m in MODELS}
    assert [t["name"] for t in reports["ok1"]["topics"]] == ["ok1_orders"]
    assert "model_yaml" not in reports["ok1"]["failures"]
    assert reports["nope"]["failures"] == {"model_yaml_forbidden": 1}
    assert reports["nope"]["forbidden"] == ["SHARED", "c2"]
    assert reports["flaky"]["failures"] == {"model_yaml": 1}
    assert reports["flaky"]["topics"] == []


@respx.mock
def test_resumed_models_are_not_fetched_again_and_counts_match(monkeypatch):
    _mock_org()
    first_client = _client(monkeypatch)
    first, reports = _crawl(first_client)

    respx.reset()
    routes = _mock_org()
    client = _client(monkeypatch)
    resumed, _ = _crawl(client, resume=reports)

    assert all(
        route.call_count == 0 for mid, route in routes.items() if mid != "flaky"
    )
    key = lambda t: (t["modelId"], t["name"])  # noqa: E731
    assert sorted(resumed["topics"], key=key) == sorted(first["topics"], key=key)
    # Same tallies as the uninterrupted run: restored models add theirs back,
    # and the refetched flaky model counts its failure once, not twice.
    assert client._failures == first_client._failures
    assert client._forbidden_model_ids == ["nope"]
    assert client._forbidden_model_scopes == [("SHARED", "c2")]


@respx.mock
def test_a_model_whose_yaml_failed_is_fetched_again_on_resume(monkeypatch):
    """A transient YAML failure is exactly what a retry can fix, so the model
    is not restored from the checkpoint; it is crawled again and its earlier
    failure is not counted twice."""
    _mock_org()
    _, reports = _crawl(_client(monkeypatch))
    assert reports["flaky"]["failures"] == {"model_yaml": 1}

    respx.reset()
    routes = _mock_org(flaky_status=200)
    client = _client(monkeypatch)
    resumed, _ = _crawl(client, resume=reports)

    assert routes["flaky"].call_count == 1
    assert client._failures["model_yaml"] == 0


@respx.mock
def test_resume_drops_models_no_longer_listed(monkeypatch):
    """A model deleted between attempts must not come back from the
    checkpoint, or publish would keep an asset Omni no longer has."""
    _mock_org()
    _, reports = _crawl(_client(monkeypatch))

    respx.reset()
    _mock_org(models=[m for m in MODELS if m["id"] != "ok2"])
    resumed, _ = _crawl(_client(monkeypatch), resume=reports)

    assert "ok2" not in {t["modelId"] for t in resumed["topics"]}
    assert "ok1" in {t["modelId"] for t in resumed["topics"]}


@respx.mock
def test_a_model_with_a_transient_topic_failure_is_fetched_again_on_resume(monkeypatch):
    """A topic-detail failure that a retry can fix (a 5xx, a 429 after
    backoff) loses that topic's lineage, dimensions and measures. Restoring
    the model from the checkpoint would keep it lost on every attempt."""
    _mock_org(topic_status=500)
    _, reports = _crawl(_client(monkeypatch))
    assert reports["ok1"]["failures"].get("topic_detail")

    respx.reset()
    routes = _mock_org()
    _crawl(_client(monkeypatch), resume=reports)

    assert routes["ok1"].call_count == 1


@respx.mock
def test_a_topic_omni_cannot_compile_does_not_force_a_refetch(monkeypatch):
    """A topic-detail 404 is Omni's final answer, so it does not make the
    model's crawl incomplete."""
    _mock_org(topic_status=404)
    _, reports = _crawl(_client(monkeypatch))

    respx.reset()
    routes = _mock_org()
    _crawl(_client(monkeypatch), resume=reports)

    assert routes["ok1"].call_count == 0


@respx.mock
def test_a_topic_failure_a_retry_cannot_fix_does_not_force_a_refetch(monkeypatch):
    """A 400 on a topic's detail will be a 400 again, so re-crawling the
    model on every attempt would only spend the time resume saves."""
    _mock_org(topic_status=400)
    _, reports = _crawl(_client(monkeypatch))
    assert reports["ok1"]["failures"].get("topic_detail")

    respx.reset()
    routes = _mock_org()
    _crawl(_client(monkeypatch), resume=reports)

    assert routes["ok1"].call_count == 0


@respx.mock
def test_a_403_that_may_be_a_burst_is_fetched_again_on_resume(monkeypatch):
    """Omni answers some request bursts with a 403 whose body is not the
    permission message. That verdict must not be replayed as final."""
    _mock_org(forbidden_body="Invalid bearer token")
    _, reports = _crawl(_client(monkeypatch))
    assert reports["nope"]["forbidden"] == ["SHARED", "c2"]

    respx.reset()
    routes = _mock_org()
    client = _client(monkeypatch)
    _crawl(client, resume=reports)

    assert routes["nope"].call_count == 1
    assert client._forbidden_model_ids == ["nope"]
    assert client._failures["model_yaml_forbidden"] == 1


@respx.mock
def test_a_permanent_403_is_replayed_from_the_checkpoint(monkeypatch):
    _mock_org()
    _, reports = _crawl(_client(monkeypatch))

    respx.reset()
    routes = _mock_org()
    _crawl(_client(monkeypatch), resume=reports)

    assert routes["nope"].call_count == 0


def _only_locked_models():
    return [{"id": "nope", "name": "Locked", "modelKind": "SHARED", "connectionId": "c2"}]


@respx.mock
def test_a_token_that_can_read_no_model_fails_without_a_retry(monkeypatch):
    """When every model answered with Omni's permission message, a retry
    gets the same answer; it should fail once instead of three times."""
    _mock_org(models=_only_locked_models())
    with pytest.raises(OmniApiError) as raised:
        _crawl(_client(monkeypatch))
    assert raised.value.retryable is False
    # Keeps its 403 so the task reports a permission error, not an internal one.
    assert raised.value.status_code == 403


@respx.mock
def test_every_model_refused_in_a_burst_is_still_retried(monkeypatch):
    _mock_org(models=_only_locked_models(), forbidden_body="Invalid bearer token")
    with pytest.raises(OmniApiError) as raised:
        _crawl(_client(monkeypatch))
    assert raised.value.retryable is True


# --- the checkpointer -----------------------------------------------------------


PREFIX = "artifacts/apps/omni-app/workflows/wf-1/run-1/crawl-checkpoint"


def _report(mid, **extra):
    return {"model_id": mid, "topics": [{"name": f"{mid}_t"}], "failures": {},
            "forbidden": None, **extra}


@pytest.mark.asyncio
async def test_flushed_reports_are_read_back_and_beat_their_position():
    store = create_memory_store()
    beats: list[CrawlCheckpoint] = []
    cp = ModelCheckpointer(PREFIX, heartbeat=beats.append, store=store)
    cp.record(_report("m1"))
    cp.record(_report("m2"))
    await cp.flush()
    cp.record(_report("m3"))
    await cp.flush()
    await cp.flush()  # nothing pending: no empty chunk, no extra beat

    assert [(b.chunks, b.models_done) for b in beats] == [(1, 2), (2, 3)]
    loaded = await load_finished_models(PREFIX, beats[-1], store=store)
    assert set(loaded) == {"m1", "m2", "m3"}
    assert list(topic_records(loaded["m3"])) == [{"name": "m3_t"}]


@pytest.mark.asyncio
async def test_a_resumed_checkpointer_continues_numbering():
    store = create_memory_store()
    beats: list[CrawlCheckpoint] = []
    first = ModelCheckpointer(PREFIX, heartbeat=beats.append, store=store)
    first.record(_report("m1"))
    await first.flush()

    second = ModelCheckpointer(
        PREFIX, heartbeat=beats.append, store=store, resume_from=beats[-1]
    )
    second.record(_report("m2"))
    await second.flush()

    assert (beats[-1].chunks, beats[-1].models_done) == (2, 2)
    loaded = await load_finished_models(PREFIX, beats[-1], store=store)
    assert set(loaded) == {"m1", "m2"}


@pytest.mark.asyncio
async def test_a_failed_upload_keeps_the_reports_for_the_next_flush(monkeypatch):
    store = create_memory_store()
    beats: list[CrawlCheckpoint] = []
    cp = ModelCheckpointer(PREFIX, heartbeat=beats.append, store=store)
    cp.record(_report("m1"))

    import app.checkpoint as checkpoint

    real_upload = checkpoint.upload_file_from_bytes

    async def broken(*_a, **_k):
        raise OSError("store unreachable")

    monkeypatch.setattr(checkpoint, "upload_file_from_bytes", broken)
    await cp.flush()
    assert beats == []  # nothing saved, so the position must not move

    monkeypatch.setattr(checkpoint, "upload_file_from_bytes", real_upload)
    cp.record(_report("m2"))
    await cp.flush()
    loaded = await load_finished_models(PREFIX, beats[-1], store=store)
    assert set(loaded) == {"m1", "m2"}


@pytest.mark.asyncio
async def test_an_unreadable_chunk_costs_only_its_own_models():
    """A lost chunk must not stop the resume: its models are simply absent
    from the result, so the client crawls them again."""
    store = create_memory_store()
    beats: list[CrawlCheckpoint] = []
    cp = ModelCheckpointer(PREFIX, heartbeat=beats.append, store=store)
    cp.record(_report("m1"))
    await cp.flush()

    claims_two = CrawlCheckpoint(chunks=2, models_done=2)
    assert set(await load_finished_models(PREFIX, claims_two, store=store)) == {"m1"}
    assert await load_finished_models(PREFIX, None, store=store) == {}


@pytest.mark.asyncio
async def test_periodic_flush_saves_while_the_crawl_runs():
    store = create_memory_store()
    beats: list[CrawlCheckpoint] = []
    cp = ModelCheckpointer(PREFIX, heartbeat=beats.append, store=store)
    flusher = asyncio.create_task(cp.flush_every(0.01))
    cp.record(_report("m1"))
    for _ in range(100):
        if beats:
            break
        await asyncio.sleep(0.01)
    flusher.cancel()
    assert beats and beats[-1].models_done == 1


def test_reports_survive_values_json_cannot_encode_natively():
    """Topic labels come from YAML, which can parse a bare date into a
    datetime; a checkpoint write must not crash the crawl on one."""
    import datetime

    from app.checkpoint import encode_reports

    line = encode_reports([_report("m1", topics=[{"label": datetime.date(2026, 1, 2)}])])
    assert json.loads(line)["topics"] == [{"label": "2026-01-02"}]
