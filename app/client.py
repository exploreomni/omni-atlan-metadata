from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime
from functools import partial
import hashlib
import random
import re
import threading
import time
from typing import Any, Callable, Iterator, Mapping, Sequence

import httpx
import yaml
from application_sdk.observability.logger_adaptor import get_logger

from app.model_filter import is_workbook_without_content
from app.checkpoint import topic_records
from app.topic_collector import TopicCollector, tile_pairs_from_documents

logger = get_logger(__name__)

# Omni's documented API rate limit. Each request gates through a token bucket
# so concurrent threads collectively respect the cap.
OMNI_DEFAULT_RPM = 60

# Omni rejects anything larger with "Page size cannot exceed 100".
OMNI_MAX_PAGE_SIZE = 100

# A 403 from Omni is ambiguous: the API answers a rapid burst with 403
# "Invalid bearer token" rather than 429, but it also answers a model the
# token genuinely cannot read with 403 — and that one never clears on retry.
# One measured crawl of a large estate (~5,200 models) spent 7-21% of its
# request budget re-trying a fixed set of 585 forbidden models three times
# each. Rule: a 403 gets ONE re-check after a short pause (long enough for a
# burst to drain); a second 403 is forbidden for that path. Whether the run
# as a whole is refused is judged once, after the model pass: see the
# every-model-forbidden check in `fetch_snapshot`.
_FORBIDDEN_RECHECK_SECONDS = 5.0
_FORBIDDEN_RECHECK_JITTER_SECONDS = 2.0
_FORBIDDEN_BODY_SNIPPET_CHARS = 200

# A 403 whose body matches one of these substrings (case-insensitive) is Omni
# saying the token does not have access to this specific resource — not a
# burst. Those never clear on retry, so we skip the recheck. One measured
# large-tenant run burned ~3.1h re-checking 2,800 confirmed per-model perms
# denials at 30 req/min. Match is substring, not
# exact-equals, so a minor message tweak doesn't suddenly re-add the recheck.
_FORBIDDEN_PERMANENT_BODY_MARKERS = (
    "you do not have permission",
)


def _verify_ssl_from(value: Any) -> bool:
    """TLS verification is on unless the credential explicitly turns it off.

    Credential extras arrive as strings, and ``bool("false")`` is True while
    ``bool("")`` is False, so a plain ``bool()`` gets both cases backwards.
    """
    if value is None or isinstance(value, bool):
        return value is not False
    text = str(value).strip().lower()
    if text in ("", "null", "none"):
        return True
    return text not in ("false", "0", "no", "off")


class _RateLimiter:
    """Thread-safe minimum-interval gate. With rpm=60 calls are spaced ≥1s apart."""

    def __init__(self, rpm: int):
        self.min_interval = 60.0 / rpm if rpm and rpm > 0 else 0.0
        self._lock = threading.Lock()
        self._next_allowed = 0.0

    def tighten_to(self, rpm: int) -> None:
        """Adopt a MORE restrictive rate; never loosen.

        The limiter protects the Omni host, so the most conservative rpm any
        run asked for wins. Raising a host's rpm needs a worker restart. An
        operator who sets rate_limit_rpm low because Omni is 429-ing must not
        silently get an earlier run's higher rate.
        """
        interval = 60.0 / rpm if rpm and rpm > 0 else 0.0
        with self._lock:
            if interval > self.min_interval:
                self.min_interval = interval

    def acquire(self) -> None:
        if self.min_interval <= 0:
            return
        with self._lock:
            now = time.monotonic()
            if now >= self._next_allowed:
                self._next_allowed = now + self.min_interval
                wait = 0.0
            else:
                wait = self._next_allowed - now
                self._next_allowed += self.min_interval
        if wait > 0:
            time.sleep(wait)


# Rate limiting is a property of the Omni host, not of a run — five concurrent
# activities against the same tenant sharing five 60 rpm limiters is 300 rpm
# at Omni's door, which the API rejects. This cache hands each host a single
# limiter that all runs against it share. Keyed on `<base_url>|<rpm>` so a
# per-run rpm override doesn't clobber the default (paranoia: same tenant,
# different operator-configured rpm shouldn't be a mystery).
_HOST_RATE_LIMITERS: dict[str, _RateLimiter] = {}
_HOST_RATE_LIMITERS_LOCK = threading.Lock()


def _get_host_rate_limiter(base_url: str, rpm: int) -> _RateLimiter:
    # Keyed on the host alone: the limit belongs to the host, so two runs with
    # different operator-configured rpm must not each get their own limiter and
    # sum at Omni's door. The most restrictive rpm wins (see `tighten_to`).
    key = base_url
    with _HOST_RATE_LIMITERS_LOCK:
        limiter = _HOST_RATE_LIMITERS.get(key)
        if limiter is None:
            limiter = _RateLimiter(rpm)
            _HOST_RATE_LIMITERS[key] = limiter
        else:
            limiter.tighten_to(rpm)
    return limiter


def _parse_dt(value: Any) -> str | None:
    """Normalise an ISO-8601 string to canonical isoformat.

    Returns None on parse failure so the bad value never reaches the
    transformer's _epoch_ms (which would otherwise raise and take down
    the whole run — see PART-1079 rev 2 in the Atlan review).
    """
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).isoformat()
    except (ValueError, TypeError):
        return None


@dataclass
class OmniCredentials:
    base_url: str
    api_token: str
    verify_ssl: bool = True
    timeout_seconds: int = 30

    def __repr__(self) -> str:
        return (
            f"OmniCredentials(base_url={self.base_url!r}, api_token='***', "
            f"verify_ssl={self.verify_ssl}, timeout_seconds={self.timeout_seconds})"
        )


class OmniApiError(RuntimeError):
    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        retryable: bool = False,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable


class NonRetryableOmniApiError(OmniApiError):
    pass


class OmniForbiddenError(NonRetryableOmniApiError):
    """A 403 that survived one re-check: the token cannot read this path.

    Raised by `_get_json` on the second 403 for a request. `body` carries a
    truncated response body for the operator's log line. `permanent` is true
    when the body is Omni's own "no permission" message; otherwise the 403 may
    still be a burst refusal that a later attempt would not get.
    """

    def __init__(self, message: str, body: str = "", permanent: bool = False):
        super().__init__(message, status_code=403, retryable=False)
        self.body = body
        self.permanent = permanent


# Per-run tallies of silently-swallowed errors, grouped by blast radius.
# One model-YAML failure loses that whole model's topics; one topic-detail
# failure loses one topic's enrichment; one document-detail failure loses one
# doc's tile-topic edges. Emitting these blended into one pooled ratio hides
# whichever is dominating, so each category is counted separately.
# `model_yaml_forbidden` is a model the token cannot read at all (confirmed
# 403, not a burst). It is tallied apart from `model_yaml` because it is not a
# crawl defect, so it must not push the run over the abort threshold — and it
# is the operator's to fix (token scope), not a retry's.
_FAILURE_CATEGORIES = (
    "model_yaml",
    "model_yaml_forbidden",
    "override_probe",
    "topic_detail",
    "document_detail",
    # Split out from `document_detail` so a 404 — Omni listed the doc in
    # /v1/documents but the detail endpoint can't find it, usually a
    # soft-deleted doc still in the listing cache — does NOT count toward
    # the degrade threshold. Expected rate observed in the field: ~13%.
    # Transient 5xx / network still goes to `document_detail` and degrades.
    "document_detail_not_found",
)

# Per-run stats that are not failures. Surfaced on the progress line next to
# the failures so a run's request budget is legible.
#   topic_detail_404_keys_cached  distinct (owning model, topic) keys the topic
#                                 API 404'd on, now memoized (keys, not the
#                                 number of requests saved)
#   topic_detail_probe_b_skipped  per-model topic probes not issued because
#                                 they provably could not help
#   topic_unresolved_views        distinct (owner, topic, unresolved views)
#                                 that fell back to the topic API
_STATS_CATEGORIES = (
    "topic_detail_404_keys_cached",
    "topic_detail_probe_b_skipped",
    "topic_unresolved_views",
    # distinct view names withheld because two .view files with different
    # bodies claimed them (see `_views_from_payload`)
    "ambiguous_view_names",
    # yaml.safe_load calls skipped because an identical byte-for-byte file
    # was already parsed this run. On a tenant where every workbook carries
    # byte-identical copies of its shared model's .topic / .view files
    # (measured: 390,313 topic parses across 6,163 models, one full CPU core
    # for 7h20m) this is the parse-hot path.
    "yaml_parse_cache_hits",
    # Topic records the model pass returned, inherited copies included, and
    # how many of those copies were dropped as unable to change the output
    # (see `app.topic_collector`).
    "topic_records",
    "topic_copies_dropped",
    # Views a query view names that are not in the model's YAML.
    "query_view_sources_unresolved",
    # Views a topic-less dashboard tile queries that are not in its model's
    # YAML (e.g. defined only in the document's unsaved workbook state).
    "tile_views_unresolved",
)

# If more than this fraction of model-YAML fetches fail, abort after the
# model pass — before we spend three hours on a run whose topic side will
# be inconsistent anyway. Checked in fetch_snapshot right after the model
# pass, so a failing attempt stops before the long document pass.
_MODEL_YAML_FAILURE_ABORT_THRESHOLD = 0.20
# Above this share of failed document-detail fetches, document_model_ids is
# too incomplete to safely delete workbooks, so the aggressive filter is
# degraded for the run. Below it, the odd transient failure is tolerated.
_DOCUMENT_DETAIL_DEGRADE_THRESHOLD = 0.02

# Publish deletes what a run does not return, so a fetch that failed for a
# reason that may clear (a 5xx, a timeout, a burst 403) and was swallowed
# becomes a deleted asset on the next run. Failures that will repeat (a 404, a
# permanent 403, an unparseable payload) are tolerated: re-fetching cannot
# change them. These categories are judged against `max_transient_failure_rate`.
TRANSIENT_FAILURE_RATE = 0.02
# Listings get a longer 429 ladder than per-object fetches. A failed model or
# document fetch is tallied and fetched again on resume, but a failed listing
# fails the whole attempt: one did, 2.5 minutes in, after 1+2+4s of backoff
# against Omni's per-minute limit. 1+2+4+8+16+30+30s spans more than a minute.
_LISTING_RATE_LIMIT_RETRIES = 7
_RATE_LIMIT_BACKOFF_CAP_SECONDS = 30
_TRANSIENT_CATEGORIES = ("model_yaml", "override_probe", "topic_detail", "document_detail")
# Where a rate is tolerated at all, at least this many failures in a category
# are. Documents are few (513 on one org), so a short burst of rate limiting
# put them over 2% (17 failures, 3.3%) and failed an otherwise complete last
# attempt. A missed document is published again on the next run.
_TRANSIENT_FLOOR = {"document_detail": 25}


# `${view}` or `${view.field}` in a tile's hand-written SQL.
_SQL_VIEW_REF = re.compile(r"\$\{\s*([A-Za-z0-9_]+)\s*[.}]")


