# Changelog

All notable changes to the Omni connector are documented in this file. The
format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the
project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.5.4] - Unreleased

### Changed

- **application-sdk 3.68.0** and **conformance 0.69.0**, at Atlan's request.
  SDK 3.68.0 no longer depends on orjson, whose 3.11.9 carried unpatched
  CVE-2026-120506 (critical), CVE-2026-111182 (high) and CVE-2026-111189
  (medium); conformance 0.69.0 fails a build that still ships it (D020).
  Conformance is at zero errors; the suppressions are unchanged from 0.5.3.

## [0.5.3] - 2026-12-24

### Changed

- **application-sdk 3.67.0** (from 3.55.3) and **conformance 0.68.0** (from
  0.56.1), at Atlan's request. Conformance is at zero errors. Three new
  findings are suppressed with their reasons: P004 (`current_attempt` reads
  the task attempt from Temporal, which the SDK does not expose), P074 (the
  app name `omni-app` is the one it is registered and deployed under; a rename
  is a coordinated switch-over, FND-6332) and K034 (VPA stays recommend-only,
  since auto-resize starved the worker mid-crawl).
- **app-contract-toolkit 1.3.0** (from 0.37.2, below the 1.0.0 floor). The
  credential name `atlan-connectors-omni` and the Argo package `@omni/omni`
  move into the contract's `legacy` block, so every generated name is
  unchanged; the manifest gains a `names` block that restates them.

### Fixed

Found by a local end-to-end run of the full partners org through the v3
runtime, with a failure forced on the first attempt:

- **A model that raises stops the model pass at once.** Leaving the worker
  pool waited for every queued model, so the failed attempt kept crawling
  for 2h48m and then discarded that work: only reports already consumed reach
  the checkpoint. Queued models are now cancelled.
- **Listings ride out a minute of rate limiting.** A failed listing fails the
  whole attempt, and the retry after the forced failure did so 2.5 minutes in,
  after 1+2+4s of backoff against Omni's per-minute limit. The model, folder,
  document and connection listings now retry up to 7 times (backoff capped at
  30s, about 90s in all). Per-object fetches keep the short ladder: a failed
  model or document is fetched again on resume.
- **The dry-run validator reads warehouse-lineage I/O from `attributes`.**
  It flagged every source Process as having no inputs, because publish's
  resolver needs them on `attributes` rather than `relationshipAttributes`.

## [0.5.2] - 2026-12-18

The first release on application-sdk v3: 0.5.0 and 0.5.1 below were not
released on their own, so this release carries all three.

### Added

- **Uploads are tagged `omni-upload`.** A view on an uploaded CSV or
  spreadsheet (`uploaded_table_name`) has no warehouse table to link to:
  Omni may host it, and a copy uploaded to the warehouse can be a new table
  on each edit, so lineage to it would go stale. Instead, a topic whose base
  view or joins reach an upload (directly or through a query view), and a
  dashboard with a topic-less tile on one, get `assetTags: ["omni-upload"]`.
  `assetTags` is inherited from Asset, so no typedef change is needed. A
  topic that mixes tables and uploads keeps its table lineage.
- **Lineage for dashboard tiles without a topic.** A tile built straight on
  a view, or on hand-written SQL, has no topic to link through, so its
  tables were missing from lineage (149 of 2,411 tiles on one org; 88 of
  them empty tabs). The views such a tile reads, from its `table`, its
  `<view>.<field>` fields and the `${view}` references in its SQL, are now
  resolved on the tile's model like a topic's, query views included, and
  emitted as one `sources -> <dashboard>` Process per dashboard. A view its
  model's YAML does not define (for example one that exists only in the
  document's unsaved state) is counted in `tile_views_unresolved` and
  logged, and gets no lineage.

### Changed

- **A source map that produces no warehouse lineage fails the run.** When
  `atlan_source_connection_map` is set and the crawl emits no warehouse
  lineage at all, the run now fails with an input error before anything is
  uploaded, so publish changes nothing. Before, it logged a warning and
  reported success, which is how warehouse lineage went missing unnoticed
  from 0.4.5 on. Clear the map to run without warehouse lineage.
- **The last attempt tolerates up to 25 transient document failures.**
  Documents are few, so a short burst of rate limiting put them over the 2%
  share (17 of 513, 3.3%) and failed an otherwise complete last attempt. The
  floor applies only where a share is tolerated at all: an attempt with a
  retry still to come still tolerates none.

## [0.5.1] - Not released separately (ships in 0.5.2)

### Fixed

- **Warehouse lineage now goes through query views.** A query view
  (`.query.view`) has no `table_name`, so a topic built on or joining one
  lost those tables from its source lineage. A `query:` query view names its
  sources by `base_view` and by each field's `<view>.<field>` key; they are
  now followed to their tables, including query views built on query views
  (to a depth of 5). Sources not in the model's YAML are counted in
  `query_view_sources_unresolved`. `sql:` query views are still skipped, as
  their tables would need the SQL parsed.

### Changed

- **Inherited topic copies are dropped as they are collected.** Each
  workbook returns a copy of every topic it inherits, so the largest org
  returned 1,312,132 topic records for 841 published topics, all held in
  memory until the transform. A copy is now dropped on arrival when an
  earlier record matches it in every field but `modelId` and comes from a
  model on the same Omni connection, so it cannot change the output. Topics
  a workbook redefines are always kept, and the owners tile lineage looks up
  are recorded before the copy is dropped. On a synthetic org of that size,
  peak memory for the topic records went from 1.24 GB to 32 MB. A resumed
  attempt shares identical topic bodies while it reads the checkpoint back.
  The crawl log reports `topic_records` and `topic_copies_dropped`, and the
  transient-failure rate still counts every record.

## [0.5.0] - Not released separately (ships in 0.5.2)

Includes the 0.4.7 fix below. The 0.4.8 20h ceiling does not carry over: the
v2 workflow is gone, and the crawl runs as 3 attempts of up to 8h that resume
from a checkpoint (22h in total).

### Changed

- **Moved to Atlan application-sdk v3, running natively.** One `OmniApp`
  replaces the v2 workflow and activities classes. The crawl and transform
  run as one task, and Atlan's publish app writes the result, so the
  connector no longer needs Atlan's Argo crossover. The setup and
  credential forms, the extract → publish pipeline and `app.yaml` are
  generated from `contract/app.pkl`. The marketplace card keeps
  `package_id: @omni/omni` and the credential name stays
  `atlan-connectors-omni`, so existing connections keep working.
