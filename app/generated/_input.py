# AUTO-GENERATED from contract/app.pkl — DO NOT EDIT MANUALLY.
# To regenerate: pkl eval -m . contract/app.pkl
from __future__ import annotations

from typing import ClassVar

from application_sdk.credentials.ref import CredentialRef
from application_sdk.templates.contracts import ExtractionInput


class AppInputContract(ExtractionInput):
    _config_hash_exclude: ClassVar[set[str]] = {
        "output_dir",
        "checkpoint_dir",
        "load_to_atlan",
        "publish_dry_run",
    }

    page_size: int = 50
    """Records per page when calling Omni's list endpoints. Default 50."""
    max_concurrency: int = 10
    """Concurrent workers for per-model YAML and per-document detail fetches. The rate limit below still applies. Default 10."""
    rate_limit_rpm: int = 60
    """Per-minute request cap for Omni's API. Lower it if your Omni org has a tighter limit. Default 60."""
    crawl_only_content_backed_workbooks: bool = True
    """Default on. Skips the temporary WORKBOOK models Omni creates for open sessions, which on a large org outnumber real workbooks 100 to 1. Turn off only if named workbooks in your org are missing from /v1/documents."""
    atlan_source_connection_map: str = ""
    """JSON object mapping an Omni connectionId to an Atlan source-connection qualifiedName, for warehouse → Omni topic lineage. Leave empty to skip source-side lineage."""
    preflight_check: str = ""
    omni_app_credential: CredentialRef | None = None
    output_dir: str = ""
    """Directory for output JSONL files."""
    checkpoint_dir: str = ""
    """Directory for checkpoint database. If provided, enables incremental extraction."""
    load_to_atlan: bool = True
    """If True, load extracted metadata to Atlan via publish-app."""
    publish_dry_run: bool = False
    """When True, skip the Atlas publish step (executor_enabled=False)."""