def _resolve_view(
    views: dict[str, Any], aliases: dict[str, str], name: str | None
) -> dict[str, Any] | None:
    """Resolve a topic's view reference against the parsed `.view` files.

    Topic YAML may name a view by its bare name, by its schema-namespaced
    internal name (`<schema>__<view>`), or by a relationship alias. Case can
    differ from the file path, which is upper-cased. Try each in turn.
    """
    if not name:
        return None
    for candidate in (name, name.lower()):
        view = views.get(candidate)
        if isinstance(view, dict):
            return view
    for candidate in (name, name.lower()):
        target = aliases.get(candidate)
        if not target:
            continue
        for resolved in (target, target.lower()):
            view = views.get(resolved)
            if isinstance(view, dict):
                return view
    return None


class ClientClass:
    def __init__(
        self,
        credentials: dict[str, Any] | None = None,
        rpm: int = OMNI_DEFAULT_RPM,
    ):
        self._credentials: OmniCredentials | None = None
        self._http_client: httpx.Client | None = None
        # Placeholder until load_credentials resolves the host and swaps in the
        # shared per-host limiter. Used only for the pre-load state.
        self._rate_limiter = _RateLimiter(rpm)
        # Set by fetch_snapshot; lets a Temporal cancellation drain the thread
        # pool instead of the pool outliving the activity (see handler).
        self._abort: threading.Event | None = None
        # Per-run failure tallies. Reset at fetch_snapshot start.
        self._failures: dict[str, int] = {k: 0 for k in _FAILURE_CATEGORIES}
        self._transient: dict[str, int] = {k: 0 for k in _TRANSIENT_CATEGORIES}
        # Topic detail is a property of the OWNING model, not of each workbook
        # that inherits it, so it is fetched once per (owning model, topic) and
        # reused. Without this, every workbook re-fetches the same shared topic:
        # one live run issued 25,831 topic-detail requests that resolved to 93
        # distinct topics. Reset at fetch_snapshot start.
        self._topic_detail_cache: dict[tuple[str, str], dict[str, Any]] = {}
        self._topic_detail_cache_lock = threading.Lock()
        # (model, topic) keys the topic API answered 404 for. A 404 is Omni
        # saying it cannot compile that topic — it does not change on retry,
        # so `_fetch_topic_detail_cached` memoizes `{}` for these (and ONLY
        # these; a transient failure is still re-attempted).
        self._topic_detail_not_found: set[tuple[str, str]] = set()
        # SHARED model id -> {topic stem: sha1 of its `.topic` file content},
        # recorded from each SHARED model's combined YAML as it is fetched (or
        # fetched lazily once if an inheriting model needs it first). Lets an
        # inheriting model prove its copy of a topic is byte-identical to the
        # owner's, so a topic the owner's API already 404'd on is not probed a
        # second time per inheriting model. Reset at fetch_snapshot start.
        self._shared_topic_hashes: dict[str, dict[str, str]] = {}
        self._shared_topic_hashes_lock = threading.Lock()
        # One lock per SHARED model, held across its YAML fetch, so the lazy
        # path and the owner's own pass can never both have it in flight.
        self._shared_yaml_locks: dict[str, threading.Lock] = {}
        # Combined YAML fetched by the lazy path above, handed to that model's
        # own `_fetch_topics_for_model` so the owner costs one request, not two.
        self._prefetched_yaml: dict[str, dict[str, Any]] = {}
        self._stats: dict[str, int] = {k: 0 for k in _STATS_CATEGORIES}
        # (owner, topic, unresolved view names) already warned about this run.
        self._unresolved_views_logged: set[tuple[Any, ...]] = set()
        # View names already reported as ambiguous this run.
        self._ambiguous_views_logged: set[str] = set()
        # Model ids whose YAML the token cannot read (confirmed 403).
        self._forbidden_model_ids: list[str] = []
        # (modelKind, connectionId) of each forbidden model, for the end-of-pass
        # summary that tells an operator which part of the org the token misses.
        self._forbidden_model_scopes: list[tuple[str, str]] = []
        # How many of those 403s carried Omni's own "no permission" message.
        self._forbidden_permanent = 0
        # sha1(file content) -> parsed yaml. On tenants where workbooks carry
        # byte-identical copies of their shared model's .topic / .view files,
        # yaml.safe_load dominated the model pass (one measured run: 390k
        # topics parsed across 6,163 models in 7h20m, one full CPU core).
        # Same bytes always parse to the same object, so a hash key is safe.
        # None means "parse failed" (yaml.YAMLError) — memoized so we don't
        # re-raise and swallow repeatedly on identical junk.
        self._yaml_parse_cache: dict[str, Any] = {}
        self._yaml_parse_cache_lock = threading.Lock()
        # {model id: view names} that topic-less dashboard tiles read, filled
        # after the document pass and resolved during the model pass.
        self._tile_views_wanted: dict[str, set[str]] = {}
        # The failures the model being crawled on this thread has caused, so
        # each finished model can be reported with its own share of the run's
        # tallies (see `_crawl_model`). Unset outside the model pass.
        self._model_tally = threading.local()
        if credentials:
            self.load_credentials(credentials)

    def _parse_yaml_cached(self, file_content: Any) -> Any:
        """yaml.safe_load, memoized on sha1(file_content) per run.

        Returns the parsed value, or None on a YAML parse error (same
        shape as the pre-cache code's `continue`-on-YAMLError). Non-string
        / non-bytes input bypasses the cache and goes straight through.
        """
        if not isinstance(file_content, (str, bytes)):
            try:
                return yaml.safe_load(file_content)
            except yaml.YAMLError:
                return None
        payload_bytes = (
            file_content.encode("utf-8")
            if isinstance(file_content, str)
            else file_content
        )
        key = hashlib.sha1(payload_bytes).hexdigest()
        with self._yaml_parse_cache_lock:
            if key in self._yaml_parse_cache:
                self._stats["yaml_parse_cache_hits"] = (
                    self._stats.get("yaml_parse_cache_hits", 0) + 1
                )
                return self._yaml_parse_cache[key]
        try:
            parsed = yaml.safe_load(file_content)
        except yaml.YAMLError:
            parsed = None
        with self._yaml_parse_cache_lock:
            self._yaml_parse_cache[key] = parsed
        return parsed

    def _swallow(
        self, category: str, context: str, exc: BaseException, *, final: bool = False
    ) -> None:
        """Record + log a silently-caught error so it isn't invisible.

        The bare `except Exception: return {}` pattern was correct in intent
        (one bad topic shouldn't fail the crawl) but wrong in execution:
        with no counter and no log, the 29-minute run that lost 88% of its
        topics still reported success. Callers still swallow; this method
        just makes the swallow observable.
        """
        self._failures[category] = self._failures.get(category, 0) + 1
        self._tally_for_model(category)
        # Only a failure another attempt could fix makes the model's crawl
        # incomplete. A non-retryable Omni answer (a 404 for a topic Omni
        # cannot compile, a 400, a permanent 403) and a payload that failed
        # to parse would fail the same way again, so re-crawling the model
        # on every attempt would only spend the time resume saves.
        repeats = final or (
            isinstance(exc, NonRetryableOmniApiError)
            and not (isinstance(exc, OmniForbiddenError) and not exc.permanent)
        )
        if not repeats:
            self._mark_model_incomplete()
            if category in self._transient:
                self._transient[category] += 1
        logger.warning("omni fetch failure (%s) %s: %r", category, context, exc)

    def _check_transient_failures(
        self, max_rate: float, totals: Mapping[str, int]
    ) -> None:
        """Fail the crawl when too many fetches failed for a reason a retry
        could fix. The caller's retry resumes from the checkpoint, so only the
        incomplete models are fetched again."""
        for category, total in totals.items():
            failed = self._transient.get(category, 0)
            if not failed:
                continue
            allowed = max_rate * max(total, 1)
            if max_rate > 0:
                # A floor only where some failures are tolerated: an attempt
                # with a retry still to come tolerates none.
                allowed = max(allowed, _TRANSIENT_FLOOR.get(category, 0))
            if failed > allowed:
                raise OmniApiError(
                    f"{category} fetch failed transiently for {failed}/{total} "
                    f"({failed / max(total, 1):.1%}; {int(allowed)} tolerated). "
                    f"Failing the attempt rather than publishing a crawl that "
                    f"would delete the assets behind them.",
                    retryable=True,
                )

    def _tally_for_model(self, category: str) -> None:
        counts = getattr(self._model_tally, "failures", None)
        if counts is not None:
            counts[category] = counts.get(category, 0) + 1

    def _mark_model_incomplete(self) -> None:
        """Note that the model being crawled on this thread lost something a
        later attempt could still fetch, so a resume must crawl it again."""
        if getattr(self._model_tally, "failures", None) is not None:
            self._model_tally.complete = False

    def _crawl_model(self, model: dict[str, Any]) -> dict[str, Any]:
        """Crawl one model and report it with the failures it caused.

        The report is what a checkpoint saves and a resumed attempt replays
        (see `fetch_snapshot`'s `resume`), so it must carry exactly this
        model's share of the run's tallies. A pool thread runs one model at a
        time, so thread-local counts are this model's alone.
        """
        self._model_tally.failures = {}
        self._model_tally.forbidden = None
        self._model_tally.complete = True
        self._model_tally.tile_views = {}
        try:
            topics = self._fetch_topics_for_model(model)
            return {
                "model_id": str(model.get("id") or ""),
                "topics": topics,
                # What the views topic-less tiles read on this model resolve
                # to, so a resumed attempt replays them with the topics.
                "tile_views": self._model_tally.tile_views,
                "failures": dict(self._model_tally.failures),
                "forbidden": self._model_tally.forbidden,
                # Only a complete model is restored on resume: one that lost
                # data to a failure a retry could fix is crawled again.
                "complete": self._model_tally.complete,
            }
        finally:
            self._model_tally.failures = None
            self._model_tally.forbidden = None
            self._model_tally.complete = True
            self._model_tally.tile_views = None

    def _replay_finished_model(self, report: Mapping[str, Any]) -> Iterator[dict[str, Any]]:
        """Restore a model finished by an earlier attempt: its tallies, its
        forbidden-model entry, and its topics."""
        for category, count in (report.get("failures") or {}).items():
            self._failures[category] = self._failures.get(category, 0) + int(count)
        forbidden = report.get("forbidden")
        if forbidden:
            # Only complete reports are replayed, so this 403 was permanent.
            self._forbidden_permanent += 1
            self._forbidden_model_ids.append(str(report["model_id"]))
            self._forbidden_model_scopes.append((str(forbidden[0]), str(forbidden[1])))
        return topic_records(report)

    def load_credentials(self, credentials: dict[str, Any]) -> None:
        # Accept both credential shapes:
        # - Wire shape (Atlan UI → Heracles → /workflows/v1/auth): host, password, authType
        # - Semantic shape (this app's own UI form, activities path): omni_base_url, omni_api_token
        base_url = str(
            credentials.get("omni_base_url")
            or credentials.get("host")
            or ""
        ).strip().rstrip("/")
        token = str(
            credentials.get("omni_api_token")
            or credentials.get("password")
            or ""
        ).strip()
        if not base_url or not token:
            raise ValueError(
                "Credentials must include a base URL (omni_base_url or host) "
                "and an API token (omni_api_token or password)."
            )
        if not (base_url.startswith("https://") or base_url.startswith("http://")):
            raise ValueError(
                "omni_base_url must include protocol, for example "
                "'https://your-org.omniapp.co/api'."
            )

        verify_ssl = _verify_ssl_from(credentials.get("verify_ssl"))
        raw_timeout = credentials.get("timeout_seconds")
        timeout_seconds = (
            30 if raw_timeout in (None, "", "null", "None") else int(raw_timeout)
        )

        # Swap in the process-wide per-host limiter now that the base URL is
        # known. All concurrent activities against the same tenant share one
        # gate — otherwise five 60 rpm limiters is 300 rpm at Omni's door.
        rpm_raw = credentials.get("rate_limit_rpm")
        effective_rpm = int(rpm_raw) if rpm_raw not in (None, "", 0) else OMNI_DEFAULT_RPM
        self._rate_limiter = _get_host_rate_limiter(base_url, effective_rpm)
        self._credentials = OmniCredentials(
            base_url=base_url,
            api_token=token,
            verify_ssl=verify_ssl,
            timeout_seconds=timeout_seconds,
        )

        self.close()
        self._http_client = httpx.Client(
            base_url=base_url,
            timeout=timeout_seconds,
            verify=verify_ssl,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
        )

    def close(self) -> None:
        if self._http_client:
            self._http_client.close()
            self._http_client = None

    def _client(self) -> httpx.Client:
        if not self._http_client:
            raise OmniApiError("Omni client is not initialized. Call load_credentials first.")
        return self._http_client

    def _get_json(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        rate_limit_retries: int = 3,
    ) -> dict[str, Any]:
        max_rate_limit_retries = rate_limit_retries
        max_server_error_retries = 2

        # `attempt` counts backoff retries (rate limit / 5xx / network). The
        # single forbidden re-check below does not consume one, so a 403 that
        # turns out to be a burst still gets the full backoff ladder.
        attempt = 0
        forbidden_rechecked = False
        while True:
            # Single choke point for cooperative cancellation: once the activity
            # is cancelled no queued worker issues another customer API call.
            if self._abort is not None and self._abort.is_set():
                raise OmniApiError(
                    f"GET {path} aborted: extraction was cancelled.",
                    retryable=True,
                )
            self._rate_limiter.acquire()
            try:
                response = self._client().get(path, params=params or {})
            except httpx.HTTPError as exc:
                if attempt < max_server_error_retries:
                    delay = (2**attempt) + random.uniform(0.0, 0.25)
                    time.sleep(delay)
                    attempt += 1
                    continue
                raise OmniApiError(
                    f"GET {path} failed due to network error: {exc}",
                    retryable=True,
                ) from exc

            status = response.status_code
            if 300 <= status < 400:
                # A 3xx from Omni's API almost always means the base URL is
                # wrong (typically missing the `/api` suffix — the marketing
                # site 302s to docs). Fail loud with the target URL so the
                # operator gets a useful message rather than a JSONDecodeError.
                location = response.headers.get("location") or "(no Location header)"
                raise NonRetryableOmniApiError(
                    f"GET {path} redirected ({status} -> {location}). Check "
                    f"omni_base_url — Omni's REST API lives under `/api`.",
                    status_code=status,
                    retryable=False,
                )
            if status < 400:
                data = response.json()
                if not isinstance(data, dict):
                    raise NonRetryableOmniApiError(
                        f"GET {path} returned non-object response.",
                        status_code=status,
                        retryable=False,
                    )
                return data

            # Omni answers a rapid burst with 403 "Invalid bearer token", not
            # 429. But a 403 on a model the token cannot read never clears.
            # Two code paths now, keyed on the body:
            #   - "You do not have permission" / other known-permanent markers
            #     -> skip the recheck, raise OmniForbiddenError immediately.
            #     That is per-model permissions, which no retry fixes. One run
            #     burned ~3.1h re-checking 2,800 of these.
            #   - anything else (incl. "Invalid bearer token") -> one recheck
            #     after 5-7s, exactly as before, so a genuine burst still
            #     recovers.
            # The run-level judgement (every model forbidden) is made once,
            # after the model pass, in `fetch_snapshot`.
            if status == 403:
                body = (response.text or "")[:_FORBIDDEN_BODY_SNIPPET_CHARS]
                body_lower = body.lower()
                is_permanent = any(
                    marker in body_lower
                    for marker in _FORBIDDEN_PERMANENT_BODY_MARKERS
                )
                if is_permanent:
                    raise OmniForbiddenError(
                        f"GET {path} forbidden (403). body={body!r}",
                        body=body,
                        permanent=True,
                    )
                if not forbidden_rechecked:
                    forbidden_rechecked = True
                    delay = _FORBIDDEN_RECHECK_SECONDS + random.uniform(
                        0.0, _FORBIDDEN_RECHECK_JITTER_SECONDS
                    )
                    logger.info(
                        "Omni 403 for %s (body not a known-permanent marker); re-checking "
                        "once in %.1fs before treating it as forbidden.",
                        path,
                        delay
                    )
                    time.sleep(delay)
                    continue
                raise OmniForbiddenError(
                    f"GET {path} forbidden (403) again on re-check. body={body!r}",
                    body=body,
                )

            if status == 429:
                # A 429 (or a 5xx below) after a 403 re-check means the host
                # is genuinely struggling; give a later 403 a fresh re-check.
                forbidden_rechecked = False
                if attempt < max_rate_limit_retries:
                    # Honor Retry-After if Omni sends it; else fall back to
                    # jittered exponential backoff.
                    retry_after = response.headers.get("Retry-After")
                    backoff = min(2**attempt, _RATE_LIMIT_BACKOFF_CAP_SECONDS)
                    try:
                        delay = float(retry_after) if retry_after else (
                            backoff + random.uniform(0.0, 0.5)
                        )
                    except ValueError:
                        delay = backoff + random.uniform(0.0, 0.5)
                    logger.warning(
                        "Omni rate limit hit for %s. Retrying in %.2fs (attempt %s/%s, "
                        "retry_after=%r).",
                        path,
                        delay,
                        attempt + 1,
                        max_rate_limit_retries,
                        retry_after
                    )
                    time.sleep(delay)
                    attempt += 1
                    continue
                raise OmniApiError(
                    f"GET {path} rate-limited after retries: {status}",
                    status_code=status,
                    retryable=True,
                )

            if 500 <= status < 600:
                forbidden_rechecked = False
                if attempt < max_server_error_retries:
                    delay = (2**attempt) + random.uniform(0.0, 0.25)
                    time.sleep(delay)
                    attempt += 1
                    continue
                raise OmniApiError(
                    f"GET {path} failed after server retries: {status}",
                    status_code=status,
                    retryable=True,
                )

            raise NonRetryableOmniApiError(
                f"GET {path} failed: {status}",
                status_code=status,
                retryable=False,
            )

    def list_connections(self) -> list[dict[str, Any]]:
        data = self._get_json(
            "/v1/connections", rate_limit_retries=_LISTING_RATE_LIMIT_RETRIES
        )
        return data.get("connections", []) or []

    def list_models(
        self,
        page_size: int = 50,
        cursor: str | None = None,
        model_kind: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"pageSize": page_size}
        if cursor:
            params["cursor"] = cursor
        # Omni filters server-side on `modelKind` (note: `kind` is rejected with
        # "Unrecognized key"). Left unset the listing returns every kind, which
        # is the default so a new model kind can never be silently dropped.
        if model_kind:
            params["modelKind"] = model_kind
        return self._get_json(
            "/v1/models", params=params, rate_limit_retries=_LISTING_RATE_LIMIT_RETRIES
        )

    def list_folders(self, page_size: int = 50, cursor: str | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {"pageSize": page_size, "include": "labels,_count"}
        if cursor:
            params["cursor"] = cursor
        return self._get_json(
            "/v1/folders", params=params, rate_limit_retries=_LISTING_RATE_LIMIT_RETRIES
        )

    def list_documents(self, page_size: int = 50, cursor: str | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {"pageSize": page_size, "include": "labels,_count"}
        if cursor:
            params["cursor"] = cursor
        return self._get_json(
            "/v1/documents", params=params, rate_limit_retries=_LISTING_RATE_LIMIT_RETRIES
        )

    def get_model_yaml(self, model_id: str, mode: str = "combined") -> dict[str, Any]:
        return self._get_json(f"/v1/models/{model_id}/yaml", params={"mode": mode})

    def get_document(self, identifier: str) -> dict[str, Any]:
        return self._get_json(f"/v1/documents/{identifier}")

    def get_topic(self, model_id: str, topic_name: str) -> dict[str, Any]:
        return self._get_json(f"/v1/models/{model_id}/topic/{topic_name}")

    @staticmethod
    def _paginate(response: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
        records = response.get("records", []) or []
        page_info = response.get("pageInfo", {}) or {}
        has_next = bool(page_info.get("hasNextPage"))
        next_cursor = page_info.get("nextCursor")
        return records, (next_cursor if has_next else None)

    def _collect_paginated(
        self,
        list_fn,
        page_size: int,
        max_pages: int | None,
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        cursor: str | None = None
        page = 0
        # Omni's pageSize cap is per-endpoint, not global: /v1/documents and
        # /v1/models document a max of 100, but /v1/folders documents none — 100
        # works today, so the ceiling there is whatever the implementation
        # currently allows (confirmed by Omni, 2026-08-19, who suggested this
        # guard). On a 400 from a listing call, halve pageSize and retry rather
        # than failing the whole run at the top.
        effective_page_size = page_size
        while True:
            try:
                response = list_fn(page_size=effective_page_size, cursor=cursor)
            except NonRetryableOmniApiError as exc:
                if exc.status_code != 400 or effective_page_size <= 1:
                    raise
                effective_page_size = max(1, effective_page_size // 2)
                # conformance: ignore[L004] an expected 400 handled by halving the page; the message carries the cause
                logger.warning(
                    "Listing call rejected pageSize; halving to %s and retrying (%s).",
                    effective_page_size,
                    exc
                )
                continue
            records, cursor = self._paginate(response)
            rows.extend(records)
            page += 1
            if not cursor:
                break
            if max_pages is not None and page >= max_pages:
                break
        return rows

    def _walk_to_shared_owner(self, model_id: str) -> str:
        """Climb baseModelId until we hit a SHARED ancestor.

        Real Omni inheritance is deeper than one hop: schema -> shared ->
        extension/branch -> workbook. v0.3.0 canonicalized one level up, so an
        inherited topic still emitted a copy for every intermediate layer.
        On the customer's tenant this produced ~493 copies of the same topic.

        Also handles the SHARED_EXTENSION / BRANCH case: those kinds are not
        representable as OmniV01Model, so climbing past them lands on the
        SHARED ancestor that IS representable.

        Falls back to `model_id` if the chain doesn't reach a SHARED (chain
        broken, or terminates in a non-SHARED). The referential-closure gate
        will flag any dangling relationship this creates.
        """
        lookup = getattr(self, "_model_lookup", None) or {}
        seen: set[str] = set()
        current = model_id
        while current and current not in seen:
            seen.add(current)
            model = lookup.get(current)
            if not model:
                break
            if str(model.get("modelKind") or "").upper() == "SHARED":
                return current
            base = model.get("baseModelId")
            if not base:
                break
            current = base
        return model_id

    def _overridden_topic_names(self, model_id: str) -> set[str] | None:
        """Return the set of topic names that a workbook REDEFINES in its own layer.

        Uses mode=extension (the workbook's own YAML layer, not the merged combined
        view) so we can tell inherited topics from actually-overridden ones. Both
        plain filenames (order_analytics.topic) and refinement-prefixed ones
        (+order_analytics.topic) are normalised to the bare stem.

        Returns None on any error so callers can treat a failed fetch as
        "don't canonicalize" (fail-safe).
        """
        try:
            payload = self.get_model_yaml(model_id, mode="extension")
            files = payload.get("files", {}) or {}
            return {
                f.removesuffix(".topic").split("/")[-1].lstrip("+")
                for f in files
                if f.endswith(".topic")
            }
        except Exception as exc:
            self._swallow("override_probe", f"model_id={model_id}", exc)
            return None

    def _fetch_topics_for_model(self, model: dict[str, Any]) -> list[dict[str, Any]]:
        """Fetch and parse topics from a single model's YAML, enriched via the topic API.

        The model YAML is the source for enumerating topic names (no list endpoint
        exists). For each topic, we additionally call the topic detail API to pull
        source-table/schema/catalog, joined views, and dimension/measure names.
        If the topic detail call fails, we still emit the basic topic from YAML.

        For WORKBOOK models: topics that the workbook merely inherits from its
        base shared model are stamped with owningModelId=baseModelId so the
        transformer can collapse them to the shared-model's canonical QN. Topics
        the workbook actually redefines keep owningModelId=model_id (their own).
        """
        model_id = model.get("id")
        if not model_id:
            return []
        kind = str(model.get("modelKind") or "").upper()
        if kind == "SHARED":
            # Single-flight with the lazy path in `_shared_topic_hashes_for`:
            # under this model's own lock, either an inheriting model already
            # pulled the YAML (take it), or fetch it here — never both.
            with self._shared_yaml_lock_for(str(model_id)):
                with self._shared_topic_hashes_lock:
                    payload = self._prefetched_yaml.pop(model_id, None)
                if payload is None:
                    payload = self._fetch_model_yaml_or_swallow(model_id)
                    self._record_shared_topic_hashes(
                        str(model_id), (payload or {}).get("files", {}) or {}
                    )
        else:
            payload = self._fetch_model_yaml_or_swallow(model_id)
        if payload is None:
            return []

        base_model_id = model.get("baseModelId")
        is_workbook = kind == "WORKBOOK" and bool(base_model_id)
        # The override probe is genuinely workbook-only: `mode=extension` is a
        # workbook concept. Climbing to the SHARED owner is NOT — SHARED_EXTENSION
        # and BRANCH are equally unrepresentable as OmniV01Model (see
        # `_walk_to_shared_owner`, whose docstring says it handles them), so their
        # inherited topics must be attributed to the SHARED ancestor too. Gating
        # the climb on WORKBOOK meant those kinds silently owned their inherited
        # topics: on one measured crawl only 148 of 1,850 models (8%) ever
        # reached the walk.
        inherits_topics = bool(base_model_id) and kind != "SHARED"
        overridden = self._overridden_topic_names(model_id) if is_workbook else None

        topics: list[dict[str, Any]] = []
        files = payload.get("files", {}) or {}
        # The combined-mode payload already contains this model's `.view` files
        # alongside its `.topic` files, so every field the transformer consumes
        # can be derived locally instead of costing one HTTP call per topic.
        ambiguous_views: dict[str, set[str]] = {}
        views = self._views_from_payload(
            files, parse=self._parse_yaml_cached, ambiguous=ambiguous_views
        )
        self._note_ambiguous_views(ambiguous_views, model_id)
        # Aliases ride in the same payload, so resolve them locally rather than
        # falling back to the topic API for every aliased join.
        view_aliases = self._view_aliases_from_payload(files, parse=self._parse_yaml_cached)
        self._resolve_tile_views(model_id, views, view_aliases)
        for file_name, file_content in files.items():
            if not file_name.endswith(".topic"):
                continue
            parsed = self._parse_yaml_cached(file_content)
            if parsed is None:
                continue
            if not isinstance(parsed, dict):
                parsed = {}
            # Omni topic YAML has no "name" field; derive it from the filename stem.
            # Filenames may include a group prefix (e.g. "COCO_DEMO/podcast_streaming.topic");
            # the topic API only accepts the bare stem without the directory prefix.
            stem = file_name.removesuffix(".topic").split("/")[-1]
            topic_name = parsed.get("name") or stem
            if not topic_name:
                continue

            # Determine canonical owning model. A workbook topic is either:
            #   - genuinely overridden (probe found `<name>.topic` or `+<name>.topic`
            #     in the extension YAML) -> owning is the workbook itself
            #   - inherited from the SHARED ancestor -> walk baseModelId until
            #     we hit that SHARED, so all N copies collapse to one QN
            # A failed extension probe (overridden is None) means "we don't know
            # which topics were overridden." Default to INHERITED (collapse) —
            # the alternative default (keep as workbook) fails toward duplication,
            # which is exactly the 170x bug we're fixing.
            genuinely_overridden = (
                is_workbook and overridden is not None and topic_name in overridden
            )
            if inherits_topics and not genuinely_overridden:
                owning_model_id = self._walk_to_shared_owner(model_id)
            else:
                owning_model_id = model_id

            topic = {
                "modelId": model_id,
                "owningModelId": owning_model_id,
                "name": topic_name,
                "label": parsed.get("label"),
                "baseViewName": parsed.get("base_view") or parsed.get("base_view_name"),
            }
            # Derive the enrichment fields from the `.view` files in hand. Only
            # if that is impossible for this topic (no `.view` files in the
            # payload, or a `joins` block we cannot read) do we spend a request
            # on the topic-detail endpoint — so no consumed field is ever
            # silently dropped.
            detail = (
                self._topic_detail_from_views(
                    parsed,
                    topic["baseViewName"],
                    views,
                    view_aliases,
                    context=(
                        f"owning_model_id={owning_model_id} model_id={model_id} "
                        f"topic={topic_name}"
                    ),
                    dedupe_key=(owning_model_id, topic_name),
                )
                if views
                else None
            )
            if detail is None:
                # `owning_model_id` — not `model_id`. When a workbook genuinely
                # overrides the topic these are equal (see above), so overrides
                # still fetch their own copy; when it merely inherits, every
                # inheriting workbook shares one fetch.
                detail = self._fetch_topic_detail_cached(owning_model_id, topic_name)
                # ...but the walk deliberately climbs PAST SHARED_EXTENSION and
                # BRANCH layers, so the ancestor may not own this topic at all
                # (a BRANCH-defined topic, or an override probe that failed and
                # defaulted to "inherited"). That 404s, and the swallow would
                # turn it into {} — silently dropping source lineage and
                # dimension/measure names with the run still reporting success.
                # Retry against the model itself; costs a request only on miss.
                #
                # Unless the miss provably cannot help: when the owner's API
                # answered a confirmed 404 for this topic AND this model's
                # `.topic` file is byte-identical to the owner's, the model is
                # asking Omni to compile the same broken definition — it 404s
                # too. One measured crawl spent ~65% of its budget on exactly
                # that pair of 404s, once per inheriting model. A file the owner
                # lacks, or one whose content differs (BRANCH / extension-
                # defined), still gets the retry.
                if not detail and owning_model_id != model_id:
                    if self._probe_b_cannot_help(
                        owning_model_id, topic_name, stem, file_content
                    ):
                        self._stats["topic_detail_probe_b_skipped"] += 1
                    else:
                        detail = self._fetch_topic_detail_cached(model_id, topic_name)
            topic.update(detail)
            topics.append(topic)
        return topics

    def _resolve_tile_views(
        self,
        model_id: Any,
        views: dict[str, dict[str, Any]],
        aliases: dict[str, str],
    ) -> None:
        """Resolve the views topic-less tiles read on this model.

        Each becomes `{"viewSources": [...]}` like a topic's, plus
        `"usesUpload": True` when it is, or is built on, an upload. A view the
        YAML does not define is counted and left out, so its tile gets no
        lineage rather than a guessed one.
        """
        wanted = self._tile_views_wanted.get(str(model_id))
        tally = getattr(self._model_tally, "tile_views", None)
        if not wanted or tally is None:
            return
        for name in sorted(wanted):
            view = _resolve_view(views, aliases, name)
            if not isinstance(view, dict):
                self._stats["tile_views_unresolved"] += 1
                logger.warning(
                    "dashboard tile view %r is not defined in model %s's YAML; "
                    "its tiles get no warehouse lineage.",
                    name,
                    model_id,
                )
                continue
            uploads: list[str] = []
            sources = self._tables_behind_view(name, view, views, aliases, uploads=uploads)
            entry: dict[str, Any] = {
                "viewSources": [
                    {
                        "viewName": source_name,
                        "tableName": source["table_name"],
                        "schema": source.get("schema"),
                        "catalog": source.get("catalog"),
                    }
                    for source_name, source in sources
                ]
            }
            if uploads:
                entry["usesUpload"] = True
            tally[name] = entry

    @staticmethod
    def _topic_file_hashes(files: dict[str, Any]) -> dict[str, str]:
        """{topic stem: sha1(content)} for every `.topic` file in a YAML payload."""
        hashes: dict[str, str] = {}
        for file_name, file_content in files.items():
            if not file_name.endswith(".topic"):
                continue
            stem = file_name.removesuffix(".topic").split("/")[-1]
            hashes[stem] = hashlib.sha1(str(file_content).encode("utf-8")).hexdigest()
        return hashes

    def _fetch_model_yaml_or_swallow(self, model_id: str) -> dict[str, Any] | None:
        """Combined YAML for a model, or None with the failure tallied.

        A forbidden model (403 that survived its re-check) is not a crawl
        defect and not retryable, so it is tallied as `model_yaml_forbidden`,
        apart from `model_yaml` (which feeds the 20% abort threshold), and
        logged once with the body so the operator can see what Omni said.
        Whether the run as a whole has too many is judged in fetch_snapshot.
        """
        try:
            return self.get_model_yaml(model_id, mode="combined")
        except OmniForbiddenError as exc:
            self._failures["model_yaml_forbidden"] += 1
            self._tally_for_model("model_yaml_forbidden")
            self._forbidden_model_ids.append(str(model_id))
            model = (getattr(self, "_model_lookup", None) or {}).get(str(model_id)) or {}
            kind = str(model.get("modelKind") or "UNKNOWN")
            connection_id = str(model.get("connectionId") or "UNKNOWN")
            self._forbidden_model_scopes.append((kind, connection_id))
            self._model_tally.forbidden = [kind, connection_id]
            if exc.permanent:
                self._forbidden_permanent += 1
            else:
                self._mark_model_incomplete()
            # conformance: ignore[L004] an expected per-model 403; a traceback per model floods the log on orgs with thousands of them
            logger.warning(
                "omni model YAML forbidden (model_id=%s name=%r modelKind=%s "
                "connectionId=%s baseModelId=%s): skipping this model's topics. "
                "Not counted toward the model-YAML abort threshold. body=%r",
                model_id,
                model.get("name"),
                kind,
                connection_id,
                model.get("baseModelId"),
                exc.body,
            )
            return None
        except Exception as exc:
            self._swallow("model_yaml", f"model_id={model_id}", exc)
            return None

    def _shared_yaml_lock_for(self, model_id: str) -> threading.Lock:
        with self._shared_topic_hashes_lock:
            lock = self._shared_yaml_locks.get(model_id)
            if lock is None:
                lock = threading.Lock()
                self._shared_yaml_locks[model_id] = lock
            return lock

    def _record_shared_topic_hashes(self, model_id: str, files: dict[str, Any]) -> None:
        with self._shared_topic_hashes_lock:
            self._shared_topic_hashes.setdefault(model_id, self._topic_file_hashes(files))

    def _shared_topic_hashes_for(self, owner_id: str) -> dict[str, str] | None:
        """Topic-file hashes of a SHARED owner, fetching its YAML once if needed.

        The pool submits SHARED models first, so this is normally a cache hit.
        When an inheriting model gets ahead of its owner, the owner's combined
        YAML is fetched here — under the owner's single-flight lock, so the
        owner's own `_fetch_topics_for_model` can never have the same request
        in flight — and parked in `_prefetched_yaml` for that pass to consume.
        The owner therefore costs exactly one request whichever side wins.
        Returns None when the owner's YAML cannot be read (and memoizes that,
        so N inheriting models do not re-fetch a failing owner) — the caller
        then keeps the retry, because "unknown" must not be mistaken for "same".
        """
        with self._shared_topic_hashes_lock:
            known = self._shared_topic_hashes.get(owner_id)
        if known is not None:
            return known
        with self._shared_yaml_lock_for(owner_id):
            with self._shared_topic_hashes_lock:
                known = self._shared_topic_hashes.get(owner_id)
            if known is not None:
                return known  # the owner's own pass landed while we waited
            try:
                payload = self.get_model_yaml(owner_id, mode="combined")
            except Exception as exc:
                # conformance: ignore[L004] an expected fallback to the per-model probe; the message carries the cause
                logger.warning(
                    "omni owner YAML not readable for topic-hash comparison "
                    "(owner_model_id=%s): %r; keeping per-model probe.",
                    owner_id,
                    exc
                )
                self._record_shared_topic_hashes(owner_id, {})
                return None
            files = payload.get("files", {}) or {}
            with self._shared_topic_hashes_lock:
                self._shared_topic_hashes[owner_id] = self._topic_file_hashes(files)
                self._prefetched_yaml[owner_id] = payload
                return self._shared_topic_hashes[owner_id]

    def _probe_b_cannot_help(
        self, owning_model_id: str, topic_name: str, stem: str, file_content: Any
    ) -> bool:
        """True only when a per-model topic probe would provably 404 as well.

        Requires BOTH: the owner's probe was a confirmed 404 (not a transient
        failure), and this model's `.topic` file is byte-identical to the
        owner's. Anything short of that keeps the probe.
        """
        with self._topic_detail_cache_lock:
            owner_404 = (owning_model_id, topic_name) in self._topic_detail_not_found
        if not owner_404:
            return False
        owner_hashes = self._shared_topic_hashes_for(owning_model_id)
        if not owner_hashes or stem not in owner_hashes:
            return False
        own_hash = hashlib.sha1(str(file_content).encode("utf-8")).hexdigest()
        # Assumption: an identical `.topic` file compiles identically. An
        # extension layer could in principle add a `.view` the topic needs,
        # but local derivation from the model's own `.view` files is tried
        # first — the only way to reach this line is for THAT to have failed
        # too — so the definition is broken in the same way on both sides.
        return owner_hashes[stem] == own_hash

    @staticmethod
    def _view_aliases_from_payload(
        files: dict[str, Any],
        parse: Any = None,
    ) -> dict[str, str]:
        """Map a relationship alias -> the underlying view name.

        `joins` names the relationship's ALIAS where one is defined, not the
        view (confirmed by Omni, 2026-08-19). The alias is declared on the
        relationship as `join_from_view_as`, alongside the real view in
        `join_from_view`:

            - join_from_view: users
              join_from_view_as: buyers        # `joins` will say "buyers"
              join_from_view_as_label: Buyers
              join_to_view: user_facts
              join_type: always_left
              on_sql: ${users.id} = ${user_facts.id}
              relationship_type: one_to_one

        Relationship definitions ride along in the same combined-mode payload
        (the `.relationships` file), so aliases resolve locally with no extra
        request. Accepts either a bare list of relationship mappings or a dict
        wrapping one under a `relationships`-style key, and ignores anything it
        does not recognise — an unresolved alias simply falls through to the
        topic-detail fallback rather than dropping a table.
        """
        aliases: dict[str, str] = {}

        def _absorb(entry: Any) -> None:
            if not isinstance(entry, dict):
                return
            alias = entry.get("join_from_view_as")
            actual = entry.get("join_from_view")
            if alias and actual:
                aliases.setdefault(str(alias), str(actual))

        for file_name, file_content in files.items():
            if not file_name.endswith(".relationships"):
                continue
            if parse is None:
                try:
                    parsed = yaml.safe_load(file_content)
                except yaml.YAMLError:
                    continue
            else:
                parsed = parse(file_content)
            if parsed is None:
                parsed = {}
            if isinstance(parsed, list):
                for entry in parsed:
                    _absorb(entry)
            elif isinstance(parsed, dict):
                for value in parsed.values():
                    if isinstance(value, list):
                        for entry in value:
                            _absorb(entry)
                    else:
                        _absorb(value)
                _absorb(parsed)
        return aliases

    @staticmethod
    def _views_from_payload(
        files: dict[str, Any],
        parse: Any = None,
        ambiguous: dict[str, set[str]] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Parse the `.view` files carried in a combined-mode YAML payload.

        `parse` is an optional callable `(file_content) -> parsed-or-None`;
        when omitted the method parses with yaml.safe_load directly, so the
        existing static-call tests keep working. The instance-method path
        (`_fetch_topics_for_model`) threads in `self._parse_yaml_cached` so
        byte-identical copies of the same `.view` file across inheriting
        workbooks parse once.

        Registered under every form a topic may reference the view by, because
        the file key and the reference genuinely differ. Measured against a live
        Omni org:

        | file key                                             | topic reference                                  |
        |------------------------------------------------------|--------------------------------------------------|
        | `WIDE_WORLD_IMPORTERS.PROCESSED_GOLD/dim_customer.view` | `wide_world_importers_processed_gold__dim_customer` |
        | `DEMO/account.view`                                  | `demo__account`                                  |
        | `user_order_facts.query.view`                         | `user_order_facts`                               |

        So the reference is the full directory path lower-cased with `.` turned
        into `_`, then `__`, then the stem — and a `.query` (or any dotted)
        suffix on the stem is dropped. View bodies carry no `name` at all, so
        the file key is the only source.

        Registering only the bare stem is why local derivation missed on every
        schema-namespaced org and fell through to the per-topic API: one
        unresolvable name abandons the WHOLE topic, and `base_view` is a
        required topic parameter, so it fired on effectively every topic. One
        measured crawl fell back for 20,692 of 20,693 topics.

        A shorter form can be claimed by more than one file: the schema-only
        `analytics__orders` by both `PROD.ANALYTICS/orders.view` and
        `DEV.ANALYTICS/orders.view`, or the bare stem `orders` by any two
        directories. When the claimants' bodies differ, the form is withheld
        rather than given to whichever file came first. A topic that references
        it then falls through to the topic API, which is slower but resolves
        the right view; the first-come answer would have put the wrong
        catalog and schema on the topic and its lineage. The fully qualified
        forms stay unique and keep resolving locally. Identical bodies resolve
        to the same fields either way, so they are not withheld.

        `ambiguous`, when given, receives each withheld form and the files that
        claimed it.
        """
        views: dict[str, dict[str, Any]] = {}
        claimed_by: dict[str, str] = {}
        withheld: dict[str, set[str]] = {} if ambiguous is None else ambiguous

        def _register(key: Any, parsed: dict[str, Any], file_name: str) -> None:
            if not key:
                return
            text = str(key)
            for form in {text, text.lower()}:
                if form in withheld:
                    withheld[form].add(file_name)
                    continue
                existing = views.get(form)
                if existing is None:
                    views[form] = parsed
                    claimed_by[form] = file_name
                elif existing is not parsed and existing != parsed:
                    withheld[form] = {claimed_by.pop(form), file_name}
                    del views[form]

        for file_name, file_content in files.items():
            if not file_name.endswith(".view"):
                continue
            if parse is None:
                try:
                    parsed = yaml.safe_load(file_content)
                except yaml.YAMLError:
                    continue
            else:
                parsed = parse(file_content)
                if parsed is None:
                    continue
            if not isinstance(parsed, dict):
                continue

            path = file_name.removesuffix(".view")
            if "/" in path:
                directory, stem = path.rsplit("/", 1)
            else:
                directory, stem = "", path

            # "opportunity_facts.query" is referenced as "opportunity_facts"
            stems = {stem}
            if "." in stem:
                stems.add(stem.split(".", 1)[0])

            # "WIDE_WORLD_IMPORTERS.PROCESSED_GOLD" -> "wide_world_importers_processed_gold"
            prefixes = set()
            if directory:
                prefixes.add(directory.replace(".", "_"))
                # the trailing segment alone, for orgs that namespace by schema only
                prefixes.add(directory.rsplit(".", 1)[-1])

            _register(parsed.get("name"), parsed, file_name)
            for st in stems:
                _register(st, parsed, file_name)
                for pref in prefixes:
                    _register(f"{pref}__{st}", parsed, file_name)
        return views

    @staticmethod
    def _joined_view_names(parsed_topic: dict[str, Any]) -> list[str] | None:
        """View names a topic joins, read from the topic YAML's `joins` block.

        `joins` is a RECURSIVELY NESTED mapping: each view is nested under the
        view it joins through, and a leaf ends with an empty object. Confirmed
        by Omni, 2026-08-19:

            joins:
              inventory_items:            # included in the topic
                products:                 # joined to inventory_items
                  distribution_centers: {}  # joined to products
              users: {}                   # included in the topic

        All four of those views belong in the topic, so every key at every
        depth is collected — reading only the top level would silently emit
        partial source lineage (2 of the 4 above), which is worse than falling
        back to the topic-detail call.

        Returns [] when the topic declares no joins. Returns None when `joins`
        is present in a shape we do not recognise, which the caller treats as
        "cannot derive locally" and answers with the topic-detail call for that
        one topic rather than emitting incomplete lineage.

        Note: a topic may also redefine relationships scoped to itself. That
        changes how views join, not WHICH views are included, so it does not
        affect the view set this returns (and we model only table-level
        lineage, not join semantics).
        """
        if "joins" not in parsed_topic:
            return []
        joins = parsed_topic.get("joins")
        if joins in (None, {}, []):
            return []

        names: list[str] = []
        seen: set[str] = set()

        def _walk(node: Any) -> bool:
            """Collect view names depth-first. False = unrecognised shape."""
            if node in (None, {}, []):
                return True
            if isinstance(node, dict):
                for key, child in node.items():
                    if not key:
                        continue
                    name = str(key)
                    if name not in seen:
                        seen.add(name)
                        names.append(name)
                    if not _walk(child):
                        return False
                return True
            # A list of bare view names is accepted as a leaf-only shape.
            if isinstance(node, list) and all(isinstance(j, str) for j in node):
                for j in node:
                    if j and j not in seen:
                        seen.add(j)
                        names.append(j)
                return True
            return False

        if not _walk(joins):
            return None
        return names

    def _topic_detail_from_views(
        self,
        parsed_topic: dict[str, Any],
        base_view_name: str | None,
        views: dict[str, dict[str, Any]],
        view_aliases: dict[str, str] | None = None,
        context: str = "",
        dedupe_key: tuple[Any, ...] | None = None,
    ) -> dict[str, Any] | None:
        """Build `_fetch_topic_detail`'s exact output shape from local `.view` data.

        Returns None when the topic's joins cannot be read, OR when any view the
        topic references cannot be resolved from the payload — so the caller
        falls back to the HTTP call for that topic alone. When `context` is
        given (the caller's model/topic), the unresolved view names are logged
        at WARNING, because that fallback is the single most expensive thing a
        crawl does and the worker log previously never said which view caused it.
        With `dedupe_key` (owning model, topic) the warning is emitted once per
        (key, unresolved names) per run rather than once per inheriting model.

        The unresolvable-name case is not hypothetical: `joins` uses the
        RELATIONSHIP'S ALIAS where a relationship is aliased, not the underlying
        view name (confirmed by Omni, 2026-08-19). The alias mapping is declared
        somewhere we do not yet parse, so an aliased join simply will not match a
        `.view` we hold. Skipping it would emit source lineage that is silently
        missing a table; falling back fetches complete detail from the topic API
        for that topic instead. Fail safe rather than guess at the alias schema.

        `dimensionNames` / `measureNames` are emitted empty: their only source
        is the topic API's per-field `fully_qualified_name`, which `.view`
        bodies do not carry. Neither field has a consumer anywhere in `app/`
        and `typedefs.py` declares no dimension/measure attribute, so nothing
        downstream observes the difference. Flagged rather than reconstructed —
        we will not invent an FQN format we have not verified.
        """
        joined = self._joined_view_names(parsed_topic)
        if joined is None:
            self._warn_unresolved(context, dedupe_key, ("<unrecognized joins shape>",))
            return None
        # Base view first, then joins, each view once. The base view is normally
        # also listed in `joins` (it is "included in the topic"), and the topic
        # API returns each view exactly once — so de-dupe to match that shape
        # rather than emitting a duplicate viewSources row for it.
        ordered: list[str] = []
        for name in ([base_view_name] if base_view_name else []) + joined:
            if name and name not in ordered:
                ordered.append(name)
        aliases = view_aliases or {}
        view_sources: list[dict[str, Any]] = []
        unresolved = [
            name for name in ordered
            if not isinstance(_resolve_view(views, aliases, name), dict)
        ]
        if unresolved:
            # Still unresolvable — an alias we could not map, or a view absent
            # from the payload. Give up on local derivation for this topic so
            # the caller fetches complete detail from the API, rather than
            # emitting lineage that is silently missing a table.
            self._warn_unresolved(context, dedupe_key, tuple(unresolved))
            return None
        listed: set[str] = set()
        uploads: list[str] = []
        for view_name in ordered:
            view = _resolve_view(views, aliases, view_name)
            # A view with no `table_name` has no physical table of its own. A
            # query view (`query:` block) is built on other views, so trace it
            # to theirs; any other such view (`sql:`, derived) is skipped.
            for source_name, source in self._tables_behind_view(
                view_name, view, views, aliases, uploads=uploads
            ):
                if source_name in listed:
                    continue
                listed.add(source_name)
                view_sources.append(
                    {
                        "viewName": source_name,
                        "tableName": source["table_name"],
                        "schema": source.get("schema"),
                        "catalog": source.get("catalog"),
                    }
                )
        base_view = (
            _resolve_view(views, aliases, base_view_name) or {}
        ) if base_view_name else {}
        detail = {
            "sourceTableName": base_view.get("table_name"),
            "sourceSchema": base_view.get("schema"),
            "sourceCatalog": base_view.get("catalog"),
            "joinedViewNames": joined,
            "dimensionNames": [],
            "measureNames": [],
            "viewSources": view_sources,
        }
        # Only when true, so a topic without uploads keeps its record shape.
        if uploads:
            detail["usesUpload"] = True
        return detail

    def _tables_behind_view(
        self,
        view_name: str,
        view: dict[str, Any],
        views: dict[str, dict[str, Any]],
        aliases: dict[str, str],
        depth: int = 0,
        seen: set[int] | None = None,
        uploads: list[str] | None = None,
    ) -> list[tuple[str, dict[str, Any]]]:
        """The views with a physical table that `view` reads, as (name, view).

        A view with a `table_name` is its own source. A query view's `query:`
        block names its sources by `base_view` and by each field's
        `<view>.<field>` key, so those are followed, to a depth of 5 and never
        through the same view twice. A source that cannot be resolved is
        counted in `query_view_sources_unresolved` and left out: the topic API
        does not trace query views either, so falling back would not find it.
        A `sql:` query view would need its SQL parsed and is skipped.

        An uploaded CSV or spreadsheet (`uploaded_table_name`) has no table we
        link to: Omni may host it, and a warehouse copy is a new table on each
        edit on some connections, so lineage to it would go stale. Its name is
        appended to `uploads` instead, so the asset can be flagged.
        """
        if view.get("uploaded_table_name"):
            if uploads is not None:
                uploads.append(view_name)
            return []
        if view.get("table_name"):
            return [(view_name, view)]
        query = view.get("query")
        if not isinstance(query, dict) or depth >= 5:
            return []
        seen = set() if seen is None else seen
        if id(view) in seen:
            return []
        seen.add(id(view))
        names: list[str] = []
        base = query.get("base_view")
        if isinstance(base, str) and base:
            names.append(base)
        fields = query.get("fields")
        keys = fields.keys() if isinstance(fields, dict) else (fields or [])
        for key in keys:
            if isinstance(key, str) and "." in key:
                names.append(key.split(".", 1)[0])
        found: list[tuple[str, dict[str, Any]]] = []
        for name in dict.fromkeys(names):
            source = _resolve_view(views, aliases, name)
            if not isinstance(source, dict):
                self._stats["query_view_sources_unresolved"] += 1
                continue
            found.extend(
                self._tables_behind_view(
                    name, source, views, aliases, depth + 1, seen, uploads
                )
            )
        return found

    def _note_ambiguous_views(
        self, ambiguous: Mapping[str, set[str]], model_id: Any
    ) -> None:
        """Count and WARN about view names withheld as ambiguous, once per name
        per run. Inheriting workbooks carry the same files, so a per-model count
        would multiply one collision by the number of workbooks."""
        if not ambiguous:
            return
        with self._topic_detail_cache_lock:
            new = sorted(set(ambiguous) - self._ambiguous_views_logged)
            self._ambiguous_views_logged.update(new)
            self._stats["ambiguous_view_names"] += len(new)
        for name in new:
            logger.warning(
                "view name %r is claimed by different .view files %s (model %s); "
                "topics that reference it fall back to the topic API.",
                name,
                sorted(ambiguous[name]),
                model_id,
            )

    def _warn_unresolved(
        self,
        context: str,
        dedupe_key: tuple[Any, ...] | None,
        unresolved: tuple[str, ...],
    ) -> None:
        """WARN that a topic fell back to the API, once per (owner, topic, names)."""
        if not context:
            return
        if dedupe_key is not None:
            key = (*dedupe_key, unresolved)
            with self._topic_detail_cache_lock:
                if key in self._unresolved_views_logged:
                    return
                self._unresolved_views_logged.add(key)
                self._stats["topic_unresolved_views"] += 1
        logger.warning(
            "topic detail not derivable locally %s: unresolved view(s) %s; "
            "falling back to the topic API.",
            context,
            list(unresolved)
        )

    def _fetch_topic_detail_cached(
        self, owning_model_id: str, topic_name: str
    ) -> dict[str, Any]:
        """Memoized `_fetch_topic_detail`, keyed on the OWNING model.

        Successful (non-empty) results are cached. So is a CONFIRMED 404 —
        as `{}`, the same value the swallow returns — because a 404 is Omni
        saying it cannot compile that topic, which no retry changes; one
        measured crawl re-issued that 404 once per inheriting model. Any other
        failure is NOT cached: caching `{}` for a transient error would let it
        permanently blank that topic for every workbook in the run, which is a
        worse trade than re-attempting it.

        A benign race can let two threads fetch the same key concurrently; the
        lock is not held across the request, because doing so would serialise
        the whole pool behind one HTTP call.
        """
        key = (owning_model_id, topic_name)
        with self._topic_detail_cache_lock:
            hit = self._topic_detail_cache.get(key)
        if hit is not None:
            return hit
        detail = self._fetch_topic_detail(owning_model_id, topic_name)
        with self._topic_detail_cache_lock:
            if detail:
                self._topic_detail_cache[key] = detail
            elif key in self._topic_detail_not_found:
                self._topic_detail_cache[key] = {}
                self._stats["topic_detail_404_keys_cached"] += 1
        return detail

    def _fetch_topic_detail(self, model_id: str, topic_name: str) -> dict[str, Any]:
        """Fetch enriched topic data via the topic API. Returns {} on any error.

        Pulls from `GET /v1/models/{modelId}/topic/{topicName}`:
        - base view's `table_name` / `schema` / `catalog` for source lineage
        - names of joined views (excluding the base view)
        - fully-qualified dimension and measure names across all included views

        A 404 is additionally recorded in `_topic_detail_not_found` so the
        cache can tell "Omni cannot compile this topic" apart from a transient
        failure (only the former is safe to memoize).
        """
        try:
            payload = self.get_topic(model_id, topic_name)
        except NonRetryableOmniApiError as exc:
            if exc.status_code == 404:
                with self._topic_detail_cache_lock:
                    self._topic_detail_not_found.add((model_id, topic_name))
            self._swallow(
                "topic_detail",
                f"model_id={model_id} topic={topic_name}",
                exc,
            )
            return {}
        except Exception as exc:
            self._swallow(
                "topic_detail",
                f"model_id={model_id} topic={topic_name}",
                exc,
            )
            return {}
        try:
            topic = payload.get("topic") or {}
            views = topic.get("views") or []
            base_view_name = topic.get("base_view_name")

            base_view: dict[str, Any] = {}
            joined_view_names: list[str] = []
            dimension_names: list[str] = []
            measure_names: list[str] = []
            view_sources: list[dict[str, Any]] = []

            for view in views:
                if not isinstance(view, dict):
                    continue
                view_name = view.get("name")
                if view_name == base_view_name:
                    base_view = view
                elif view_name:
                    joined_view_names.append(view_name)
                table_name = view.get("table_name")
                if table_name:
                    view_sources.append(
                        {
                            "viewName": view_name,
                            "tableName": table_name,
                            "schema": view.get("schema"),
                            "catalog": view.get("catalog"),
                        }
                    )
                for dim in view.get("dimensions") or []:
                    if isinstance(dim, dict):
                        fqn = dim.get("fully_qualified_name")
                        if fqn:
                            dimension_names.append(fqn)
                for meas in view.get("measures") or []:
                    if isinstance(meas, dict):
                        fqn = meas.get("fully_qualified_name")
                        if fqn:
                            measure_names.append(fqn)

            return {
                "sourceTableName": base_view.get("table_name"),
                "sourceSchema": base_view.get("schema"),
                "sourceCatalog": base_view.get("catalog"),
                "joinedViewNames": joined_view_names,
                "dimensionNames": dimension_names,
                "measureNames": measure_names,
                "viewSources": view_sources,
            }
        except Exception as exc:
            self._swallow(
                "topic_detail",
                f"model_id={model_id} topic={topic_name} (parse)",
                exc,
                final=True,
            )
            return {}

    def _fetch_document_detail(self, doc: dict[str, Any]) -> dict[str, Any]:
        """Fetch document detail and return enrichment fields. Returns {} on any error.

        The Omni `GET /v1/documents/{id}` endpoint returns the backing modelId
        and a `queryPresentations` array (one per dashboard tile/tab). Each
        presentation may carry a `topicName` and a `query` object containing
        its own `modelId`. We collect unique (modelId, topicName) pairs across
        all presentations so the dashboard can be linked to the topics it uses.
        """
        identifier = doc.get("identifier")
        # A document that yields no model id leaves the content set short just
        # as a failed fetch does, so it counts toward the same degrade
        # threshold. Neither case would change on a retry.
        if not identifier:
            self._swallow(
                "document_detail",
                f"name={doc.get('name')!r}",
                ValueError("listed document has no identifier"),
                final=True,
            )
            return {}
        try:
            detail = self.get_document(identifier)
        except NonRetryableOmniApiError as exc:
            # A 404 means Omni listed the doc in /v1/documents but its detail
            # endpoint can't find it — usually a soft-deleted doc still in
            # the listing cache. That is NOT evidence that document_model_ids
            # is incomplete, so don't let it degrade the workbook filter. Put
            # it in a separate bucket; transient failures (5xx / network /
            # non-404 4xx) stay in `document_detail` and still degrade. Seen
            # in the field at ~13% on one tenant, which was enough to flip
            # the filter off and queue 75k models for an 8h crawl.
            category = (
                "document_detail_not_found"
                if getattr(exc, "status_code", None) == 404
                else "document_detail"
            )
            self._swallow(category, f"identifier={identifier}", exc)
            return {}
        except Exception as exc:
            self._swallow("document_detail", f"identifier={identifier}", exc)
            return {}

        try:
            doc_model_id = detail.get("modelId")
            if not doc_model_id:
                self._swallow(
                    "document_detail",
                    f"identifier={identifier}",
                    ValueError("document detail has no modelId"),
                    final=True,
                )

            tile_topics: list[dict[str, Any]] = []
            tile_views: list[dict[str, Any]] = []
            seen: set[tuple[str, str]] = set()
            seen_views: set[tuple[str, str]] = set()
            for presentation in detail.get("queryPresentations") or []:
                if not isinstance(presentation, dict):
                    continue
                topic_name = presentation.get("topicName")
                inner_query = presentation.get("query") or {}
                if not isinstance(inner_query, dict):
                    inner_query = {}
                model_id = inner_query.get("modelId") or doc_model_id
                if not model_id:
                    continue
                if not topic_name:
                    # A tile built straight on a view, or on hand-written SQL,
                    # has no topic to link through. Keep the views it reads so
                    # the model pass can resolve them to tables or uploads.
                    for view_name in self._tile_view_names(inner_query):
                        view_key = (str(model_id), view_name)
                        if view_key not in seen_views:
                            seen_views.add(view_key)
                            tile_views.append(
                                {"modelId": model_id, "viewName": view_name}
                            )
                    continue
                key = (model_id, topic_name)
                if key not in seen:
                    seen.add(key)
                    tile_topics.append({"modelId": model_id, "topicName": topic_name})

            return {
                "modelId": doc_model_id,
                "tileTopics": tile_topics,
                "tileViews": tile_views,
            }
        except Exception as exc:
            self._swallow(
                "document_detail",
                f"identifier={identifier} (parse)",
                exc,
            )
            return {}

    @staticmethod
    def _tile_view_names(query: dict[str, Any]) -> list[str]:
        """Views a topic-less tile's query reads, in first-seen order.

        From the query's `table`, each `<view>.<field>` in `fields`, and each
        `${view}` / `${view.field}` reference in hand-written SQL, which names
        Omni views rather than warehouse tables.
        """
        names: list[str] = []
        table = query.get("table")
        if isinstance(table, str) and table:
            names.append(table)
        for field in query.get("fields") or []:
            if isinstance(field, str) and "." in field:
                names.append(field.split(".", 1)[0])
        sql = query.get("userEditedSQL")
        if isinstance(sql, str) and sql:
            names.extend(_SQL_VIEW_REF.findall(sql))
        return list(dict.fromkeys(n for n in names if n))

    @staticmethod
    def _is_workbook_without_content(
        model: dict[str, Any],
        document_model_ids: set[str],
        aggressive: bool = True,
    ) -> bool:
        """True for a WORKBOOK model no document / dashboard / app references.

        Apps and saved workbooks both surface through `/v1/documents` (confirmed
        with the customer), so `document_model_ids` is the complete content
        set — a workbook model absent from it is an ephemeral session Omni
        auto-creates when a user opens a workbook. The rule itself lives in
        `app.model_filter`, shared with the transformer's emit gate.
        """
        return is_workbook_without_content(model, document_model_ids, aggressive)

    def fetch_snapshot(
        self,
        page_size: int = 50,
        max_pages: int | None = None,
        max_concurrency: int = 10,
        model_kinds: Sequence[str] | None = None,
        crawl_only_content_backed_workbooks: bool = True,
        abort: threading.Event | None = None,
        resume: Mapping[str, Mapping[str, Any]] | None = None,
        on_model_done: Callable[[dict[str, Any]], None] | None = None,
        max_transient_failure_rate: float = TRANSIENT_FAILURE_RATE,
    ) -> dict[str, Any]:
        """Crawl the org into a snapshot for the transformer.

        Fails the crawl (retryable) when more than `max_transient_failure_rate`
        of the fetches in a category failed for a reason a retry could fix; see
        `_check_transient_failures`. Pass 0 to tolerate none.

        `on_model_done` receives each model's report as it finishes, for the
        caller to checkpoint. `resume` takes those reports back from an earlier
        attempt: those models are restored rather than fetched, except a model
        whose YAML fetch failed, which a retry may now succeed on. Listings and
        document details are always fetched fresh, so a model deleted since
        the earlier attempt is not restored.
        """
        # Cap rather than reject: an operator page_size of 500 would otherwise
        # 400 on every listing call.
        page_size = min(int(page_size or 50), OMNI_MAX_PAGE_SIZE)
        self._abort = abort
        # Reset per-run failure counters.
        self._failures = {k: 0 for k in _FAILURE_CATEGORIES}
        self._transient = {k: 0 for k in _TRANSIENT_CATEGORIES}
        self._stats = {k: 0 for k in _STATS_CATEGORIES}
        self._topic_detail_cache = {}
        self._topic_detail_not_found = set()
        self._shared_topic_hashes = {}
        self._shared_yaml_locks = {}
        self._prefetched_yaml = {}
        self._unresolved_views_logged = set()
        self._ambiguous_views_logged = set()
        self._forbidden_model_ids = []
        self._forbidden_model_scopes = []
        self._forbidden_permanent = 0
        self._yaml_parse_cache = {}
        self._tile_views_wanted = {}
        connections = self.list_connections()
        logger.info("fetch_snapshot: %s connections", len(connections))

        if model_kinds:
            models = []
            _listed_ids: set[str] = set()
            for kind in model_kinds:
                for row in self._collect_paginated(
                    partial(self.list_models, model_kind=kind), page_size, max_pages
                ):
                    row_id = str(row.get("id") or "")
                    if row_id and row_id in _listed_ids:
                        continue
                    _listed_ids.add(row_id)
                    models.append(row)
        else:
            models = self._collect_paginated(self.list_models, page_size, max_pages)
        logger.info("fetch_snapshot: %s models listed", len(models))

        # Populate the per-run lookup used by _walk_to_shared_owner to climb
        # the baseModelId chain from an inherited topic to its true SHARED
        # ancestor (real Omni inheritance is deeper than one hop). Per-run
        # storage is safe: item 3 gives each activity its own ClientClass.
        self._model_lookup = {str(m["id"]): m for m in models if m.get("id")}

        folders = self._collect_paginated(self.list_folders, page_size, max_pages)
        logger.info("fetch_snapshot: %s folders listed", len(folders))

        documents = self._collect_paginated(self.list_documents, page_size, max_pages)
        logger.info("fetch_snapshot: %s documents listed", len(documents))

        # Document details run FIRST: they name the models a dashboard tile
        # actually reads, which is what lets us skip the YAML fan-out for every
        # other unnamed workbook without dropping a tile's topic reference.
        _seen_model_ids: set[str] = set()
        document_model_ids: list[str] = []
        with ThreadPoolExecutor(max_workers=max_concurrency) as executor:
            doc_futures = {
                executor.submit(self._fetch_document_detail, d): d for d in documents
            }
            total_docs = len(doc_futures)
            done_docs = 0
            for future in as_completed(doc_futures):
                doc = doc_futures[future]
                detail = future.result()
                # As a string, the form the workbook filter compares ids in.
                model_id = str(detail.get("modelId") or "")
                if model_id and model_id not in _seen_model_ids:
                    _seen_model_ids.add(model_id)
                    document_model_ids.append(model_id)
                doc.update(detail)
                done_docs += 1
                if done_docs % 10 == 0 or done_docs == total_docs:
                    logger.info(
                        "fetch_snapshot progress: docs %s/%s", done_docs, total_docs
                    )

        for doc in documents:
            for tile in doc.get("tileViews") or []:
                self._tile_views_wanted.setdefault(str(tile["modelId"]), set()).add(
                    tile["viewName"]
                )

        # Drop content-less workbook models before the YAML fan-out. Every
        # model still lands in `models` (so `model_to_connection` and the
        # `omniV01BaseModel` edge behave exactly as before); the transformer
        # is the second gate that keeps content-less workbook ENTITIES out of
        # the catalog. Both gates share the same predicate for consistency.
        # Document-detail failures leave document_model_ids INCOMPLETE, and the
        # aggressive filter deletes any WORKBOOK absent from that set — so an
        # incomplete set silently drops real, named workbooks while the run still
        # reports success. Fail open: fall back to the conservative filter
        # (unnamed content-less workbooks only) rather than deleting models on
        # incomplete evidence.
        # Thresholded, not any-failure: flipping this off widens the crawl from
        # ~10% of models to 100%, so a single transient 500 among thousands of
        # documents must not do it. Mirrors _MODEL_YAML_FAILURE_ABORT_THRESHOLD.
        # Only transient failures feed the degrade threshold. 404s go to
        # `document_detail_not_found` and are excluded here — a 404 is Omni
        # saying "that doc is gone", not "I failed to fetch it", so it's
        # evidence the index was stale, NOT that document_model_ids is
        # incomplete. One tenant saw 213 404s in 1,587 documents (~13%) and
        # 0 transient failures; before this split it degraded the filter
        # and queued 75k models for an 8h crawl that timed out.
        doc_failures = self._failures.get("document_detail", 0)
        doc_not_found = self._failures.get("document_detail_not_found", 0)
        doc_failure_rate = doc_failures / max(len(documents), 1)
        if (
            doc_failure_rate > _DOCUMENT_DETAIL_DEGRADE_THRESHOLD
            and crawl_only_content_backed_workbooks
        ):
            logger.warning(
                "document-detail fetch failed for %s/%s documents (not counting "
                "%s 404s, which are stale listings rather than fetch failures); "
                "document_model_ids is incomplete. Degrading "
                "crawl_only_content_backed_workbooks to False for this run so "
                "named workbooks are not dropped on incomplete evidence.",
                doc_failures,
                len(documents),
                doc_not_found,
            )
            crawl_only_content_backed_workbooks = False
        elif doc_not_found:
            logger.info(
                "document-detail returned 404 for %s/%s documents (stale index, "
                "not counted toward the degrade threshold); filter stays on.",
                doc_not_found,
                len(documents),
            )

        topic_models = [
            m for m in models
            if not self._is_workbook_without_content(
                m, _seen_model_ids, aggressive=crawl_only_content_backed_workbooks,
            )
        ]
        logger.info(
            "fetch_snapshot: fetching topics for %s/%s models (%s "
            "content-less workbooks skipped)",
            len(topic_models),
            len(models),
            len(models) - len(topic_models)
        )

        # SHARED models first (stable: relative order otherwise unchanged), so
        # their topic-file hashes are normally in hand by the time the models
        # that inherit from them ask (see `_shared_topic_hashes_for`).
        topic_models.sort(
            key=lambda m: str(m.get("modelKind") or "").upper() != "SHARED"
        )

        # Copies of inherited topics are dropped as they arrive rather than
        # held until the transformer collapses them: on the largest org they
        # were 1.3M records for 841 topics.
        collector = TopicCollector(
            connection_of=lambda mid: (self._model_lookup.get(str(mid)) or {}).get(
                "connectionId"
            ),
            tile_pairs=tile_pairs_from_documents(documents),
        )
        finished = resume or {}
        to_crawl: list[dict[str, Any]] = []
        # {model id: {view name: resolution}} for topic-less tiles. A resumed
        # report covers the views wanted when it was written; a tile added
        # since then gets its lineage on the next run.
        tile_view_sources: dict[str, dict[str, Any]] = {}
        for m in topic_models:
            report = finished.get(str(m.get("id") or ""))
            if report is not None and report.get("complete"):
                collector.extend(self._replay_finished_model(report))
                if report.get("tile_views"):
                    tile_view_sources[str(report["model_id"])] = report["tile_views"]
            else:
                to_crawl.append(m)
        total_models = len(topic_models)
        done_models = total_models - len(to_crawl)
        if done_models:
            logger.info(
                "fetch_snapshot: %s/%s models restored from the checkpoint",
                done_models,
                total_models,
            )
        with ThreadPoolExecutor(max_workers=max_concurrency) as executor:
            model_futures = [executor.submit(self._crawl_model, m) for m in to_crawl]
            try:
                for future in as_completed(model_futures):
                    report = future.result()
                    collector.extend(report["topics"])
                    if report.get("tile_views"):
                        tile_view_sources[report["model_id"]] = report["tile_views"]
                    if on_model_done is not None:
                        on_model_done(report)
                    done_models += 1
                    if done_models % 5 == 0 or done_models == total_models:
                        # Failure tallies ride the progress line. The end-of-pass
                        # `fetch_snapshot failures:` summary below is never reached
                        # by a run that times out mid-pass — which is exactly the
                        # run whose failure counts you need.
                        logger.info(
                            "fetch_snapshot progress: models %s/%s, topics_so_far=%s "
                            "(kept=%s), "
                            "topic_detail_cached=%s, topic_detail_404_keys_cached=%s, "
                            "topic_detail_probe_b_skipped=%s, topic_unresolved_views=%s, "
                            "ambiguous_view_names=%s, "
                            "failures=(model_yaml=%s, model_yaml_forbidden=%s, "
                            "topic_detail=%s, document_detail=%s, "
                            "document_detail_not_found=%s)",
                            done_models,
                            total_models,
                            collector.records,
                            len(collector.rows),
                            len(self._topic_detail_cache),
                            self._stats['topic_detail_404_keys_cached'],
                            self._stats['topic_detail_probe_b_skipped'],
                            self._stats['topic_unresolved_views'],
                            self._stats['ambiguous_view_names'],
                            self._failures['model_yaml'],
                            self._failures['model_yaml_forbidden'],
                            self._failures['topic_detail'],
                            self._failures['document_detail'],
                            self._failures['document_detail_not_found'],
                        )
            except BaseException:
                # A model that raised stops the pass now. Without this, leaving
                # the `with` waits for every queued model: one attempt kept
                # crawling for 2h48m after a failure, and threw the results away
                # because only reports consumed above reach the checkpoint.
                for pending in model_futures:
                    pending.cancel()
                raise

        # Threshold check: abort BEFORE the transformer runs if the model pass
        # lost too much. Prior behaviour was to swallow every failure silently
        # and report success — the 29-minute run that lost 88% of its topics
        # was the sentinel case. Checked here rather than at the end of
        # fetch_snapshot so a failing attempt stops before the document pass.
        model_failures = self._failures.get("model_yaml", 0)
        if total_models > 0:
            failure_rate = model_failures / total_models
            if failure_rate > _MODEL_YAML_FAILURE_ABORT_THRESHOLD:
                raise OmniApiError(
                    f"model-YAML fetch failed for {model_failures}/{total_models} "
                    f"models ({failure_rate:.0%} > "
                    f"{_MODEL_YAML_FAILURE_ABORT_THRESHOLD:.0%}). Aborting before "
                    f"transform to avoid publishing a partial crawl.",
                    retryable=True,
                )
        self._stats["topic_records"] = collector.records
        self._stats["topic_copies_dropped"] = collector.copies_dropped
        # Every record counts as a fetch here, dropped copies included, so the
        # failure rate means what it did before copies were dropped.
        topic_fetches = collector.records + self._transient["topic_detail"]
        self._check_transient_failures(
            max_transient_failure_rate,
            {
                "model_yaml": total_models,
                "override_probe": total_models,
                "topic_detail": topic_fetches,
                # Checked here, not after the document pass, so an attempt that
                # had a flaky document fetch still crawls and checkpoints its
                # models before failing; the retry then resumes them.
                "document_detail": len(documents),
            },
        )
        logger.info(
            "fetch_snapshot failures: model_yaml=%s/%s "
            "model_yaml_forbidden=%s override_probe=%s topic_detail=%s "
            "document_detail=%s/%s document_detail_not_found=%s/%s "
            "stats: topic_detail_404_keys_cached=%s "
            "topic_detail_probe_b_skipped=%s topic_unresolved_views=%s "
            "ambiguous_view_names=%s",
            self._failures['model_yaml'],
            total_models,
            self._failures['model_yaml_forbidden'],
            self._failures['override_probe'],
            self._failures['topic_detail'],
            self._failures['document_detail'],
            len(documents),
            self._failures['document_detail_not_found'],
            len(documents),
            self._stats['topic_detail_404_keys_cached'],
            self._stats['topic_detail_probe_b_skipped'],
            self._stats['topic_unresolved_views'],
            self._stats['ambiguous_view_names']
        )
        # A token may legitimately be unable to read many models (per-model
        # permissions), so there is no ratio limit on forbidden models: a
        # partial-permission crawl completes. The one safety net is "every
        # model forbidden" — a token that can read NOTHING must not complete
        # with zero topics and report success.
        forbidden = self._failures.get("model_yaml_forbidden", 0)
        if total_models > 0 and forbidden == total_models:
            # When every 403 carried Omni's permission message a retry gets
            # the same answers, so fail once; any other 403 may be a burst.
            raise OmniApiError(
                f"all {total_models} models returned 403 — the token cannot "
                f"read any model's YAML. Check its scope on the Omni org, or "
                f"lower rate_limit_rpm if this looks like a burst refusal. "
                f"Aborting before transform.",
                status_code=403,
                retryable=self._forbidden_permanent < forbidden,
            )
        if self._forbidden_model_ids:
            by_kind = Counter(kind for kind, _ in self._forbidden_model_scopes)
            by_connection = Counter(conn for _, conn in self._forbidden_model_scopes)
            logger.warning(
                "fetch_snapshot: %s model(s) returned 403 for their YAML and were "
                "skipped (token scope). By modelKind: %s. By connectionId: %s. "
                "First ids: %s%s",
                len(self._forbidden_model_ids),
                dict(by_kind.most_common()),
                dict(by_connection.most_common()),
                self._forbidden_model_ids[:20],
                " ..." if len(self._forbidden_model_ids) > 20 else "",
            )

        for model in models:
            model["updatedAt"] = _parse_dt(model.get("updatedAt"))
        for doc in documents:
            doc["updatedAt"] = _parse_dt(doc.get("updatedAt"))

        logger.info(
            "fetch_snapshot done: connections=%s models=%s folders=%s "
            "documents=%s topics=%s (from %s records; %s inherited copies "
            "dropped)",
            len(connections),
            len(models),
            len(folders),
            len(documents),
            len(collector.rows),
            collector.records,
            collector.copies_dropped,
        )

        return {
            "connections": connections,
            "models": models,
            "folders": folders,
            "documents": documents,
            "topics": collector.rows,
            # Owners of the (modelId, topic) pairs tiles reference, including
            # pairs whose record was a dropped copy.
            "topic_owner": collector.tile_owner,
            "tile_view_sources": tile_view_sources,
            "document_model_ids": document_model_ids,
            # Threaded to the transformer so its entity filter matches the
            # client's YAML pre-filter. Without this the transformer would
            # emit OmniV01Model entities for workbooks whose topics we
            # deliberately never fetched.
            "crawl_only_content_backed_workbooks": crawl_only_content_backed_workbooks,
        }