- **Typedefs are no longer registered by the app.** The platform
  provisions them.
- **Publish deletes assets Omni no longer returns**, through publish's own
  diff.
- **Local debug output, the playground page and the v2 end-to-end script
  are removed.** `main.py` runs the v3 combined dev server, and
  `scripts/local_crawl.py` still runs a crawl without the platform.
- **Runtime base image is `app-runtime-base:3`**, the floating tag, so base
  CVE fixes ship with each rebuild. Rebuild and scan the image at each release.
- **The crawl checkpoint is deleted after a successful run.** RETAINED files
  are not cleaned up by the platform.
- **The lockfile resolves against public PyPI**, and vulnerable
  transitive dependencies are upgraded: anyio 4.16.0, cryptography 50.0.2,
  python-multipart 0.0.33, starlette 1.10.0, urllib3 2.8.0. This clears
  9 HIGH/CRITICAL CVEs that 0.4.6 also carried. It replaces Dependabot PRs
  #9, #11 and #16.

### Added

- **An invalid `atlan_source_connection_map` fails the run, and warehouse
  lineage is reported.** A map that was bad JSON, not an object, or held a
  value that is not an Atlan connection qualifiedName used to be ignored, so
  every run finished green with no warehouse lineage. It now fails before the
  crawl starts. The run output reports `source_lineage_processes`,
  `source_lineage_inputs` and a `warnings` list (map keys that are not Omni
  connection ids; a map that produced no lineage). Tables publish cannot find
  are dropped in publish and are not visible to the worker.
- **A crawl with transient fetch failures fails instead of publishing a
  thin result.** Publish deletes what a run does not return, so a swallowed
  5xx, timeout or burst 403 would delete the asset behind it on the next run.
  Failures a retry cannot fix (404, permission 403, unparseable payload) stay
  tolerated. Every attempt but the last fails on any transient failure and the
  retry resumes from the checkpoint; the last tolerates up to 2% per category.
  Seen on a real org: one flaky fetch dropped a topic-to-dashboard edge from
  one of two otherwise identical crawls.
- **A failed crawl resumes instead of starting over.** Finished models
  are checkpointed to object storage every 2 minutes. A retried attempt
  skips them and re-fetches only what is left, or what failed. The crawl
  task now allows 3 attempts of up to 8h each, 22h in total. A model is
  restored only if its crawl was complete; one that lost a topic's detail,
  the override probe or its YAML to a temporary failure is fetched again.
  Omni errors that a retry cannot fix (401, a 403 whose body says the token
  has no permission, a bad request) fail at once instead of being retried.
  A 403 that may be a burst refusal is still retried.
- **Warehouse lineage resolves at publish time.** Source → topic lineage
  inputs carry an identity (connector type, database, schema, name) that
  Atlan's publish app matches against live assets. The worker no longer
  needs an Atlan API key for lineage, and a deleted asset that shares a
  name is never picked. Each table reference names its mapped Atlan
  connection, and publish's lookup is limited to the connections in
  `atlan_source_connection_map`, so a table that exists in two
  connections of the same type links to the one its Omni connection is
  mapped to.
- **Lineage records carry `connectionQualifiedName`**, so deleting a
  connection also removes its lineage.
- **`crawl_only_content_backed_workbooks` is on the setup form again**,
  default on. A workflow saved without it keeps the filter on.
- **Better logs for models Omni forbids.** Each model whose YAML returns
  403 is logged with its name, kind, connection and base model. The run
  ends with counts by kind and by connection.

### Fixed

- **Restricted documents and folders keep their scope.** Omni returns
  `scope` as `restricted` or `organization`; `restricted` was dropped, so
  personal and narrowly shared documents arrived with no `omniV01Scope`
  and could not be filtered. It is now emitted as `RESTRICTED`. This needs
  the `RESTRICTED` value on the tenant's `OmniV01Scope` enum (atlanhq/models);
  seed it before deploying this version.

- **A view name claimed by two different `.view` files no longer resolves
  to the first one.** `PROD.ANALYTICS/orders.view` and
  `DEV.ANALYTICS/orders.view` both answer to `analytics__orders`, and a
  topic using that name took whichever file was read first, so its catalog,
  schema and warehouse lineage could point at the wrong table. Such a name
  is now withheld and the topic is resolved through the topic API. Fully
  qualified names still resolve locally. Each withheld name is logged and
  counted as `ambiguous_view_names`.

- **Every document that yields no model counts toward the workbook-filter
  safety threshold.** A listed document with no identifier, or a document
  whose detail has no `modelId`, was skipped without being counted. The list
  of models in use came up short, the 2% threshold never tripped, and named
  workbooks could be filtered out while the run reported success.

- **The client and the transformer apply one workbook filter.** They had
  separate copies that differed: the transformer compared `modelKind`
  case-sensitively and ids by raw value. A workbook reported as `workbook`
  had its topics skipped by the client but was still emitted, with no
  topics. Both now call `app.model_filter.is_workbook_without_content`.

- **`verify_ssl` is parsed as a flag.** A blank value keeps TLS
  verification on, and the string `false` turns it off. Before, a blank
  value turned it off and `"false"` left it on.

## [0.4.8] - 2026-12-04

### Changed

