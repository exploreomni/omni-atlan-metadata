"""Tests for app/omni_app.py, app/contracts.py and app/credentials.py.

These cover what v2's get_workflow_args used to normalise by hand (connection
shapes, epoch derivation, form strings) and the crawl task's credential and
client handling.
"""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from application_sdk.errors import InvalidInputError
from application_sdk.handler.contracts import HandlerCredential

from app.contracts import ExtractTransformInput, OmniRunInput
from app.credentials import flatten_credentials
from app.omni_app import (
    OmniApp,
    connection_epoch_ms,
    parse_source_connection_map,
    write_entities_by_type,
)

QN = "default/omni/1747156800000"
CONNECTION = {"typeName": "Connection", "attributes": {"qualifiedName": QN, "name": "omni-prod"}}


# --- connection and epoch ---------------------------------------------------


def test_epoch_derived_from_connection_qn():
    assert connection_epoch_ms(QN) == "1747156800000"


def test_epoch_ignores_extra_segments():
    assert connection_epoch_ms(QN + "/extra") == "1747156800000"


@pytest.mark.parametrize("qn", ["", "default/omni", "default/omni/omni-prod"])
def test_epoch_rejects_missing_or_non_numeric(qn):
    with pytest.raises(InvalidInputError):
        connection_epoch_ms(qn)


def test_connection_accepted_as_object():
    assert OmniRunInput(connection=CONNECTION).connection.attributes.qualified_name == QN


def test_connection_accepted_as_json_string():
    # Workflow parameters can arrive as strings; the widget's object then comes
    # through as JSON text.
    parsed = OmniRunInput(connection=json.dumps(CONNECTION))
    assert parsed.connection.attributes.qualified_name == QN


def test_empty_connection_string_is_the_default():
    assert OmniRunInput(connection="").connection.attributes.qualified_name == ""


# --- form values --------------------------------------------------------------


def test_defaults():
    run = OmniRunInput()
    assert (run.page_size, run.max_pages, run.max_concurrency, run.rate_limit_rpm) == (
        50,
        None,
        10,
        60,
    )
    assert run.crawl_only_content_backed_workbooks is True
    assert run.atlan_source_connection_map == ""


@pytest.mark.parametrize("value", ["", "null", "None", None])
def test_unset_max_pages_becomes_none(value):
    assert OmniRunInput(max_pages=value).max_pages is None


def test_numeric_strings_are_coerced():
    run = OmniRunInput(page_size="25", max_pages="3", max_concurrency="4")
    assert (run.page_size, run.max_pages, run.max_concurrency) == (25, 3, 4)


@pytest.mark.parametrize(
    ("value", "expected"),
    [("false", False), ("0", False), ("true", True), (None, True)],
)
def test_workbook_filter_flag_strings(value, expected):
    # bool("false") is True, so string flags must be parsed, not cast.
    run = OmniRunInput(crawl_only_content_backed_workbooks=value)
    assert run.crawl_only_content_backed_workbooks is expected


def test_source_connection_map_parses_json():
    raw = json.dumps({"snow-uuid": "default/snowflake/1", "bq": "default/bigquery/2"})
    assert parse_source_connection_map(raw) == {
        "snow-uuid": "default/snowflake/1",
        "bq": "default/bigquery/2",
    }


@pytest.mark.parametrize("raw", ["", "   "])
def test_a_blank_source_connection_map_means_no_lineage(raw):
    assert parse_source_connection_map(raw) == {}


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "[1, 2]",
        '{"c1": ""}',
        '{"": "default/snowflake/1"}',
        '{"c1": "snowflake"}',
        '{"c1": "default/snowflake"}',
        '{"c1": 5}',
        '{"c1": "default/snowflake/1", "c2": "oops"}',
    ],
)
def test_an_invalid_source_connection_map_fails_the_run_instead_of_being_ignored(raw):
    """Ignoring it lets every run finish green with no warehouse lineage."""
    with pytest.raises(InvalidInputError) as exc:
        parse_source_connection_map(raw)
    assert "atlan_source_connection_map" in str(exc.value)


