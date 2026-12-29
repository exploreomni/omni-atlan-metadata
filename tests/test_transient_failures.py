"""A fetch that failed for a reason a retry could fix must not become a deleted
asset: publish deletes what a run does not return."""

import httpx
import pytest
import respx

from app.client import ClientClass, OmniApiError
from app.omni_app import CRAWL_MAX_ATTEMPTS, current_attempt, transient_failure_rate

BASE = "https://test.omniapp.co/api/v1"
EMPTY = {"records": [], "pageInfo": {"hasNextPage": False}}


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    monkeypatch.setattr("app.client.time.sleep", lambda _s: None)


def _client() -> ClientClass:
    return ClientClass(
        credentials={"omni_base_url": "https://test.omniapp.co/api", "omni_api_token": "t"},
        rpm=0,
    )


def _mock_docs(details: dict[str, httpx.Response]) -> None:
    respx.get(f"{BASE}/connections").mock(
        return_value=httpx.Response(200, json={"connections": []})
    )
    respx.get(f"{BASE}/models").mock(return_value=httpx.Response(200, json=EMPTY))
    respx.get(f"{BASE}/folders").mock(return_value=httpx.Response(200, json=EMPTY))
    respx.get(f"{BASE}/documents").mock(
        return_value=httpx.Response(
            200,
            json={
                "records": [{"identifier": i} for i in details],
                "pageInfo": {"hasNextPage": False},
            },
        )
    )
    for identifier, response in details.items():
        respx.get(f"{BASE}/documents/{identifier}").mock(return_value=response)


def _ok(n: int) -> dict[str, httpx.Response]:
    return {f"ok{i}": httpx.Response(200, json={"modelId": f"m{i}"}) for i in range(n)}


@respx.mock
def test_a_transient_document_failure_fails_a_strict_attempt():
    _mock_docs({**_ok(99), "bad": httpx.Response(500, text="boom")})
    with pytest.raises(OmniApiError) as exc:
        _client().fetch_snapshot(max_transient_failure_rate=0.0)
    assert exc.value.retryable
    assert "document_detail" in str(exc.value)


@respx.mock
def test_the_last_attempt_tolerates_a_small_share():
    _mock_docs({**_ok(99), "bad": httpx.Response(500, text="boom")})
    snapshot = _client().fetch_snapshot()
    assert len(snapshot["documents"]) == 100


@respx.mock
def test_the_last_attempt_still_fails_above_the_share():
    # Above both 2% and the document floor of 25.
    _mock_docs({**_ok(70), **{f"bad{i}": httpx.Response(500) for i in range(30)}})
    with pytest.raises(OmniApiError) as exc:
        _client().fetch_snapshot()
    assert "25 tolerated" in str(exc.value)


@respx.mock
def test_the_last_attempt_tolerates_up_to_the_document_floor():
    # 17 of 513 (3.3%) failed one real last attempt; documents are few, so a
    # short burst of rate limiting is enough to pass 2%.
    _mock_docs({**_ok(75), **{f"bad{i}": httpx.Response(500) for i in range(25)}})
    snapshot = _client().fetch_snapshot()
    assert len(snapshot["documents"]) == 100


@respx.mock
def test_the_document_floor_does_not_apply_to_a_strict_attempt():
    _mock_docs({**_ok(90), **{f"bad{i}": httpx.Response(500) for i in range(10)}})
    with pytest.raises(OmniApiError):
        _client().fetch_snapshot(max_transient_failure_rate=0.0)


@respx.mock
def test_a_permanent_404_never_counts_as_transient():
    _mock_docs({**_ok(5), "gone": httpx.Response(404)})
    snapshot = _client().fetch_snapshot(max_transient_failure_rate=0.0)
    assert len(snapshot["documents"]) == 6


@respx.mock
def test_a_transient_model_yaml_failure_fails_a_strict_attempt():
    respx.get(f"{BASE}/connections").mock(
        return_value=httpx.Response(200, json={"connections": []})
    )
    respx.get(f"{BASE}/models").mock(
        return_value=httpx.Response(
            200,
            json={
                "records": [{"id": f"mod{i}"} for i in range(1, 51)],
                "pageInfo": {"hasNextPage": False},
            },
        )
    )
    respx.get(f"{BASE}/folders").mock(return_value=httpx.Response(200, json=EMPTY))
    respx.get(f"{BASE}/documents").mock(return_value=httpx.Response(200, json=EMPTY))
    respx.get(f"{BASE}/models/mod1/yaml").mock(return_value=httpx.Response(500))
    for i in range(2, 51):
        respx.get(f"{BASE}/models/mod{i}/yaml").mock(
            return_value=httpx.Response(200, json={"files": {}})
        )
    with pytest.raises(OmniApiError) as exc:
        _client().fetch_snapshot(max_transient_failure_rate=0.0)
    assert "model_yaml" in str(exc.value)


def test_early_attempts_tolerate_nothing_and_the_last_a_small_share():
    assert transient_failure_rate(1) == 0.0
    assert transient_failure_rate(CRAWL_MAX_ATTEMPTS - 1) == 0.0
    assert transient_failure_rate(CRAWL_MAX_ATTEMPTS) == 0.02


def test_outside_a_task_the_attempt_is_the_first():
    assert current_attempt() == 1


@respx.mock
def test_a_flaky_document_still_lets_the_attempt_crawl_and_checkpoint_its_models():
    """Failing before the model pass would bank no progress, so the last attempt
    would have to crawl the whole org alone."""
    respx.get(f"{BASE}/connections").mock(
        return_value=httpx.Response(200, json={"connections": []})
    )
    respx.get(f"{BASE}/models").mock(
        return_value=httpx.Response(
            200,
            json={"records": [{"id": "mod1", "modelKind": "SHARED"}], "pageInfo": {"hasNextPage": False}},
        )
    )
    respx.get(f"{BASE}/folders").mock(return_value=httpx.Response(200, json=EMPTY))
    respx.get(f"{BASE}/documents").mock(
        return_value=httpx.Response(
            200, json={"records": [{"identifier": "bad"}], "pageInfo": {"hasNextPage": False}}
        )
    )
    respx.get(f"{BASE}/documents/bad").mock(return_value=httpx.Response(500))
    respx.get(f"{BASE}/models/mod1/yaml").mock(
        return_value=httpx.Response(200, json={"files": {}})
    )
    reports = []
    with pytest.raises(OmniApiError, match="document_detail"):
        _client().fetch_snapshot(max_transient_failure_rate=0.0, on_model_done=reports.append)
    assert [r["model_id"] for r in reports] == ["mod1"]