- **`FETCH_START_TO_CLOSE_TIMEOUT` raised from 8h to 20h.** A customer
  tenant has ~80k models, ~38.4k content-backed after the 0.4.7
  workbook filter. At the 60 rpm Omni cap that's ~13h wall clock —
  both attempts on 0.4.7 timed out at the 8h ceiling after reading
  ~22.5k of 38.4k models, retry restarted from zero, same outcome.
  Workflow execution_timeout is 24h so 20h fits with 4h headroom for
  publish.

  **Stopgap.** v3 (PR #22) checkpoints finished models every 2 min and
  resumes across 3 attempts of 8h each. Once the customer migrates to
  0.5.0 this ceiling will come back down (Atlan asked us to revert it
  with v3).

  Added `tests/test_workflow.py` so a future bump that pushes past the
  workflow execution_timeout, or a revert below the measured 13h customer
  ceiling, fails loud.

## [0.4.7] - 2026-12-02

### Fixed

- **Document 404s no longer degrade the content-backed-workbook filter.**
  A 404 on `/v1/documents/{id}` means Omni listed the doc in
  `/v1/documents` but the detail endpoint can't find it — a stale
  listing cache, usually a soft-deleted doc. That's NOT evidence that
  `document_model_ids` is incomplete, so it must not degrade.
  Previously 404s were lumped with transient 5xx under
  `document_detail`, and on a real tenant (omni-omni-1793300754-dhszk,
  2026-11-11: 1,587 documents, 213 404s ≈ 13%) the filter degraded,
  40k content-less workbooks queued, and the extract timed out at the
  8h ceiling after reading 23k of 35k models.

  404s now go to a new `document_detail_not_found` category that the
  degrade threshold ignores. Transient failures (5xx, non-404 4xx,
  network, parse) stay in `document_detail` and still degrade. The
  periodic progress log line and the end-of-pass summary surface the
  new counter; the degrade WARN was reworded to note how many 404s
  were seen but not counted.

## [0.4.6] - 2026-11-04

### Fixed

- **`sourceOwners` now set alongside `ownerUsers`.** From Atlan's
  2026-10-30 feedback: `ownerUsers` is the typed link, and Atlan's
  publisher drops any candidate that doesn't match a real Atlan user —
  so Omni owners who aren't in Atlan's user directory disappeared from
  the asset page entirely. `sourceOwners` is a plain-string attribution
  Atlan accepts regardless, so the display name survives. We now set
  both on every Model / Folder / Document: `ownerUsers` lights up the
  typed link when the email matches an Atlan user, `sourceOwners`
  always carries the display name. Prefers Omni's display `name` over
  email/username — this field is read by humans, unlike `ownerUsers`.

### Known / not fixed

- `scope = restricted` still drops to no `omniV01Scope`. Atlan flagged
  this but asked us to wait for customer confirmation before changing
  — adding `RESTRICTED` to our enum without the Atlan typedef also
  accepting it would ATLAS-reject the whole document. Picking up once
  Atlan confirms.

## [0.4.5] - 2026-10-29

Two publish-blocking fixes from Atlan's 2026-10-29 review of CCI's first
successful 0.4.4 extraction. Extraction landed clean (6,252 models in
~4h, 2,800 forbidden skipped without aborting), but the publish step was
rejected: 95 assets failed with `ATLAS-404-00-00A` — 57 from a
hard-coded `Table` typeName on lineage inputs that were actually views,
and 38 from a workbook model arriving at the publisher before its
shared base model.

### Fixed

- **Lineage input typeName now resolved from Atlan's catalog.**
  `_processes_source_to_topic` used to emit `typeName: "Table"` for
  every warehouse source. The physical object type is not in Omni's
  `.view` YAML — it's a Looker-style abstraction with `table_name` /
  `schema` / `catalog` and nothing about kind. The resolver
  (`app/atlan_catalog.py`) asks Atlan's indexsearch endpoint which type
  each QN is before we emit the reference, and caches per-run. If a QN
  isn't in Atlan's catalog (warehouse crawler never ran, source
  dropped, lookup errored), the source is SKIPPED rather than guessed —
  guessing is what caused the ATLAS-404s. Uses the same `ATLAN_BASE_URL`
  / `ATLAN_API_KEY` env the typedef registration already consumes.

- **Models are now written in topological order.** `_models()` emitted
  in API order from `/v1/models`. Atlan publishes in batches of ~20
  and resolves `omniV01BaseModel` as it goes, so a workbook that
  references a SHARED base could arrive first and ATLAS-404 — on
  CCI's run that cascaded through 38 rejections (the models plus the
  topics / documents that pointed at them). `transform()` now sorts
  via Kahn's algorithm, so parents land before children for arbitrary
  chain depths (`shared → extension → workbook`). A cycle — shouldn't
  happen on real Omni data, but if it does — falls back to input order
  with a WARN rather than returning a partial list.

### Added

- `tests/test_atlan_catalog.py` — 11 new tests for the resolver (cache,
  5xx handling, network errors, enabled-flag semantics).
- `tests/test_transformer.py` — 4 topo-sort tests + 4 source-type
  resolver integration tests.
- Activity result dict now includes `source_type_resolver_stats` and
  `source_type_resolver_enabled` so a Temporal history reader can see
  how many sources Atlan knew about vs. how many we skipped.

## [0.4.4] - 2026-10-26

Dependency maintenance from Atlan's 2026-10-26 ask. The new partner base
image (`registry.atlan.com/public/app-runtime-base:2.8.7-14`) ships no
Python packages, so the certifi floor has to come from this repo's lock
or the app still trusts the compromised root. No code changes.

### Changed

- **Base image:** `app-runtime-base:2.8.7-6` → `2.8.7-14`.
- **SDK:** `atlan-application-sdk 2.3.1` → `2.8.7` (open the pin to
  `>=2.8.7,<3` to pick up the certifi floor the v2 line carries).
- **certifi:** `2026.5.20` → `2026.10.23` (above the `>= 2026.10.19`
  floor Atlan asked for).
- **dapr:** `1.16.0` → `1.17.4` (transitive via the SDK; see note below).
- **pyarrow pin removed from `pyproject.toml`.** No code in this repo
  imports pyarrow directly; the SDK v2 line constrains it to `<23`
  which conflicts with the previous `>=23.0.0` top-level pin. Let the
  SDK pick (it resolves to `22.0.0`).

### Note

Atlan's handoff said "the new base moves Dapr to 1.18", but the Python
dapr dep landed at 1.17.4 (highest the SDK v2 line permits). The 1.18
reference is almost certainly the Dapr sidecar runtime shipped in the
base image, not the Python SDK — those are separate. Flagging in the
reply in case the Python side also needs to be moved.

## [0.4.3] - 2026-10-19

Follow-on fixes from Atlan's 2026-10-18 review of the first v0.4.2 run on
CCI's ~6,200-model tenant. Both attempts failed with
`2800 of 6163 models returned 403 even after a recheck (45% > 30%)`.
Analysis of the worker logs showed two separate costs:

- **Parse hotspot (~7h20m):** workbook models carry byte-identical copies
  of their shared model's `.topic` and `.view` files, and v0.4.2 parsed
  each copy again. One run parsed 390,313 topics for 6,163 models at one
  full CPU core continuously.
- **Permissions handling misclassified:** 2,800 of 6,163 models return
  `403 "You do not have permission to read the model yaml"` — a fixed
  per-model permission signal, not a burst. v0.4.2 rechecked each one
  (an extra 2,800 wasted requests at 30 rpm, ~1.5h) and then the
  `>30%` abort rule aborted the run before transform.

### Fixed