def test_a_trailing_slash_on_a_connection_qualified_name_is_accepted():
    assert parse_source_connection_map('{"c1": "default/snowflake/1/"}') == {
        "c1": "default/snowflake/1/"
    }


# --- credentials --------------------------------------------------------------


def test_flatten_handler_pairs_strips_extra_prefix():
    pairs = [
        HandlerCredential(key="host", value="https://org.omniapp.co/api"),
        HandlerCredential(key="password", value="tok"),
        HandlerCredential(key="extra.verify_ssl", value="false"),
    ]
    assert flatten_credentials(pairs) == {
        "host": "https://org.omniapp.co/api",
        "password": "tok",
        "verify_ssl": "false",
    }


@pytest.mark.parametrize("extra", [{"verify_ssl": False}, json.dumps({"verify_ssl": False})])
def test_flatten_resolved_ref_lifts_extra(extra):
    flat = flatten_credentials({"host": "h", "password": "p", "extra": extra})
    assert flat == {"host": "h", "password": "p", "verify_ssl": False}


def test_flatten_empty():
    assert flatten_credentials(None) == {}
    assert flatten_credentials([]) == {}


# --- transformed output layout ------------------------------------------------


def test_entities_written_one_file_per_type(tmp_path):
    entities = [
        {"typeName": "OmniV01Model", "attributes": {"qualifiedName": "a"}},
        {"typeName": "OmniV01Topic", "attributes": {"qualifiedName": "b"}},
        {"typeName": "OmniV01Model", "attributes": {"qualifiedName": "c"}},
    ]
    written = write_entities_by_type(str(tmp_path), entities)
    assert {name: count for name, (_, count) in written.items()} == {
        "OmniV01Model": 2,
        "OmniV01Topic": 1,
    }
    path, _ = written["OmniV01Model"]
    assert path == str(tmp_path / "OmniV01Model" / "result-0.json")
    rows = [json.loads(line) for line in open(path, encoding="utf-8")]
    assert [r["attributes"]["qualifiedName"] for r in rows] == ["a", "c"]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("", True), ("null", True), (None, True), ("true", True), ("false", False), (False, False)],
)
def test_the_workbook_filter_stays_on_unless_turned_off(raw, expected):
    """Workflows created before the form had this toggle send it blank. A
    blank must keep the filter on, or a large org starts crawling every
    temporary session workbook."""
    kwargs = {} if raw is None else {"crawl_only_content_backed_workbooks": raw}
    assert OmniRunInput(**kwargs).crawl_only_content_backed_workbooks is expected


def test_ars_entities_are_routed_to_resolvable(tmp_path):
    """Publish resolves ARS refs only in transformed/resolvable/*.json (flat,
    not nested); an ARS-bearing entity anywhere else reaches Atlas
    unresolved and is rejected."""
    ars_process = {
        "typeName": "Process",
        "attributes": {"inputs": [{"typeName": "Table",
                                   "attributes": {"arsIdentity": {"components": {}}}}]},
    }
    plain_process = {"typeName": "Process", "attributes": {"qualifiedName": "p"}}
    # Free text from Omni can contain the word; it is not an ARS ref.
    topic = {"typeName": "OmniV01Topic", "attributes": {"description": "uses arsIdentity"}}
    written = write_entities_by_type(str(tmp_path), [ars_process, plain_process, topic])
    assert {name: count for name, (_, count) in written.items()} == {
        "resolvable": 1,
        "Process": 1,
        "OmniV01Topic": 1,
    }
    assert written["resolvable"][0] == str(tmp_path / "resolvable" / "0.json")


# --- the crawl task -----------------------------------------------------------


SNAPSHOT = {"connections": [], "models": [], "topics": [], "folders": [], "documents": []}
RESOLVED = {"host": "https://org.omniapp.co/api", "password": "tok-secret"}


