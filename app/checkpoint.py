"""Save crawl progress so a retried attempt resumes instead of starting over.

The model pass is most of a crawl's time: hours on a large org, at roughly one
model per request round-trip under Omni's rate limit. Without a checkpoint a
retry repeats all of it, so an attempt that ran out of time at 70% could never
finish on a retry either.

As each model finishes, the client hands over a small report: the model's
topics plus the failures it caused. ``ModelCheckpointer`` collects those
reports and, every couple of minutes, writes the new ones to object storage as
one JSONL chunk. It then records its position in the task's heartbeat. On a
retry, ``load_finished_models`` reads the chunks back and the client skips
those models.

The reports go to object storage rather than into the heartbeat because the
heartbeat travels through Temporal, which caps its payload far below the size
of a large org's topics. The heartbeat carries only the chunk count.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import threading
from typing import Any, Callable, Iterator, Mapping

from application_sdk.contracts.base import HeartbeatDetails
from application_sdk.observability.logger_adaptor import get_logger
from application_sdk.storage import download_file, upload_file_from_bytes

logger = get_logger(__name__)

#: How often finished models are written out. A retry redoes at most this much
#: of the crawl; each write is one small object, so 2 minutes is about 240
#: objects on an 8-hour attempt.
FLUSH_INTERVAL_SECONDS = 120


class CrawlCheckpoint(HeartbeatDetails):
    """How far the model pass got: the chunks written so far."""

    chunks: int = 0
    models_done: int = 0


def chunk_key(prefix: str, index: int) -> str:
    return f"{prefix}/chunk-{index:05d}.jsonl"


def encode_reports(reports: list[dict[str, Any]]) -> str:
    """One JSON line per report. Topic fields parsed from YAML can be dates;
    they are written as strings, as they would be in the published entity."""
    return "".join(json.dumps(r, default=str) + "\n" for r in reports)


class ModelCheckpointer:
    """Collects finished-model reports and writes them out in chunks.

    ``record`` is called from the crawl's worker thread; ``flush`` runs on
    the task's event loop. A report is dropped from memory only after the
    chunk holding it has been written.
    """

    def __init__(
        self,
        prefix: str,
        *,
        heartbeat: Callable[[CrawlCheckpoint], None],
        store: Any = None,
        resume_from: CrawlCheckpoint | None = None,
    ) -> None:
        self._prefix = prefix
        self._heartbeat = heartbeat
        self._store = store
        self._chunks = resume_from.chunks if resume_from else 0
        self._models_done = resume_from.models_done if resume_from else 0
        self._pending: list[dict[str, Any]] = []
        self._pending_lock = threading.Lock()
        self._flush_lock = asyncio.Lock()

    def record(self, report: dict[str, Any]) -> None:
        with self._pending_lock:
            self._pending.append(report)

    async def flush(self) -> None:
        """Write the pending reports as the next chunk, then beat the new
        position. A failed write keeps the reports for the next flush and
        does not fail the crawl: losing a checkpoint costs re-crawl time on a
        retry, never correctness."""
        async with self._flush_lock:
            with self._pending_lock:
                batch, self._pending = self._pending, []
            if not batch:
                return
            try:
                await upload_file_from_bytes(
                    chunk_key(self._prefix, self._chunks),
                    encode_reports(batch).encode("utf-8"),
                    self._store,
                )
            except Exception:
                with self._pending_lock:
                    self._pending[:0] = batch
                logger.warning(
                    "Crawl checkpoint write failed; %d finished models will be "
                    "retried on the next write.",
                    len(batch),
                    exc_info=True,
                )
                return
            self._chunks += 1
            self._models_done += len(batch)
            self._heartbeat(
                CrawlCheckpoint(chunks=self._chunks, models_done=self._models_done)
            )

    async def flush_every(self, interval_seconds: float) -> None:
        """Flush on a timer until cancelled."""
        while True:
            await asyncio.sleep(interval_seconds)
            await self.flush()


def _share_topic_bodies(report: dict[str, Any], bodies: dict[str, dict[str, Any]]) -> None:
    """Hold a report's topics as shared bodies plus the model id.

    Workbooks inherit the same topics, so the saved reports repeat each topic
    once per workbook: about 1.3M records on the largest org. Identical bodies
    (every field but ``modelId``) become one object, and the replay adds the
    model id back one record at a time (see ``topic_records``).
    """
    topics = report.get("topics") or []
    model_ids = {t.get("modelId") for t in topics}
    if len(model_ids) != 1 or not all("modelId" in t for t in topics):
        return
    shared = []
    for topic in topics:
        body = {k: v for k, v in topic.items() if k != "modelId"}
        key = json.dumps(body, sort_keys=True, default=str)
        shared.append(bodies.setdefault(key, body))
    report["topic_model_id"] = model_ids.pop()
    report["topic_bodies"] = shared
    del report["topics"]


def topic_records(report: Mapping[str, Any]) -> Iterator[dict[str, Any]]:
    """A finished model's topic records, in their saved order, whichever form
    the report holds them in."""
    if "topic_bodies" in report:
        model_id = report["topic_model_id"]
        for body in report["topic_bodies"]:
            yield {"modelId": model_id, **body}
    else:
        yield from report.get("topics") or []


async def load_finished_models(
    prefix: str, checkpoint: CrawlCheckpoint | None, *, store: Any = None
) -> dict[str, dict[str, Any]]:
    """Read the saved chunks back as ``{model_id: report}``.

    A chunk that cannot be read is skipped with a warning. That is safe: the
    client skips only the models it is handed, so the models in a lost chunk
    are crawled again rather than left out of the snapshot.
    """
    if checkpoint is None or checkpoint.chunks <= 0:
        return {}
    finished: dict[str, dict[str, Any]] = {}
    bodies: dict[str, dict[str, Any]] = {}
    unreadable = 0
    with tempfile.TemporaryDirectory(prefix="omni-checkpoint-") as tmp:
        for index in range(checkpoint.chunks):
            local = os.path.join(tmp, f"{index}.jsonl")
            try:
                await download_file(chunk_key(prefix, index), local, store)
                with open(local, encoding="utf-8") as handle:  # noqa: ASYNC230 — small local file
                    reports = [json.loads(line) for line in handle if line.strip()]
            except Exception:
                unreadable += 1
                logger.warning(
                    "Crawl checkpoint chunk %d could not be read; its models "
                    "will be crawled again.",
                    index,
                    exc_info=True,
                )
                continue
            for report in reports:
                _share_topic_bodies(report, bodies)
                finished[str(report["model_id"])] = report
    logger.info(
        "Resuming the model pass: %d models already finished (%d of %d "
        "checkpoint chunks unreadable).",
        len(finished),
        unreadable,
        checkpoint.chunks,
    )
    return finished