- **Per-run YAML parse cache.** `_parse_yaml_cached(file_content)` hashes
  the bytes and memoizes the parsed result. `_fetch_topics_for_model`,
  `_views_from_payload`, and `_view_aliases_from_payload` all thread the
  cache in — a byte-identical `.topic` / `.view` file across N inheriting
  workbooks parses once. `yaml_parse_cache_hits` rides the progress line
  and summary. Expected impact on CCI's shape: eliminates the parse CPU
  bottleneck that pushed the model pass to ~1 full core for 7h20m.

- **403 split by response body.** A 403 whose body contains "you do not
  have permission" (substring, case-insensitive) is per-model permissions
  and never clears — skip the recheck, raise `OmniForbiddenError`
  immediately. Any other 403 (notably "Invalid bearer token", the burst
  signal) keeps the one-recheck-then-forbidden ladder from v0.4.2.
  Expected impact on CCI: the ~1.5h spent rechecking 2,800 confirmed
  perms-denied drops to zero.

- **Relaxed the 30% forbidden-abort rule.** Now that per-model perms
  denials skip the recheck, a partial-permission crawl is the expected
  shape rather than a signal of a token problem — the rule aborted CCI's
  legitimate run. The only remaining safety net is "every model
  forbidden" (`N == M`): if the token can read NOTHING, abort rather
  than complete with zero topics and report success.

### Added

- Forbidden-model summary surfaces in the activity result as
  `forbidden_model_ids_sample` (first 50) and `forbidden_model_ids_total`,
  so a Temporal history reader can scope the token's permissions
  without scraping worker logs. The full list stays in the WARNING line
  at end-of-pass.
- `fetch_stats` on the activity result mirrors the client's `_stats`
  (cache hits, 404-cache keys, etc.) so request-budget shape lands in
  Temporal history alongside the failure tallies.

## [0.4.2] - 2026-10-06

Follow-on fixes from Atlan's review of six v0.4.1 runs on a large customer
estate (~5,200 models) that hit the 8h ceiling at a configured 30 rpm. The
crawl was rate-bound — exactly 1,800 requests per full hour — and the budget
went to requests that could not succeed: ~65% were a pair of topic-detail
404s (owner probe, then per-model probe) re-issued once per inheriting model
for two topics Omni cannot compile, and a further 7-21% were 3x rate-limit
retries of a FIXED set of 585 model-YAML 403s that never clear. Projected:
~14h -> ~4.2h at 30 rpm, assuming the measured ~65% 404 share and ~585
forbidden-model proportions hold across a full crawl; the emitted rows are
unchanged.

### Fixed

- **A confirmed topic-detail 404 is memoized.** `_fetch_topic_detail_cached`
  now caches `{}` for a key the topic API answered 404 — Omni saying it cannot
  compile that topic, which no retry changes — so it is fetched once per
  owning model rather than once per inheriting model. Only a confirmed 404 is
  cached; a transient or other failure is still re-attempted, as before.