async def _run_task(resolved=RESOLVED, transform_entities=None):
    app = OmniApp()
    ctx = MagicMock()
    ctx.resolve_credential_raw_or_inline = AsyncMock(return_value=resolved)
    # The map below is set, so the task fails without warehouse lineage.
    entities = transform_entities or [
        {"typeName": "OmniV01Folder", "attributes": {}},
        _lineage_process(1),
    ]
    with (
        patch.object(OmniApp, "context", ctx, create=True),
        patch("app.omni_app.ClientClass") as client_ctor,
        patch("app.omni_app.OmniMetadataTransformer") as transformer_ctor,
    ):
        client_ctor.return_value.fetch_snapshot.return_value = SNAPSHOT
        client_ctor.return_value._forbidden_model_ids = ["m1", "m2"]
        client_ctor.return_value._failures = {"topic_detail": 3, "model_yaml": 0}
        client_ctor.return_value._stats = {}
        transformer_ctor.return_value.transform.return_value = entities
        out = await app.extract_and_transform(
            ExtractTransformInput(
                connection_epoch_ms="1747156800000",
                rate_limit_rpm=30,
                atlan_source_connection_map={"c1": "default/snowflake/1"},
            )
        )
    return out, ctx, client_ctor, transformer_ctor


@pytest.mark.asyncio
async def test_task_builds_client_from_resolved_credentials():
    _, ctx, client_ctor, _ = await _run_task()
    ctx.resolve_credential_raw_or_inline.assert_awaited_once()
    loaded = client_ctor.call_args.kwargs["credentials"]
    assert loaded["host"] == "https://org.omniapp.co/api"
    assert loaded["password"] == "tok-secret"
    assert loaded["rate_limit_rpm"] == 30


@pytest.mark.asyncio
async def test_task_uses_a_per_run_client_and_closes_it():
    """One worker runs several activities at once; a shared client would send
    one org's requests with another org's token."""
    _, _, client_ctor, _ = await _run_task()
    client_ctor.assert_called_once()
    client_ctor.return_value.close.assert_called_once()


@pytest.mark.asyncio
async def test_task_passes_form_settings_to_transformer():
    _, _, _, transformer_ctor = await _run_task()
    kwargs = transformer_ctor.call_args.kwargs
    assert kwargs["connection_epoch_ms"] == "1747156800000"
    assert kwargs["atlan_source_connection_map"] == {"c1": "default/snowflake/1"}


@pytest.mark.asyncio
async def test_task_output_carries_failure_counts():
    # Task results are what the workflow history shows; a run that reports
    # success but swallowed errors must be visible there, not only in logs.
    out, _, _, _ = await _run_task()
    assert out.fetch_failures == {"topic_detail": 3, "model_yaml": 0}
    assert out.forbidden_models_total == 2
    # The lineage record goes to publish's resolvable file.
    assert [(f.type_name, f.record_count) for f in out.files] == [
        ("OmniV01Folder", 1),
        ("resolvable", 1),
    ]
    assert out.entity_count == 2


@pytest.mark.asyncio
async def test_secret_reaches_neither_task_output_nor_written_files():
    # Even if an entity echoed the resolved credential back, the task output
    # must carry only counts and file references. The written file is checked
    # too, so a regression that writes the credential dict out is caught.
    out, _, _, _ = await _run_task()
    assert "tok-secret" not in out.model_dump_json()
    for f in out.files:
        assert "tok-secret" not in open(f.file.local_path, encoding="utf-8").read()


# --- blank and invalid numbers ------------------------------------------------


@pytest.mark.parametrize("blank", ["", "null", None])
def test_blank_numbers_take_defaults(blank):
    run = OmniRunInput(page_size=blank, max_concurrency=blank, rate_limit_rpm=blank)
    assert (run.page_size, run.max_concurrency, run.rate_limit_rpm) == (50, 10, 60)


@pytest.mark.parametrize("field", ["page_size", "max_concurrency", "rate_limit_rpm"])
def test_zero_is_rejected_at_input(field):
    # max_concurrency=0 used to reach ThreadPoolExecutor(max_workers=0) and
    # crash only after the whole listing pass.
    with pytest.raises(ValueError):
        OmniRunInput(**{field: 0})


# --- ARS lookup scope -----------------------------------------------------------


