"""Omni connector: crawl an Omni org and hand Atlas entities to publish.

``run()`` is the only entry point. It resolves the credential channels once,
runs one ``@task`` that crawls Omni and transforms the snapshot into Atlas
entities, then delivers those files to object storage with the SDK's
``upload_refs`` fan-in. The platform's publish node reads the returned
prefixes and diffs the tenant against them, so an asset Omni no longer
returns is deleted from Atlan.

Crawl and transform share one task on purpose: the snapshot is the whole org
(tens of thousands of models on a large one), and splitting the task would
upload and re-download it between the two halves for no gain.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import threading
from collections import defaultdict
from typing import Any

from application_sdk.app import App, task
from application_sdk.contracts.storage import DeclaredFile, UploadRefsInput
from application_sdk.contracts.types import FileReference, StorageTier
from application_sdk.credentials import route_credentials
from application_sdk.errors import InvalidInputError
from application_sdk.observability.logger_adaptor import get_logger

from app.client import ClientClass
from app.contracts import (
    ExtractTransformInput,
    ExtractTransformOutput,
    OmniRunInput,
    OmniRunOutput,
    TransformedFile,
)
from app.credentials import flatten_credentials
from app.handler import OmniHandler  # noqa: F401 — registers the handler
from app.transformer import OmniMetadataTransformer

logger = get_logger(__name__)

# The crawl is one long activity. Measured runtime on the largest org with
# data is ~3h, so 8h leaves headroom while still bounding total work. The
# heartbeat is what makes that ceiling enforceable: Temporal delivers the
# timeout and cancellation to the worker on a heartbeat, so without one a
# timed-out crawl keeps calling Omni unobserved (one run ran ~9h44m past its
# deadline). A retry restarts the crawl from zero, so on a multi-hour
# extraction it buys nothing but a second full window of load on Omni's API;
# raise the attempt count once the crawl can resume from a checkpoint.
CRAWL_TIMEOUT_SECONDS = 8 * 60 * 60
CRAWL_HEARTBEAT_TIMEOUT_SECONDS = 5 * 60
CRAWL_AUTO_HEARTBEAT_SECONDS = 30
CRAWL_MAX_ATTEMPTS = 1


def connection_epoch_ms(connection_qualified_name: str) -> str:
    """Return the ``<epoch_ms>`` segment of ``default/omni/<epoch_ms>``.

    Every Omni qualifiedName is built under it, so a run without one cannot
    produce a single valid entity.
    """
    # Every Omni qualifiedName embeds this epoch (the transformer builds
    # default/omni/<epoch_ms>/...), so a connection without a numeric one cannot
    # produce a valid entity; failing here names the cause instead of failing
    # inside the transform.
    parts = connection_qualified_name.split("/")
    epoch = parts[2] if len(parts) >= 3 else ""
    if not epoch.isdigit():
        # conformance: ignore[P049] strict on purpose, see the comment above
        raise InvalidInputError(
            message=(
                "The connection qualifiedName must look like "
                "'default/omni/<epoch_ms>' with a numeric third segment; got "
                f"{connection_qualified_name!r}."
            ),
            field="connection",
        )
    return epoch


def parse_source_connection_map(value: str) -> dict[str, str]:
    """Parse the form's free-text JSON map; tolerate an empty or bad value."""
    if not value or not value.strip():
        return {}
    try:
        parsed = json.loads(value)
    except ValueError:
        logger.warning(
            "atlan_source_connection_map is not valid JSON; ignoring it.", exc_info=True
        )
        return {}
    if not isinstance(parsed, dict):
        logger.warning("atlan_source_connection_map is not a JSON object; ignoring it.")
        return {}
    return {str(k): str(v) for k, v in parsed.items() if k and v}


def ars_lookup_connection_qns(source_connection_map: dict[str, str]) -> list[str]:
    """The mapped warehouse connections, as publish's ARS lookup allowlist.

    Without it publish searches every connection of a ref's connector type,
    so on a tenant with two Redshift connections holding the same
    database/schema/table the topic could be linked to the wrong one.
    """
    return sorted(
        {str(qn).strip().rstrip("/") for qn in source_connection_map.values() if qn}
    )


# Entities carrying an ARS reference are resolved by publish before anything
# else, and only from flat files directly under transformed/resolvable/.
RESOLVABLE = "resolvable"


def transformed_leaf(group: str) -> str:
    """The object-store key of a group's file under ``transformed/``."""
    return f"{RESOLVABLE}/0.json" if group == RESOLVABLE else f"{group}/result-0.json"