- **The per-model topic probe is skipped when it provably cannot help.** SHARED
  models record a hash of each `.topic` file as their combined YAML is fetched
  (SHARED models are now submitted to the pool first; if an inheriting model
  gets ahead, the owner's YAML is fetched once under a per-owner single-flight
  lock and handed to the owner's own pass). When the owner's
  probe was a confirmed 404 AND the inheriting model's `.topic` file is
  byte-identical to the owner's, the model is asking Omni to compile the same
  broken definition, so the second probe is skipped. A file the owner lacks or
  whose content differs (`BRANCH` / extension-defined) keeps the probe;
  genuinely overridden topics are unchanged. The emitted row is identical.

- **A 403 is re-checked once, then treated as forbidden — not retried 3x.**
  Omni answers a rapid burst with 403 "Invalid bearer token", but it also
  answers a model the token cannot read with 403, and that one never clears.
  A 403 now gets one re-check after ~5-7s (long enough for a burst to drain;
  every attempt still passes the rpm gate); a second 403 raises
  `OmniForbiddenError` (non-retryable, body snippet in the message). A 429 or
  5xx after the re-check takes the existing backoff ladder. Forbidden models
  are tallied as `model_yaml_forbidden`, apart from `model_yaml`, so they
  cannot push a run over the existing 20% abort threshold — and a new
  run-level check covers the case where the 403s were never per-model: if
  more than `_FORBIDDEN_ABORT_RATIO` (30%) of the models attempted are
  forbidden, after at least 50 attempted — or if EVERY model attempted is
  forbidden, whatever the count — the run aborts with "N of M models
  returned 403 even after a recheck — this looks like rate limiting or a
  token problem, not per-model permissions; lower rate_limit_rpm or check the
  token."

### Changed

- `_topic_detail_from_views` logs the unresolved view name(s) at WARNING, once
  per (owning model, topic, names) per run, when it falls back to the topic
  API — the worker log previously never said which view caused the single
  most expensive thing a crawl does.
- Stats `topic_detail_404_keys_cached`, `topic_detail_probe_b_skipped`,
  `topic_unresolved_views` and the failure tally `model_yaml_forbidden` ride
  the progress line and the end-of-pass summary; forbidden model ids are
  listed once at the end of the model pass.
- `transformer.transform` runs in a worker thread (`asyncio.to_thread`) so a
  large snapshot's transform no longer blocks the activity heartbeat.

## [0.4.1] - 2026-08-31

Follow-on fixes from Atlan's review of the v0.4.0 image on a large tenant
whose extract activity hit the 8h ceiling. Root cause was a topic-detail
fallback firing on ~all topics (20,692 of 20,693 on the affected org) and a
per-workbook topic-detail fetch that turned 93 distinct topics into 25,831
requests. Also fixes an Argo string-coercion bug that made
`crawl_only_content_backed_workbooks=false` a no-op — same coercion
silently ignored `verify_ssl=false`, which is security-relevant.

### Fixed

- **Topic detail is now derived locally on schema-namespaced orgs.** Topic YAML
  references views by their internal `<schema>__<view>` name, while the view
  files are keyed `<CATALOG>.<SCHEMA>/<view>.view`. `_views_from_payload`
  registered only the bare stem, so every lookup missed — and because one
  unresolvable reference gives up on the whole topic, and `base_view` is a
  required topic parameter, it fired on effectively every topic. A crawl of one
  large org fell back to the per-topic API for 20,692 of 20,693 topics, which at
  the client's 1 req/s gate is the difference between a crawl that finishes and
  one that does not. Views are now registered under every form a topic may
  reference them by; the change is additive, so orgs that reference views bare
  are unaffected.

- **Topic detail is fetched against the owning model and memoized.** The owning
  shared model was computed and then discarded, with the workbook's own id used
  for the fetch. Where the owning model does not carry the topic — a
  `BRANCH`-defined topic, or a failed override probe — the fetch falls back to
  the model itself rather than silently returning empty enrichment.

- **`crawl_only_content_backed_workbooks` can be turned off.** Argo passes
  workflow parameters as strings and `bool("false")` is `True`. The same
  coercion bug affected `save_output_local` and `verify_ssl`; a silently ignored
  `verify_ssl=false` is security-relevant.

- **Incomplete document evidence no longer deletes named workbooks.** When
  document-detail fetches fail beyond a threshold, `document_model_ids` is too
  incomplete to filter on, so the aggressive workbook filter degrades to the
  conservative one for that run instead of dropping real workbooks while
  reporting success. Thresholded so a single transient failure cannot widen the
  crawl from ~10% of models to 100%.

- **The shared host rate limiter can only ratchet down.** Keying it on
  `<base_url>|<rpm>` gave two runs with different configured rpm their own
  limiter, which summed at the host. It is now keyed on the host, and the most
  conservative rpm any run asked for wins.

### Changed

- Failure tallies now ride the periodic progress line. The end-of-pass
  `fetch_snapshot failures:` summary is never reached by a run that times out
  mid-pass, which is exactly the run whose failure counts are wanted.

## [0.4.0] - 2026-08-26

Six fixes surfaced by Atlan's live-run review of v0.3.0 on the customer
tenant. Every OmniV01 asset published in v0.3.0 was missing its parent /
model / folder linkage (the three relationship names were mis-spelled and
Atlan drops unknown relationship names silently on write), and every
publish failed on 1–3 dangling ATLAS-404 references from four distinct
reference-validity bugs. Two other classes of bug — shared-state
corruption across concurrent runs, and duplicate topics at ~170× on
deep-inheritance tenants — are also addressed here.

### Fixed

- **Relationship names + connection linkage (item 1).** Renamed the
  three relationship keys the transformer writes to match the typedef
  (`model` → `omniV01Model`, `baseModel` → `omniV01BaseModel`,
  `folder` → `omniV01Folder`). Dropped the `connection` relationship
  at three sites — there is no such relationship on the Omni types;
  the linkage now travels on the inherited plain-string attribute
  `connectionQualifiedName`, added on Model / Topic / Folder / Document.
  Dropped `omniV01Url` (not on the typedef; `sourceURL` already carries
  the same value and renders as a link).
- **Emit-set gating on every internal reference (item 2).** Every
  publish failure Atlan observed was ATLAS-404-00-00A — one to three
  refs pointing at qualifiedNames the run wasn't also emitting.
  `transform()` now pre-computes three emit-sets (`emitted_model_ids`,
  `emitted_folder_ids`, `emitted_topic_qns`) before any relationship is
  written; each entity builder gates its outgoing references against
  them. Fixes topic→filtered-model, model→SCHEMA-base, doc→private-folder,
  and the dashboard-tile fallback that fabricated dangling QNs when the
  topic lookup missed.
- **Per-run client + per-host shared rate limiter (item 3).** The SDK
  creates one ActivitiesClass per pod and runs up to five activities
  concurrently. `self.handler.client` was shared across all of them, so
  credentials, HTTP client, cancel flag and rate limiter leaked between
  runs — the 29-minute run whose topic counter froze at model 95 was
  the sentinel case. Worse: `load_credentials` overwrote shared creds,
  so a two-tenant customer could have one run crawl the other's org
  with the other's token. Now `extract_and_transform_metadata` builds a
  fresh ClientClass + HandlerClass per invocation and closes the client
  in `finally`. The rate limiter alone stays process-wide (per Omni
  host, via `_HOST_RATE_LIMITERS`) — throttling is a property of the
  API, not of the run.
- **Deeper baseModelId chain walk (items 4a + 4b + 4c).**
  v0.3.0 filtered only UNNAMED workbook models absent from
  /v1/documents. The customer's tenant had 19,937 workbook models most
  of which were named ephemeral sessions Omni auto-creates when a user
  opens a workbook; ~90% of the API traffic on that tenant was fetching
  YAML for models that would never publish. The filter now catches any
  WORKBOOK not in /v1/documents (apps, saved workbooks and dashboards
  all surface through that endpoint — confirmed with the customer);
  the escape hatch is the new `crawl_only_content_backed_workbooks`
  config flag (default `true`).
  v0.3.0's topic canonicalization also climbed exactly one hop from
  workbook to baseModelId. Real Omni inheritance is deeper
  (schema → shared → extension/branch → workbook), so a topic still
  emitted a copy at each intermediate layer; the widest topic on the
  customer's tenant had ~493 copies. The chain now climbs to the SHARED
  ancestor, skipping SHARED_EXTENSION and BRANCH kinds that the typedef
  can't represent. The extension-probe failure default also flips: an
  unreadable probe now COLLAPSES the topic (inherited) rather than
  keeping it (workbook) — the old default failed toward duplication.
- **Silent failures now count, log, and abort past threshold (item 5).**
  Six exception handlers in client.py returned an empty value with no
  log and no counter, so the 29-minute run that lost 88% of its topics
  reported `success: True`. Each handler now records the swallow via
  `_swallow(category, context, exc)`, grouped by blast radius. If
  >20% of model-YAML fetches fail, `fetch_snapshot` raises before the
  transform pass — the check runs at end of model pass (~1 min in)
  rather than end of `fetch_snapshot`, because with
  `maximum_attempts=1` a late abort costs a full three-hour re-crawl.
  Failure tallies are also surfaced in the activity result dict so they
  land in Temporal history alongside the entity count.
  Also fixed: `workflow.logger.info("Omni extraction completed: %s", …)`
  never interpolated (the SDK's logger adapter doesn't do %-formatting)
  so no run's entity count ever reached its own logs.
- **One bad date no longer throws away a finished crawl (item 6).**
  `_epoch_ms` raised on unparseable input; with `maximum_attempts=1`
  that lost three hours of work to one malformed field. Now returns
  None on parse failure and tolerates non-string values via `str()`.
  Naive datetimes are treated as UTC (was container-local, which
  drifted by whatever offset the pod happened to run in). `_parse_dt`
  also returns None on failure so the bad value never reaches
  `_epoch_ms`. Trailing slashes and whitespace are stripped from
  operator-supplied `atlan_source_connection_map` paths so a pasted
  `default/snowflake/1700000000/` doesn't produce a double slash in the
  table qualifiedName. Deliberately no case normalisation — Atlan
  warehouse qualifiedNames are case-sensitive and vary by warehouse.

### Added

- `tests/test_referential_closure.py` — Atlan's referential-closure
  contract (5 cases) as the primary gate for item 2.
- ~30 new regression fences across the six items.

## [0.3.0] - 2026-08-20

Extraction performance and run observability, from an Atlan investigation of a
large-tenant run that could not complete (19,937 models; ~928,000 API requests;
timed out at 0.6% and then kept calling the Omni API for 9h44m unobserved).

### Changed

- **Topic enrichment no longer costs an HTTP call per topic.** The combined-mode
  model YAML already carries the model's `.view` files, so `viewSources` (and the
  source table/schema/catalog) are derived locally. The `/v1/models/{id}/topic/
  {name}` endpoint is now only called when a topic's joins cannot be read from
  the payload. Largest single saving: ~897,000 requests on the tenant above.