def test_ars_lookups_are_scoped_to_the_mapped_connections():
    """Without an allowlist, publish searches every connection of the ref's
    connector type, so a tenant with two Redshift connections holding the same
    database/schema/table could link the topic to the wrong one."""
    from app.omni_app import ars_lookup_connection_qns

    mapping = {"c1": "default/redshift/1", "c2": "default/redshift/2", "c3": "default/redshift/1"}
    assert ars_lookup_connection_qns(mapping) == ["default/redshift/1", "default/redshift/2"]
    # No map, no allowlist: publish keeps its own discovery (and there is no
    # source lineage to resolve anyway).
    assert ars_lookup_connection_qns({}) == []


def test_publish_node_receives_the_lookup_allowlist():
    manifest = json.load(open("app/generated/manifest.json", encoding="utf-8"))
    args = manifest["dag"]["publish"]["inputs"]["args"]
    assert args["ars_lookup_connection_qns"] == "$.extract.outputs.ars_lookup_connection_qns"


# --- resuming a failed crawl ------------------------------------------------------


def test_crawl_task_retries_within_the_workflow_ceiling():
    """A retry resumes from the checkpoint, so the task may retry. Each attempt
    gets the full per-attempt timeout, so the total must still end before the
    workflow's own 24h ceiling on the extract step, with room for upload."""
    from application_sdk.app.task import get_task_metadata

    meta = get_task_metadata(OmniApp.extract_and_transform)
    manifest = json.load(open("app/generated/manifest.json", encoding="utf-8"))
    workflow_ceiling = manifest["dag"]["extract"]["error_handling"][
        "start_to_close_timeout_seconds"
    ]
    assert meta.retry_max_attempts > 1
    assert meta.schedule_to_close_seconds is not None
    assert meta.schedule_to_close_seconds < workflow_ceiling


class _ResumingTaskContext:
    """Task context whose previous attempt left a checkpoint."""

    def __init__(self, checkpoint):
        self.checkpoint = checkpoint
        self.beats = []

    async def run_in_thread(self, func, *args, **kwargs):
        return func(*args, **kwargs)

    def heartbeat(self, *details):
        self.beats.append(details)

    def get_last_heartbeat_details(self):
        return (self.checkpoint,) if self.checkpoint else ()

    def get_heartbeat_details(self, cls):
        return self.checkpoint


PREFIX = "artifacts/apps/omni-app/workflows/wf-1/run-1/crawl-checkpoint"
REPORT = {"model_id": "m1", "topics": [], "failures": {}, "forbidden": None}


async def _run_checkpointed_task(monkeypatch, checkpoint=None, crawl=None):
    from application_sdk.app.base import App

    task_ctx = _ResumingTaskContext(checkpoint)
    monkeypatch.setattr(App, "_task_context", task_ctx)
    loaded = AsyncMock(return_value={"m1": REPORT} if checkpoint else {})
    monkeypatch.setattr("app.omni_app.load_finished_models", loaded)
    uploads = AsyncMock(return_value="sha")
    monkeypatch.setattr("app.checkpoint.upload_file_from_bytes", uploads)

    app = OmniApp()
    ctx = MagicMock()
    ctx.resolve_credential_raw_or_inline = AsyncMock(return_value=RESOLVED)
    with (
        patch.object(OmniApp, "context", ctx, create=True),
        patch("app.omni_app.ClientClass") as client_ctor,
        patch("app.omni_app.OmniMetadataTransformer") as transformer_ctor,
    ):
        client_ctor.return_value.fetch_snapshot.side_effect = crawl or (
            lambda **_k: SNAPSHOT
        )
        client_ctor.return_value._forbidden_model_ids = []
        client_ctor.return_value._failures = {}
        client_ctor.return_value._stats = {}
        transformer_ctor.return_value.transform.return_value = []
        await app.extract_and_transform(
            ExtractTransformInput(connection_epoch_ms="1", checkpoint_prefix=PREFIX)
        )
    return client_ctor, loaded, uploads, task_ctx


