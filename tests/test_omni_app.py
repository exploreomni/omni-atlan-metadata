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
    [("false", False), ("0", False), ("null", False), ("true", True), (None, True)],
)
def test_workbook_filter_flag_strings(value, expected):
    # bool("false") is True, so string flags must be parsed, not cast.
    run = OmniRunInput(crawl_only_content_backed_workbooks=value)
    assert run.crawl_only_content_backed_workbooks is expected


def test_source_connection_map_parses_json():
    raw = json.dumps({"snow-uuid": "default/snowflake/1", "": "x", "bq": ""})
    assert parse_source_connection_map(raw) == {"snow-uuid": "default/snowflake/1"}


@pytest.mark.parametrize("raw", ["", "   ", "not json", "[1, 2]"])
def test_source_connection_map_bad_or_empty_is_empty(raw):
    assert parse_source_connection_map(raw) == {}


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
    written = write_entities_by_type(str(tmp_path), [ars_process, plain_process])
    assert {name: count for name, (_, count) in written.items()} == {
        "resolvable": 1,
        "Process": 1,
    }
    assert written["resolvable"][0] == str(tmp_path / "resolvable" / "0.json")


# --- the crawl task -----------------------------------------------------------


SNAPSHOT = {"connections": [], "models": [], "topics": [], "folders": [], "documents": []}
RESOLVED = {"host": "https://org.omniapp.co/api", "password": "tok-secret"}


async def _run_task(resolved=RESOLVED, transform_entities=None):
    app = OmniApp()
    ctx = MagicMock()
    ctx.resolve_credential_raw_or_inline = AsyncMock(return_value=resolved)
    entities = transform_entities or [{"typeName": "OmniV01Folder", "attributes": {}}]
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
    assert [(f.type_name, f.record_count) for f in out.files] == [("OmniV01Folder", 1)]
    assert out.entity_count == 1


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