def write_entities_by_type(
    out_dir: str, entities: list[dict[str, Any]]
) -> dict[str, tuple[str, int]]:
    """Write one JSONL file per group under ``out_dir``.

    An entity with an ``arsIdentity`` anywhere in it goes to
    ``resolvable/0.json``; every other entity goes to
    ``<typeName>/result-0.json``. Returns ``{group: (path, record_count)}``.
    """
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for entity in entities:
        group = (
            RESOLVABLE
            if "arsIdentity" in json.dumps(entity)
            else str(entity.get("typeName") or "unknown")
        )
        grouped[group].append(entity)

    written: dict[str, tuple[str, int]] = {}
    for type_name, rows in grouped.items():
        path = os.path.join(out_dir, *transformed_leaf(type_name).split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:  # noqa: ASYNC230 — runs in a worker thread
            for row in rows:
                handle.write(json.dumps(row))
                handle.write("\n")
        written[type_name] = (path, len(rows))
    return written


class OmniApp(App):
    """Crawls Omni connections, models, topics, folders and documents."""

    name = "omni-app"

    @task(
        timeout_seconds=CRAWL_TIMEOUT_SECONDS,
        heartbeat_timeout_seconds=CRAWL_HEARTBEAT_TIMEOUT_SECONDS,
        auto_heartbeat_seconds=CRAWL_AUTO_HEARTBEAT_SECONDS,
        retry_max_attempts=CRAWL_MAX_ATTEMPTS,
    )
    async def extract_and_transform(
        self, input: ExtractTransformInput
    ) -> ExtractTransformOutput:
        raw = await self.context.resolve_credential_raw_or_inline(
            input.credential_ref, input.inline_credentials
        )
        credentials = flatten_credentials(raw)
        credentials["rate_limit_rpm"] = input.rate_limit_rpm

        # A client per run, never shared: one worker runs several activities
        # concurrently, and a shared client would send one org's requests with
        # another org's token. Throttling stays process-wide per Omni host.
        run_client = ClientClass(credentials=credentials)
        # fetch_snapshot is synchronous and runs for hours on a large org, so it
        # runs off the event loop to keep heartbeats flowing. A thread cannot be
        # killed, so cancellation is passed in cooperatively: the client checks
        # `abort` before every request and the pool drains within one in-flight
        # request per worker.
        abort = threading.Event()
        try:
            snapshot = await self.run_in_thread(
                run_client.fetch_snapshot,
                page_size=input.page_size,
                max_pages=input.max_pages,
                max_concurrency=input.max_concurrency,
                crawl_only_content_backed_workbooks=input.crawl_only_content_backed_workbooks,
                abort=abort,
            )
        except asyncio.CancelledError:
            abort.set()
            raise
        finally:
            run_client.close()

        transformer = OmniMetadataTransformer(
            connection_epoch_ms=input.connection_epoch_ms,
            atlan_source_connection_map=dict(input.atlan_source_connection_map),
        )
        entities = await self.run_in_thread(transformer.transform, snapshot=snapshot)

        out_dir = os.path.join(tempfile.mkdtemp(prefix="omni-transform-"), "transformed")
        written = await self.run_in_thread(write_entities_by_type, out_dir, entities)

        # Run detail goes to the log rather than the output contract. The
        # swallowed-error tallies matter most: a run that reports success but
        # lost most of its topics must be visible from the worker log alone.
        forbidden = list(getattr(run_client, "_forbidden_model_ids", []) or [])
        logger.info(
            "Omni extraction complete: entities=%d by_type=%s snapshot_counts=%s "
            "fetch_failures=%s fetch_stats=%s forbidden_models=%d "
            "forbidden_model_ids_sample=%s",
            len(entities),
            {name: count for name, (_, count) in written.items()},
            {
                key: len(snapshot.get(key, []))
                for key in ("connections", "models", "topics", "folders", "documents")
            },
            dict(getattr(run_client, "_failures", {})),
            dict(getattr(run_client, "_stats", {})),
            len(forbidden),
            forbidden[:50],
        )

        return ExtractTransformOutput(
            files=[
                TransformedFile(
                    type_name=name,
                    record_count=count,
                    file=FileReference.from_local(path, tier=StorageTier.RETAINED),
                )
                for name, (path, count) in sorted(written.items())
            ],
            entity_count=len(entities),
            fetch_failures={
                str(k): int(v)
                for k, v in dict(getattr(run_client, "_failures", {})).items()
            },
            forbidden_models_total=len(forbidden),
        )

    async def run(self, input: OmniRunInput) -> OmniRunOutput:  # type: ignore[override]
        connection_qn = input.connection.attributes.qualified_name
        epoch = connection_epoch_ms(connection_qn)
        cred_ref, inline_creds = route_credentials(input)
        source_map = parse_source_connection_map(input.atlan_source_connection_map)

        result = await self.extract_and_transform(
            ExtractTransformInput(
                credential_ref=cred_ref,
                inline_credentials=inline_creds,
                rate_limit_rpm=input.rate_limit_rpm,
                connection_epoch_ms=epoch,
                page_size=input.page_size,
                max_pages=input.max_pages,
                max_concurrency=input.max_concurrency,
                crawl_only_content_backed_workbooks=input.crawl_only_content_backed_workbooks,
                atlan_source_connection_map=source_map,
            )
        )

        # upload_refs lands every file under one prefix and verifies the
        # delivery against the declaration. An empty declaration comes back as
        # an empty prefix, never one naming an empty tree: publish diffs the
        # tenant against this prefix, and an empty tree reads as "delete
        # everything".
        delivered = await self.upload_refs(
            UploadRefsInput(
                files=[
                    DeclaredFile(ref=f.file, label=transformed_leaf(f.type_name))
                    for f in result.files
                    if f.file is not None and f.record_count
                ],
                prefix=(
                    f"artifacts/apps/{self.name}/workflows/{input.workflow_id}/"
                    f"{self.run_id}/transformed"
                ),
                tier=StorageTier.RETAINED,
            )
        )

        return OmniRunOutput(
            transformed_data_prefix=delivered.prefix,
            connection_qualified_name=connection_qn,
            publish_state_prefix=(
                f"persistent-artifacts/apps/atlan-publish-app/state/"
                f"{connection_qn}/publish-state"
            ),
            current_state_prefix=f"argo-artifacts/{connection_qn}/current-state",
            ars_lookup_connection_qns=ars_lookup_connection_qns(source_map),
            entity_count=result.entity_count,
        )