@pytest.mark.asyncio
async def test_a_retry_resumes_from_the_previous_attempts_checkpoint(monkeypatch):
    from app.checkpoint import CrawlCheckpoint

    previous = CrawlCheckpoint(chunks=3, models_done=40)
    client_ctor, loaded, _, _ = await _run_checkpointed_task(monkeypatch, previous)

    assert loaded.await_args.args == (PREFIX, previous)
    kwargs = client_ctor.return_value.fetch_snapshot.call_args.kwargs
    assert kwargs["resume"] == {"m1": REPORT}
    assert callable(kwargs["on_model_done"])


@pytest.mark.asyncio
async def test_progress_is_saved_when_the_crawl_fails(monkeypatch):
    """The periodic save may not have run since the last models finished; a
    failing attempt writes them before the error propagates, so the retry
    does not redo them."""

    def crawl(**kwargs):
        kwargs["on_model_done"](REPORT)
        raise RuntimeError("Omni went away")

    with pytest.raises(RuntimeError, match="Omni went away"):
        await _run_checkpointed_task(monkeypatch, crawl=crawl)
    # _run_checkpointed_task raised before returning, so read the patched
    # upload back from the module.
    import app.checkpoint as checkpoint

    uploads = checkpoint.upload_file_from_bytes
    assert uploads.await_count == 1
    key, body = uploads.await_args.args[:2]
    assert key == f"{PREFIX}/chunk-00000.jsonl"
    assert json.loads(body)["model_id"] == "m1"


@pytest.mark.asyncio
async def test_an_error_omni_will_repeat_is_not_retried(monkeypatch):
    """With retries on, a rejected token must fail once rather than crawl the
    listing three times to hit the same 401."""
    from application_sdk.errors import AuthError

    from app.client import NonRetryableOmniApiError

    def crawl(**_k):
        raise NonRetryableOmniApiError("401 Unauthorized", status_code=401)

    with pytest.raises(AuthError) as raised:
        await _run_checkpointed_task(monkeypatch, crawl=crawl)
    assert raised.value.effective_retryable is False


@pytest.mark.asyncio
async def test_a_permanent_403_fails_once(monkeypatch):
    from application_sdk.errors import AppPermissionDeniedError

    from app.client import OmniForbiddenError

    def crawl(**_k):
        raise OmniForbiddenError("403", body="You do not have permission", permanent=True)

    with pytest.raises(AppPermissionDeniedError) as raised:
        await _run_checkpointed_task(monkeypatch, crawl=crawl)
    assert raised.value.effective_retryable is False


@pytest.mark.asyncio
async def test_a_403_that_may_be_a_burst_is_retried(monkeypatch):
    """Omni refuses some request bursts with a 403 whose body is not its
    permission message; the next attempt can succeed, so it must get one."""
    from application_sdk.errors import InternalError

    from app.client import OmniForbiddenError

    def crawl(**_k):
        raise OmniForbiddenError("403", body="Invalid bearer token")

    with pytest.raises(InternalError) as raised:
        await _run_checkpointed_task(monkeypatch, crawl=crawl)
    assert raised.value.effective_retryable is True


@pytest.mark.asyncio
async def test_a_resumed_attempt_keeps_the_checkpoint_until_it_saves_its_own(monkeypatch):
    """The SDK's keep-alive beat re-sends this attempt's last details, which
    are empty until the first save. If that empty beat lands first and this
    attempt then fails too, the next one would find no checkpoint and crawl
    everything again. So the resumed attempt carries the old one forward."""
    from app.checkpoint import CrawlCheckpoint

    previous = CrawlCheckpoint(chunks=3, models_done=40)
    _, _, _, task_ctx = await _run_checkpointed_task(monkeypatch, previous)
    assert task_ctx.beats[0] == (previous,)


def test_crawl_retry_backoff_is_a_valid_temporal_policy():
    """Temporal refuses to schedule an activity whose retry policy caps the
    interval below the first one, and the workflow then loops on that refusal
    without ever starting the crawl. The SDK caps at 30s by default, so a
    longer first retry needs a cap of its own."""
    from application_sdk.app.task import get_task_metadata

    from app.omni_app import OmniApp

    meta = get_task_metadata(OmniApp.extract_and_transform)
    assert meta is not None
    assert meta.retry_max_interval_seconds >= meta.retry_initial_interval_seconds