- **Shadow workbook models no longer pay the YAML fan-out.** An unnamed
  `WORKBOOK` that no document points at is skipped — the same predicate
  `transformer._models` already applies when deciding which models become
  entities. Their topics are byte-identical copies of the `SHARED` parent's.
- **Document details are fetched before model YAMLs.** Previously both batches
  shared one FIFO pool with models submitted first, so on a large tenant the
  document futures never ran (`docs 0/264` after 12 hours).
- **`page_size` default 50 -> 100** (Omni's documented maximum).
- **`extract_and_transform_metadata` timeout restored to 8h** (was 2h). The
  heartbeat added below is what surfaces a hung run now, so the ceiling's only
  job is to bound total work.
- **`extract_retry_policy` `maximum_attempts` 2 -> 1.** A retry restarts the
  crawl from zero, so on a multi-hour extraction it costs a second full window
  of source-API load for little benefit. Worth raising again once the fetch can
  checkpoint and resume.
- **A burst `403` is now retried rather than fatal.** The API answers a rapid
  burst with `403 "Invalid bearer token"` rather than `429`, which the client
  was classifying as non-retryable.

### Fixed

- **`joins` is parsed recursively.** The topic YAML's `joins` block nests views
  under the view they join through, to arbitrary depth. Reading only the top
  level captured a subset (2 of 4 views in Omni's own example) and emitted
  partial source lineage without falling back. Every key at every depth is now
  collected. Thanks to Omni for confirming the shape.
- **Relationship aliases resolve locally.** `joins` names a relationship's alias
  where one is defined (`join_from_view_as`) rather than the underlying view
  (`join_from_view`). Those definitions ride in the same combined-mode payload's
  `.relationships` file, so the alias map is built from it and aliased joins
  resolve with no extra request. An alias we still cannot map falls back rather
  than dropping a table.
- **An unresolvable view name in `joins` falls back instead of dropping a table.**
  Where a relationship is aliased, `joins` names the alias rather than the
  underlying view, so it will not match a `.view` in the payload. Deriving
  locally would have emitted source lineage silently missing that table; the
  topic now falls back to the topic-detail API. A view that *does* resolve but
  carries no `table_name` is a derived view and is still skipped, not treated as
  a miss. Also de-duplicates the base view, which is normally listed in `joins`
  too, so `viewSources` matches the topic API's one-row-per-view shape.
- **A listing call that rejects `pageSize` halves and retries.** The cap is
  per-endpoint: `/v1/documents` and `/v1/models` document a max of 100, but
  `/v1/folders` documents none. On a 400 the page size halves rather than
  failing the run at the top. Suggested by Omni.
- **The extract activity could not observe its own timeout.** `fetch_metadata`
  is `async def` but called the synchronous `fetch_snapshot` directly, blocking
  the worker's event loop for the whole crawl — so no heartbeat could fire and
  the Temporal timeout was never delivered. It now runs via `asyncio.to_thread`
  with a cooperative abort so cancellation drains within one in-flight request.
- **Added `heartbeat_timeout` (5 min) and `@auto_heartbeater`** to the extract
  activity, matching the pattern used by other connectors on this SDK.
- **Removed a dead `scope` read on model records.** `/v1/models` returns
  `baseModelId, connectionId, createdAt, deletedAt, id, modelKind, name,
  updatedAt` — there is no `scope` field, so `omniV01Scope` could only ever be
  unset on models. Folders and documents are unaffected.

## [0.2.9] - 2026-07-29

Four issues surfaced by Atlan's demo-curation testing (PART-1290, PART-1355,
PART-1221, PART-1079).

### Fixed

- **PART-1290 — `OmniV01Folder` publish crash on re-run.** Folders were the
  only entity type emitted without a `relationshipAttributes` key, so the
  serializer wrote `relationshipAttributes: null` and Atlan's calculate-diff
  step choked on subsequent runs. Now emitted symmetrically with a
  `connection` relationship — also parents folders to the Omni Connection.
- **PART-1355 — Duplicate topics across shared + workbook models.** Omni's
  combined-YAML endpoint merges a workbook's shared parent into its own
  layer, so an inherited topic like `orders` was landing under 2–3
  OmniV01Model QNs (once per workbook + the shared model). Per Omni
  modeling docs, workbook topics *can* legitimately override inherited
  ones via `extends`, so we can't blindly canonicalize. Fix:
  - `client.py` — new `_overridden_topic_names(model_id)` uses
    `mode=extension` (the workbook's own YAML layer) to detect real
    overrides. Normalizes both plain (`orders.topic`) and refinement-prefixed
    (`+orders.topic`) filenames.
  - `client.py::_fetch_topics_for_model` — for WORKBOOK models, stamp
    `owningModelId=baseModelId` on inherited topics and
    `owningModelId=modelId` on overridden ones. If the extension fetch
    fails, keep the workbook as owning (fail-safe: don't canonicalize).
  - `transformer.py::_topics` — key OmniV01Topic QN off `owningModelId`,
    dedup by QN, prefer the canonical (owning==modelId) row.
  - `transformer.py::_processes_topic_to_document` — canonicalize each
    tile's `modelId` through a `(modelId, topic) -> owningModelId` lookup
    so Processes point at the canonical topic QN.
  - `transformer.py::_processes_source_to_topic` — key process QN + topic
    output on `owningModelId`, dedup by process QN. Warehouse-connection
    resolution stays on the row's original `modelId` (that's where the
    `viewSources` payload came from).
- **PART-1221 — Preflight UI shows "checks failed" cosmetically.**
  `handler.preflight_check` was returning a flat `{success, message, data}`;
  the setup UI iterates top-level keys expecting each to carry `.success`.
  Now returns the SDK's per-check shape:
  `{"connection": {success, successMessage, failureMessage}}`.
- **PART-1079 — Runtime tightening.** Removed the dead `handler.get_configmap()`
  method (opened `app/frontend/workflow.json`, which the marketplace no longer
  serves via this route — the form schema lives in marketplace-packages).
  Tightened `extract_and_transform_metadata` `start_to_close_timeout` from
  8h to 2h so hung runs surface faster.

### Added

- Client tests covering the three workbook-topic scenarios (inherited,
  overridden with `+` prefix, extension-fetch failure fallback).
- Transformer tests covering topic dedup to shared QN, override retention,
  tile canonicalization, source-process dedup, and unenumerated-topic
  fallback.
- Handler test file (new) covering the per-check preflight shape.

## [0.2.8] - 2026-06-24

**Date attribute fix.** v0.2.7 wrote `sourceUpdatedAt` as ISO-8601 strings
(`2026-05-27T19:24:23.616000+00:00`). Atlan's Atlas store requires date
attributes to be epoch milliseconds (`1782749725000`); the ISO string
failed date validation and all OmniV01* entities were rejected on create.
The Connection has no date field, which is why it created fine.

### Fixed

- `app/transformer.py` — added `_epoch_ms()` helper that converts an
  ISO-8601 string to epoch milliseconds via `datetime.fromisoformat`.
  Applied at all three `sourceUpdatedAt` sites (Model, Topic, Document).
  `None` input passes through as `None` unchanged.

## [0.2.7] - 2026-06-22

**Publishing fix.** v0.2.6 ran green but no assets landed in Atlan's
catalog: `JsonFileWriter` was writing to the root of `output_path`,
while Atlan's convert/publish step reads from a `transformed/`
subdirectory (the SDK's own convention, mirroring how `sql.py` does
`os.path.join(output_path, "transformed")`). One-line fix.

### Fixed

- `app/activities.py::extract_and_transform_metadata` — point
  `JsonFileWriter` at `os.path.join(args["output_path"], "transformed")`
  so the publish step finds the NDJSON files.

## [0.2.6] - 2026-06-05

**Connection-shape tolerance + runtime credential resolution.** Two
follow-on issues surfaced from Atlan's deeper review of v0.2.5. Patches
ready-to-apply, validated against v0.2.5 by the Atlan partner team.

### Changed

- `app/activities.py::get_workflow_args` — Connection lookup is now
  tolerant of all three shapes the platform actually delivers: the flat
  Atlan-normalized `connection_qualified_name`, the Atlas-shaped
  `attributes.qualifiedName`, and the stringified-JSON form that Argo
  parameter passing produces. Falls back across `base_args["connection"]`
  and `metadata_in["connection"]`.
- `app/activities.py::get_workflow_args` — ferries `credential_guid`
  through to the next activity but never resolves it. The return value
  is a Temporal activity result and would otherwise persist secrets in
  workflow history.
- `app/activities.py::extract_and_transform_metadata` — when a
  `credential_guid` is present and no inline credentials are provided
  (the production path), resolve `omni_base_url` / `omni_api_token`
  from `SecretStore.get_credentials(credential_guid)` immediately
  before `handler.load`. Accepts both the wire-shape `host` / `password`
  and the semantic key names from the SecretStore. Inline credentials
  (local playground) skip the SecretStore round-trip entirely.

### Added

- 7 tests covering the three Connection shapes (snake_case flat,
  stringified-JSON Atlas, `metadata.connection` JSON) and the four
  credential-resolution paths (guid ferried but not awaited in
  `get_workflow_args`, guid resolved in `extract_and_transform_metadata`,
  inline credentials skip the store, no-guid passthrough).

## [0.2.5] - 2026-06-05

**Form-field cleanup.** v0.2.4's workflow registration fix unblocked
end-to-end dispatch, but the first real run on
`marketplace-partner.atlan.com` failed in `get_workflow_args` because
the activity required `connection_epoch_ms` as a form field — and the
Atlan UI doesn't collect it (the epoch is already embedded in the
Connection's qualifiedName at `base_args["connection"]`).

### Changed

- `app/activities.py::get_workflow_args` derives `connection_epoch_ms`
  from `base_args["connection"].attributes.qualifiedName` (third segment
  of `default/omni/<epoch>/...`) before falling back to a form field.
  The form-field path remains so the local playground keeps working.
  The 13-digit validation is unchanged so malformed connections still
  fail loud.
- `app/frontend/workflow.json` — `connection_epoch_ms` is now
  `required: false` with help text noting it's auto-derived in
  production and only relevant for local runs.

### Added

- Tests covering Connection-QN derivation, Connection-QN precedence
  over a stale form field, malformed-QN fallback to the form field,
  and asset-style QNs with extra segments.

## [0.2.4] - 2026-06-04

**Workflow registration fix.** v0.2.3 resolved Test Authentication on
`marketplace-partner.atlan.com` but the first end-to-end workflow run
sat idle: Atlan's launcher dispatches workflows by the wire-level type
name `OmniMetadataExtractionWorkflow` (mirroring the SDK's
`BaseSQLMetadataExtractionWorkflow` convention), and our class was
registered under its Python symbol `WorkflowClass`. The Temporal worker
reported class-not-found and never picked up the run. Latent in every
prior image — the synchronous `/auth` route doesn't go through the
workflow registry, so Test Authentication never exercised it.

### Fixed

- `app/workflow.py:15` — override the registered name on `@workflow.defn`
  to `OmniMetadataExtractionWorkflow`. The Python class symbol
  `WorkflowClass` is unchanged so `main.py` imports and other internal
  references stay intact.

## [0.2.3] - 2026-06-02

**Auth fix, round 2.** v0.2.2 unwrapped the SDK's wrapped auth body but
`client.load_credentials` still only recognized the semantic key names
`omni_base_url` / `omni_api_token`. The Atlan UI sends wire-shape keys
`host` / `password` / `authType` through Heracles to
`POST /workflows/v1/auth`, so v0.2.2 raised `ValueError` again — surfaced
as Heracles' generic "App service returned an internal error" 400 in the
Test Authentication form on `marketplace-partner.atlan.com`. Same
PART-1112 ticket.

### Fixed

- `app/client.py::ClientClass.load_credentials` now accepts both
  credential shapes: wire (`host`, `password`, `authType`) and semantic
  (`omni_base_url`, `omni_api_token`). Wire keys are read as aliases for
  the semantic keys; `authType` is ignored (only API-key auth is
  supported). The protocol check applies to whichever base URL is
  provided.

### Added

- Tests covering the wire-shape path and the protocol check against the
  wire-shape base URL.

## [0.2.2] - 2026-05-31

**Auth fix.** v0.2.1's `/workflows/v1/auth` route raised `ValueError: Both
omni_base_url and omni_api_token are required.` on every credential load.
The Atlan SDK wraps the auth body as `{"credentials": {...}, "metadata":
{...}}` before calling `handler.load(body.model_dump())`, but `load()`
passed the outer wrapper straight to `client.load_credentials`, which
looks for `omni_base_url` at the top level — so it never found it.
Reproduced on `marketplace-partner.atlan.com` (PART-1112) across four
identical-fingerprint failures from pod `omni-7874b49895-v65xk`.

### Fixed

- `app/handler.py::HandlerClass.load` now unwraps the `credentials` key
  out of the wrapped body before forwarding to the client, mirroring the
  same logic already used in `preflight_check`. Falls back to the raw
  `args[0]` so the activities path (which passes a flat dict) keeps
  working.

## [0.2.1] - 2026-05-22

**Security fix.** v0.2.0 inadvertently shipped sensitive local files inside
the Docker image because the `COPY . .` step in the Dockerfile did not honor
`.gitignore`. Atlan partner review flagged:

- `app/.env` containing a live Omni API token bound to `peter.omniapp.co`
- `omni_entities.ndjson` — a 4.4 MB metadata snapshot of the same tenant
- `.git/` history

### Added

- `.dockerignore` — authoritative exclusion list for the Docker build context:
  `.env`/`.env.*` (except `.env.example`), `.git/`, `.venv/`, `local/`,
  `components/`, `temporal.db*`, `omni_entities.ndjson`, `*.ndjson`, Python
  caches, frontend playground assets, IDE files, `.github/`.

### Fixed

- v0.2.0 image leaked the Omni API token, a tenant metadata snapshot, and
  `.git/`. v0.2.1 builds without any of these in the layer. The leaked token
  was revoked on the Omni side; the v0.2.0 / `c95349` tags must not be
  deployed.

## [0.2.0] - 2026-05-20

Aligns the connector image with Atlan's v0 partner typedef reference, clears
the quality flags raised in the va3aeae codebase analysis, and adds the
operational hardening needed to run against real-world Omni tenants
(rate-limit honoring, progress visibility, recoverable timeouts).

Validated end-to-end against `peter.omniapp.co` on 2026-05-20: 36 models /
8915 topics / 28 documents / 32 lineage processes, no red flags from the
`scripts/inspect_dryrun.py` contract checks.

### Added

- Abstract `OmniV01` supertype (extends `BI`) plus four concrete entity
  typedefs: `OmniV01Model`, `OmniV01Topic`, `OmniV01Folder`, `OmniV01Document`.
- Three enum typedefs: `OmniV01ModelKind`, `OmniV01DocumentType`,
  `OmniV01Scope`.
- Three internal typed relationships: model→topics, model→baseModel/derived
  models, folder→documents.
- `connection_epoch_ms` workflow form field; qualified names now follow
  `default/omni/{connection_epoch_ms}/{rest}`.
- Thread-safe API rate limiter on the Omni client (default 60 rpm, exposed as
  a `rate_limit_rpm` form field). Spaces requests evenly regardless of
  `max_concurrency`.
- Honor `Retry-After` header on 429 responses; fall back to jittered
  exponential backoff if Omni doesn't send one.
- Progress logging during `fetch_snapshot` — model/document completion
  counters via `as_completed`, plus summary line on snapshot done.
- `OMNI_LOCAL_UI=1` env flag for local development. When set, the SDK's UI
  routes are mounted at `http://localhost:8000`, and `save_output_local` is
  forced on so dry-runs leave `omni_entities.ndjson` on disk for the
  `scripts/inspect_dryrun.py` validator.
- Omni Deep Pink monogram logo, inlined as a base64 data URI in
  `workflow.json` and checked in as `app/frontend/omni-logo.svg`.

### Changed

- All entity payloads map to standard `Asset.*` fields where applicable
  (`ownerUsers`, `sourceURL`, `sourceUpdatedAt`).
- Cross-references promoted from string-QN attributes to typed Atlas
  relationship edges.
- `Process` lineage entities now reference `OmniV01Topic` and `OmniV01Document`
  as inputs/outputs (Snowflake → Topic → Document chain).
- Base image upgraded to `app-runtime-base:2.8.7-6` (was the legacy
  `application-sdk:main-2.3.1`); picks up CVE remediation.
- `extract_and_transform_metadata` activity timeout raised from 20 min to 8 h
  (large-tenant runs at the 60 rpm cap can exceed 4 h).
- Typedef-registration failure now surfaces as `ERROR` (was `WARN`) so the
  silent-bad-startup mode is no longer possible.
- `get_workflow_args` now sources every form field from
  `payload`/`metadata`/`credentials`/`base_args` so it handles both the
  marketplace-packages nesting and the playground's flat layout.

### Removed

- Custom `omni_connection`, `omni_dashboard`, `omni_workbook` typedefs. Use the
  built-in `Connection` with `connectorName: "omni"` for the warehouse anchor;
  the unified `OmniV01Document` carries an `omniV01DocumentType` discriminator.
- `Asset.*`-overlapping attributes from the custom typedefs (`url`, `updatedAt`,
  `ownerId/ownerName`, custom `last_sync_*` triple).

### Fixed

- `application.start()` now passes `ui_enabled=False` in production (and `True`
  when `OMNI_LOCAL_UI=1`) so the SDK does not try to mount the empty
  `frontend/static/` stub in production while still serving the form locally.
- `snapshot["document_model_ids"]` is now a JSON-serializable `list` (was a
  `set`), unblocking any future activity-to-activity hand-off of the snapshot.
- `connection_epoch_ms` validation failure now raises
  `ApplicationError(non_retryable=True)` instead of `ValueError`, so misconfig
  fails fast without burning Temporal retries.

## [0.1.0] - 2026-03-10

Initial Harbor push (`a3aeae`). Six custom typedefs, file-output +
publish-app delivery, full Dapr + Temporal integration, source-table-to-topic
and topic-to-dashboard Process lineage.
