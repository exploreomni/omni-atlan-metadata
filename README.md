# Omni Connector App

Atlan custom connector that crawls metadata from [Omni Analytics](https://omni.co) and syncs it into the Atlan catalog.

## What this connector does

- Authenticates to Omni REST APIs using an API token.
- Extracts **connections**, **models**, **folders**, and **documents** (dashboards and workbooks).
- Enumerates **topics** from each model's YAML and enriches them via `GET /v1/models/{modelId}/topic/{topicName}` to capture base-view identity, joined views, dimensions, and measures used for downstream lineage.
- Resolves each dashboard's per-tile topics via `queryPresentations[].topicName` from the document detail API.
- Emits entities of the Omni custom types (1 abstract supertype + 4 concrete types + 3 enums + 3 relationships, defined in `app/typedefs.py`). The platform provisions these typedefs on each tenant; the app does not register them.
- Emits Atlan `Process` entities for **Topic → Document** lineage and (when configured) **Source Table → Topic** lineage so the relationships render in Atlan's lineage graph.
- Transforms extracted metadata into Atlan entities and hands them to Atlan's publish step, which creates, updates and deletes assets so the catalog matches what Omni returned in the run.

## Asset type hierarchy

Aligned with Atlan's partner typedef reference v0 (2026-05-15). All four concrete Omni types extend an abstract `OmniV01` supertype, which in turn extends Atlan's built-in BI supertype:

```
Asset → Catalog → BI → OmniV01 (abstract)
                       ├── OmniV01Model     — a model / dataset; references upstream Connection,
                       │                       may inherit from a base Model
                       │   └── OmniV01Topic — presentation projection backed by warehouse tables
                       ├── OmniV01Folder    — organizational hierarchy node
                       └── OmniV01Document  — dashboard OR workbook
                                              (omniV01DocumentType discriminator: DASHBOARD | WORKBOOK)
```

The Omni instance itself is represented by the built-in Atlan `Connection` type with `connectorName: "omni"` — no custom connection type. The previously-shipped `omni_connection`, `omni_dashboard`, and `omni_workbook` custom types are retired.

Cross-references between Omni assets (`OmniV01Model.connection`, `OmniV01Topic.model`, `OmniV01Model.baseModel`, `OmniV01Document.folder`) are emitted as **typed Atlas relationship edges**, not string-QN attributes — so Atlan's lineage graph and SDK traversal work out of the box.

### Qualified name convention

All entities use the standard partner-connector pattern:

```
default/omni/{connection_epoch_ms}/{rest}
```

where `{connection_epoch_ms}` is the 13-digit creation timestamp of the Atlan-side Omni Connection, read from the connection's own qualifiedName. Example: `default/omni/1747156800000/model/3f24abc1.../topic/trades_enriched`.

### Model filtering

Not all Omni models are synced to Atlan:

- **SCHEMA** models are excluded — these mirror raw database schema and are not authored artifacts.
- **WORKBOOK** models are only included if they back a saved document. Omni creates an ephemeral WORKBOOK model each time a user opens a workbook session; these are excluded unless the workbook has been saved. The connector determines this by calling `GET /v1/documents/{identifier}` for each document and matching the returned `modelId`.
- **SHARED** models are always included.

## Lineage

The connector emits Atlan `Process` entities so lineage edges render in Atlan's graph view. Two kinds:

- **Topic → Document** — one Process per unique (topic, document) pair. Inputs are pulled from the document detail's `queryPresentations[].topicName`, deduped per document. `inputs: [OmniV01Topic]`, `outputs: [OmniV01Document]`. Always emitted; no extra config required.
- **Source Table → Topic** — one Process per topic, with one input per backing view (base + joined). Each input is a lookup that Atlan's publish step resolves against the warehouse connector's assets (ARS): the connector type comes from the connection named in `atlan_source_connection_map`, and the database, schema and table come from the topic API's `catalog`/`schema`/`table_name`, in the source's own case. A Table, View or MaterialisedView may match; only live assets match, and a table with no match is dropped from the edge. When a view has no `catalog` (single-database connectors like Postgres), the Omni connection's `database` is used. These Processes are written to `transformed/resolvable/`, which publish resolves first. `outputs: [OmniV01Topic]`. **Disabled by default**; enable by setting `atlan_source_connection_map`.

`Process` is Atlan's built-in supertype, so no custom typedef is registered for it. Every lineage Process carries the Omni `connectionQualifiedName`, so it is removed with its connection. A source-table Process whose every input misses is dropped, so lineage appears once the warehouse has been crawled into Atlan.

## App structure

Built on Atlan Application SDK v3: one `App` class whose `run()` crawls Omni,
transforms the snapshot and hands the result to the publish step.

```
main.py                        # Local entry point (run_dev_combined)
contract/app.pkl               # Source of the setup form, credential form, manifest
                               # and app.yaml; regenerate with `uv run poe generate`
atlan.yaml                     # Hand-maintained (see the comment at its top)
app/
  omni_app.py                  # OmniApp: run() + the crawl-and-transform task
  checkpoint.py                # Saves crawl progress so a retry resumes
  contracts.py                 # Typed Input/Output contracts
  credentials.py               # Normalises inbound credential shapes
  handler.py                   # Test auth + preflight for the setup form
  client.py                    # Omni REST API client (concurrent N+1 mitigation)
  transformer.py               # Raw Omni data → Atlan entity dicts (OmniV01* shape)
  typedefs.py                  # Reference definitions of the Omni typedefs
  generated/                   # Generated from contract/app.pkl; do not edit
scripts/
  inspect_dryrun.py            # Validate NDJSON output against the typedef contract
tests/
  test_client.py               # Omni API client
  test_transformer.py          # Transformer
  test_omni_app.py             # App, contracts and credential handling
  test_handler.py              # Test auth + preflight
  test_resume.py               # Resuming a crawl after a failed attempt
```

### Retries and resuming

The crawl task gets up to 3 attempts of at most 8 hours each, capped at 22
hours in total (the workflow allows 24 for the step). A retry does not start
over. Every 2 minutes the crawl saves the models it has finished to object
storage, under the run's `crawl-checkpoint/` prefix, and the next attempt
restores those models instead of fetching them again. Listings and document
details are always fetched fresh, so a model deleted between attempts is not
restored. Only a model whose crawl was complete is restored. A model that lost
anything to a failure a retry could fix (its YAML, a topic's detail, the
override probe, or a 403 that may have been a burst refusal) is fetched again.
A 403 counts as permanent only when Omni's body says the token has no
permission.

Errors that will repeat on a retry (a rejected token, a permanent 403, a bad
request) fail the run on the first attempt.

## Local development

### Prerequisites

- Python 3.11+
- [uv](https://github.com/astral-sh/uv)
- [Pkl](https://pkl-lang.org) — only to regenerate contract artifacts

### Install dependencies

```bash
uv sync --all-groups
```

### Run the app

```bash
uv run python main.py
```

This starts the HTTP handler and worker in one process, with an in-process
workflow runtime and in-process secret, state and object stores. No Dapr or
Temporal CLI is needed. The server listens on http://localhost:8000.

### Run tests

```bash
uv run pytest tests/ -v
```

### Regenerate contract artifacts

```bash
uv run poe generate
```

### Inspect a dry-run output

```bash
python scripts/inspect_dryrun.py <transformed>/OmniV01Model/result-0.json
```

Validates that all entities match the OmniV01 typedef contract — type names, qualified-name prefix, required discriminators (`omniV01DocumentType`, `omniV01ModelKind`), Process I/O typing, and no regressions to retired snake_case type names. Exits non-zero on red flags so it can gate CI.

## Configuration

Credential (stored under `atlan-connectors-omni`):

| Field | Description |
|-------|-------------|
| `host` | Omni API base URL, e.g. `https://your-org.omniapp.co/api` |
| `password` | Omni organization API key |
| `extra.verify_ssl` | Optional. TLS verification stays on unless this is explicitly `false`, `0`, `no` or `off`. |
| `extra.timeout_seconds` | Optional HTTP timeout in seconds; blank means the default, `30`. |

Setup form:

| Field | Default | Description |
|-------|---------|-------------|
| `connection` | — | The Atlan connection; its qualifiedName anchors every asset under `default/omni/{epoch_ms}/...` |
| `page_size` | `50` | Records per API page |
| `max_concurrency` | `10` | Max in-flight per-model-YAML + per-document-detail fetches |
| `rate_limit_rpm` | `60` | Per-minute request cap for Omni's API |
| `crawl_only_content_backed_workbooks` | `true` | Skip the temporary WORKBOOK models Omni creates for open sessions. Turn off only if named workbooks are missing from `/v1/documents`. |
| `atlan_source_connection_map` | empty | JSON object mapping Omni connection IDs to Atlan source-database connection qualifiedNames, e.g. `{"omni-conn-id": "default/snowflake/1700000000"}`. When set, the connector emits Source-Table → Topic lineage, resolved at publish time; the mapped connection supplies the warehouse connector type, and publish only looks in the mapped connections. If two mapped connections of the same type hold the same database, schema and table, a topic may link to either. Database-agnostic. |

## Deployment to Atlan

The image builds on `registry.atlan.com/public/app-runtime-base:3`, whose CLI
starts the app from `ATLAN_APP_MODULE` (set in the Dockerfile).

```bash
docker build -t omni-connector .
```

Native execution is enabled per app Version and released one tenant at a time;
never by setting `execution_mode` on the app itself, which applies to every
tenant at once. A tenant still on the Argo package must stay on a v2 image: its
template starts a workflow type this image does not register.
