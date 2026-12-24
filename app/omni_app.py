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
from application_sdk.errors import (
    AppPermissionDeniedError,
    AuthError,
    InternalError,
    InvalidInputError,
)
from application_sdk.observability.logger_adaptor import get_logger
from application_sdk.storage import delete_prefix

from app.checkpoint import (
    FLUSH_INTERVAL_SECONDS,
    CrawlCheckpoint,
    ModelCheckpointer,
    load_finished_models,
)
from app.client import (
    TRANSIENT_FAILURE_RATE,
    ClientClass,
    OmniApiError,
    OmniForbiddenError,
)
from app.contracts import (
    DeleteCheckpointInput,
    DeleteCheckpointOutput,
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
# data is ~3h, so 8h per attempt leaves headroom while still bounding work. The
# heartbeat is what makes that ceiling enforceable: Temporal delivers the
# timeout and cancellation to the worker on a heartbeat, so without one a
# timed-out crawl keeps calling Omni unobserved (one run ran ~9h44m past its
# deadline).
#
# A retry resumes the model pass from the checkpoint (app/checkpoint.py), so
# an org too large for one attempt finishes over several. The total is capped
# below the workflow's 24h ceiling on the extract step, leaving time for the
# upload after the crawl. The first retry waits a minute, so a burst of Omni
# rate limiting that failed an attempt has eased before the next starts.
#
# The backoff cap must be at least the first wait. Temporal refuses to schedule
# an activity whose retry policy caps below its initial interval, and the
# workflow then retries that refusal forever without starting the crawl. The
# SDK's default cap is 30 seconds, so the crawl sets its own.
CRAWL_TIMEOUT_SECONDS = 8 * 60 * 60
CRAWL_TOTAL_SECONDS = 22 * 60 * 60
CRAWL_HEARTBEAT_TIMEOUT_SECONDS = 5 * 60
CRAWL_AUTO_HEARTBEAT_SECONDS = 30
CRAWL_MAX_ATTEMPTS = 3
CRAWL_RETRY_INITIAL_INTERVAL_SECONDS = 60
CRAWL_RETRY_MAX_INTERVAL_SECONDS = 5 * 60


def current_attempt() -> int:
    """This task attempt's number, 1-based; 1 outside a running task."""
    try:
        # conformance: ignore[P004] the SDK exposes no task attempt number, and the crawl's transient-failure tolerance depends on it (none before the last attempt, 2% on it)
        from temporalio import activity

        return activity.info().attempt
    except Exception:
        return 1


def transient_failure_rate(attempt: int) -> float:
    """What share of transient fetch failures this attempt tolerates.

    Publish deletes what a run does not return, so a failed attempt is cheaper
    than a thin crawl. Every attempt but the last tolerates none: the retry
    resumes from the checkpoint and fetches only what failed. The last one
    tolerates a small share, so a single Omni endpoint that errors every time
    cannot block every run for good.
    """
    return TRANSIENT_FAILURE_RATE if attempt >= CRAWL_MAX_ATTEMPTS else 0.0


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
    """Parse the form's free-text JSON map of Omni connectionId -> Atlan
    source-connection qualifiedName.

    A blank value means "no warehouse lineage". Anything else must be valid:
    a map that is silently ignored lets every run finish green with no
    lineage, so a bad one fails the run before the crawl starts.
    """
    if not value or not value.strip():
        return {}
    problem = ""
    try:
        parsed = json.loads(value)
    except ValueError as exc:
        parsed = None
        problem = f"it is not valid JSON ({exc})"
    if not problem and not isinstance(parsed, dict):
        problem = "it must be a JSON object of Omni connectionId -> Atlan connection qualifiedName"
    result: dict[str, str] = {}
    if not problem:
        for key, qn in parsed.items():
            text = str(qn).strip().rstrip("/") if isinstance(qn, str) else ""
            segments = text.split("/")
            if not key or len(segments) < 3 or not all(segments[:3]):
                problem = (
                    f"{key!r} maps to {qn!r}, which is not an Atlan connection "
                    "qualifiedName like 'default/snowflake/1700000000'"
                )
                break
            result[str(key)] = qn
    if problem:
        # conformance: ignore[P049] strict on purpose: a bad map would otherwise
        # produce a green run with no warehouse lineage.
        raise InvalidInputError(
            message=f"atlan_source_connection_map is invalid: {problem}.",
            field="atlan_source_connection_map",
        )
    return result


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


def _has_ars_ref(entity: dict[str, Any]) -> bool:
    """Whether a lineage input or output is a ref publish must resolve.

    Checked structurally: Omni labels and descriptions are free text and can
    contain any word.
    """
    attributes = entity.get("attributes") or {}
    return any(
        isinstance(ref, dict) and "arsIdentity" in (ref.get("attributes") or {})
        for side in ("inputs", "outputs")
        for ref in attributes.get(side) or []
    )


def write_entities_by_type(
    out_dir: str, entities: list[dict[str, Any]]
) -> dict[str, tuple[str, int]]:
    """Write one JSONL file per group under ``out_dir``.

    An entity whose lineage inputs or outputs carry an ``arsIdentity`` goes to
    ``resolvable/0.json``; every other entity goes to
    ``<typeName>/result-0.json``. Returns ``{group: (path, record_count)}``.
    """
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for entity in entities:
        group = (
            RESOLVABLE
            if _has_ars_ref(entity)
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


async def _save_progress(checkpointer: ModelCheckpointer | None) -> None:
    """Save the models finished since the last periodic write, so the retry
    after this failing attempt does not redo them. Bounded, because on a
    timeout the attempt has little time left; failing to save only costs the
    retry some re-crawling."""
    if checkpointer is None:
        return
    try:
        await asyncio.wait_for(checkpointer.flush(), timeout=30)
    except Exception:
        logger.warning("Could not save crawl progress before failing.", exc_info=True)


def _as_task_error(exc: OmniApiError) -> Exception:
    """Mark an Omni error that will repeat on retry as non-retryable.

    The client already says which errors those are (a rejected token, a
    permanent 403, a bad request); without this the platform would retry
    them like any other exception and repeat the listing pass each time.
    """
    if exc.retryable:
        return exc
    message = f"Omni rejected the crawl: {exc}"
    if exc.status_code == 401:
        return AuthError(message=message, cause=exc)
    if isinstance(exc, OmniForbiddenError) and not exc.permanent:
        # Omni refuses some request bursts with a 403 whose body is not its
        # permission message; a later attempt can succeed.
        return InternalError(message=message, retryable=True, cause=exc)
    if exc.status_code == 403:
        return AppPermissionDeniedError(message=message, cause=exc)
    return InternalError(message=message, retryable=False, cause=exc)


def summarize_source_lineage(
    entities: list[dict[str, Any]],
    source_map: dict[str, str],
    omni_connection_ids: set[str],
) -> tuple[int, int, list[str]]:
    """Count the warehouse-lineage records emitted, and say what looks wrong.

    Publish resolves each source table against live assets and drops the ones
    it cannot find, which the worker cannot see. What it can see: a map whose
    connection ids Omni does not have, and a map that produced no lineage at
    all. Returns (processes, inputs, warnings).
    """
    processes = 0
    inputs = 0
    for entity in entities:
        if _has_ars_ref(entity):
            processes += 1
            inputs += len((entity.get("attributes") or {}).get("inputs") or [])
    warnings: list[str] = []
    if source_map:
        unknown = sorted(k for k in source_map if k not in omni_connection_ids)
        if unknown:
            warnings.append(
                "atlan_source_connection_map names Omni connection ids this org "
                f"does not have: {unknown[:10]}"
            )
        if processes == 0:
            warnings.append(
                "atlan_source_connection_map is set but no warehouse lineage was "
                "emitted: no topic of a mapped connection had a view with a "
                "catalog, schema and table name"
            )
    return processes, inputs, warnings


CHECKPOINT_DIR = "crawl-checkpoint"


class OmniApp(App):
    """Crawls Omni connections, models, topics, folders and documents."""

    name = "omni-app"

    @task(
        timeout_seconds=CRAWL_TIMEOUT_SECONDS,
        schedule_to_close_seconds=CRAWL_TOTAL_SECONDS,
        heartbeat_timeout_seconds=CRAWL_HEARTBEAT_TIMEOUT_SECONDS,
        auto_heartbeat_seconds=CRAWL_AUTO_HEARTBEAT_SECONDS,
        retry_max_attempts=CRAWL_MAX_ATTEMPTS,
        retry_initial_interval_seconds=CRAWL_RETRY_INITIAL_INTERVAL_SECONDS,
        retry_max_interval_seconds=CRAWL_RETRY_MAX_INTERVAL_SECONDS,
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

        # Models an earlier attempt finished are restored rather than fetched
        # again; models finished from here on are saved as the crawl goes.
        checkpointer: ModelCheckpointer | None = None
        finished: dict[str, dict[str, Any]] = {}
        if input.checkpoint_prefix:
            previous = self.get_heartbeat_details(CrawlCheckpoint)
            if previous is not None:
                # The SDK's keep-alive beat re-sends this attempt's last
                # details, which are empty until the first save. Carry the
                # old checkpoint forward so an attempt that fails before its
                # first save does not erase it for the next.
                self.heartbeat(previous)
                finished = await load_finished_models(input.checkpoint_prefix, previous)
            checkpointer = ModelCheckpointer(
                input.checkpoint_prefix, heartbeat=self.heartbeat, resume_from=previous
            )
        flusher = (
            asyncio.create_task(checkpointer.flush_every(FLUSH_INTERVAL_SECONDS))
            if checkpointer is not None
            else None
        )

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
                resume=finished,
                on_model_done=checkpointer.record if checkpointer is not None else None,
                max_transient_failure_rate=transient_failure_rate(current_attempt()),
            )
        except asyncio.CancelledError:
            abort.set()
            await _save_progress(checkpointer)
            raise
        except OmniApiError as exc:
            await _save_progress(checkpointer)
            raise _as_task_error(exc) from exc
        except Exception:
            await _save_progress(checkpointer)
            raise
        finally:
            if flusher is not None:
                flusher.cancel()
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

        lineage_processes, lineage_inputs, warnings = summarize_source_lineage(
            entities,
            dict(input.atlan_source_connection_map),
            {str(c.get("id")) for c in snapshot.get("connections", []) if c.get("id")},
        )
        for warning in warnings:
            logger.warning("Warehouse lineage: %s", warning)
        if input.atlan_source_connection_map and lineage_processes == 0:
            # A map that produces nothing is a misconfiguration, and a green
            # run hides it: warehouse lineage went missing for weeks this way.
            # Fail before anything is uploaded, so publish changes nothing.
            # conformance: ignore[P049] strict on purpose, see above
            raise InvalidInputError(
                message=(
                    "atlan_source_connection_map is set but no warehouse lineage "
                    "was emitted. Check that its keys are this org's Omni "
                    "connection ids and that their views name a catalog, schema "
                    "and table; clear the map to run without warehouse lineage. "
                    + " ".join(warnings)
                ),
                field="atlan_source_connection_map",
            )
        logger.info(
            "Warehouse lineage: %d records with %d source tables sent to publish "
            "to resolve (publish drops tables it cannot find)",
            lineage_processes,
            lineage_inputs,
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
            source_lineage_processes=lineage_processes,
            source_lineage_inputs=lineage_inputs,
            warnings=warnings,
        )

    @task(timeout_seconds=300, retry_max_attempts=2)
    async def delete_checkpoint(
        self, input: DeleteCheckpointInput
    ) -> DeleteCheckpointOutput:
        """Remove a finished run's crawl checkpoint. RETAINED files are never
        cleaned up by the platform. Best effort: a failure here must not fail a
        run whose assets are already delivered."""
        # An empty or unrelated prefix would delete more than this run's chunks.
        if not input.prefix or not input.prefix.rstrip("/").endswith(CHECKPOINT_DIR):
            return DeleteCheckpointOutput()
        try:
            return DeleteCheckpointOutput(deleted=await delete_prefix(input.prefix))
        except Exception:
            logger.warning("Could not delete the crawl checkpoint.", exc_info=True)
            return DeleteCheckpointOutput()

    async def run(self, input: OmniRunInput) -> OmniRunOutput:  # type: ignore[override]
        connection_qn = input.connection.attributes.qualified_name
        epoch = connection_epoch_ms(connection_qn)
        cred_ref, inline_creds = route_credentials(input)
        source_map = parse_source_connection_map(input.atlan_source_connection_map)
        run_prefix = f"artifacts/apps/{self.name}/workflows/{input.workflow_id}/{self.run_id}"
        checkpoint_prefix = f"{run_prefix}/{CHECKPOINT_DIR}"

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
                checkpoint_prefix=checkpoint_prefix,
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
                prefix=f"{run_prefix}/transformed",
                tier=StorageTier.RETAINED,
            )
        )

        # The files are delivered, so the resume points are no longer needed.
        try:
            await self.delete_checkpoint(DeleteCheckpointInput(prefix=checkpoint_prefix))
        except Exception:
            logger.warning("Crawl checkpoint cleanup failed.", exc_info=True)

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
            source_lineage_processes=result.source_lineage_processes,
            source_lineage_inputs=result.source_lineage_inputs,
            warnings=result.warnings,
        )