# --- checkpoint cleanup -----------------------------------------------------------


@pytest.mark.asyncio
async def test_a_finished_runs_checkpoint_is_deleted():
    from app.contracts import DeleteCheckpointInput

    with patch("app.omni_app.delete_prefix", AsyncMock(return_value=4)) as delete:
        out = await OmniApp().delete_checkpoint(DeleteCheckpointInput(prefix=PREFIX))
    delete.assert_awaited_once_with(PREFIX)
    assert out.deleted == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["", "artifacts/apps/omni-app", "artifacts/apps/omni-app/workflows/wf-1/run-1/transformed"])
async def test_cleanup_never_deletes_outside_the_checkpoint_prefix(prefix):
    from app.contracts import DeleteCheckpointInput

    with patch("app.omni_app.delete_prefix", AsyncMock()) as delete:
        out = await OmniApp().delete_checkpoint(DeleteCheckpointInput(prefix=prefix))
    delete.assert_not_awaited()
    assert out.deleted == 0


@pytest.mark.asyncio
async def test_a_failed_cleanup_does_not_fail_the_run():
    from app.contracts import DeleteCheckpointInput

    with patch("app.omni_app.delete_prefix", AsyncMock(side_effect=OSError("store down"))):
        out = await OmniApp().delete_checkpoint(DeleteCheckpointInput(prefix=PREFIX))
    assert out.deleted == 0


# --- warehouse lineage diagnostics ----------------------------------------------


def _lineage_process(inputs: int) -> dict:
    return {
        "typeName": "Process",
        "attributes": {
            "qualifiedName": "p",
            "inputs": [
                {"typeName": "Table", "attributes": {"arsIdentity": {"components": {}}}}
                for _ in range(inputs)
            ],
        },
    }


def test_lineage_summary_counts_the_records_sent_to_publish():
    from app.omni_app import summarize_source_lineage

    plain = {"typeName": "Process", "attributes": {"inputs": [], "outputs": []}}
    processes, inputs, warnings = summarize_source_lineage(
        [_lineage_process(2), _lineage_process(1), plain],
        {"c1": "default/snowflake/1"},
        {"c1"},
    )
    assert (processes, inputs, warnings) == (2, 3, [])


def test_a_map_that_produced_no_lineage_is_reported():
    from app.omni_app import summarize_source_lineage

    _, _, warnings = summarize_source_lineage(
        [], {"c1": "default/snowflake/1"}, {"c1"}
    )
    assert len(warnings) == 1 and "no warehouse lineage was emitted" in warnings[0]


def test_map_keys_that_are_not_omni_connections_are_reported():
    from app.omni_app import summarize_source_lineage

    _, _, warnings = summarize_source_lineage(
        [_lineage_process(1)], {"typo": "default/snowflake/1"}, {"c1"}
    )
    assert len(warnings) == 1 and "typo" in warnings[0]


@pytest.mark.asyncio
async def test_a_map_that_produced_no_lineage_fails_the_run_before_upload():
    from application_sdk.errors import InvalidInputError

    with pytest.raises(InvalidInputError) as exc:
        await _run_task(transform_entities=[{"typeName": "OmniV01Folder", "attributes": {}}])
    assert exc.value.field == "atlan_source_connection_map"
    assert "no warehouse lineage was emitted" in str(exc.value)


def test_no_map_means_no_lineage_warnings():
    from app.omni_app import summarize_source_lineage

    assert summarize_source_lineage([], {}, {"c1"}) == (0, 0, [])


@pytest.mark.asyncio
async def test_the_task_output_carries_the_lineage_summary_and_warnings():
    out, *_ = await _run_task(transform_entities=[_lineage_process(2)])
    assert out.source_lineage_processes == 1
    assert out.source_lineage_inputs == 2
    # SNAPSHOT's connections do not include "c1", the key the task test maps.
    assert any("c1" in w for w in out.warnings)
