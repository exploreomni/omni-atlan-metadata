# Generated from contract/app.pkl via contract-toolkit. DO NOT EDIT.
# Regenerate with: pkl eval -m . contract/app.pkl
from __future__ import annotations

from application_sdk.testing.e2e.substitutions import MustacheSubstitutions
from pydantic import Field


class OmniAppMustacheSubstitutions(MustacheSubstitutions):
    page_size: int = Field(default=50, alias="{{page_size}}")
    max_concurrency: int = Field(default=10, alias="{{max_concurrency}}")
    rate_limit_rpm: int = Field(default=60, alias="{{rate_limit_rpm}}")
    crawl_only_content_backed_workbooks: bool = Field(
        default=True,
        alias="{{crawl_only_content_backed_workbooks}}",
    )
    atlan_source_connection_map: str = Field(
        default="",
        alias="{{atlan_source_connection_map}}",
    )
    preflight_check: str = Field(default="", alias="{{preflight-check}}")
