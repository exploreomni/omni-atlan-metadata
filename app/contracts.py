"""Typed Input/Output contracts for the Omni connector.

One ``run()`` entry point drives one ``@task`` (crawl Omni, then transform the
snapshot into Atlas entities) and the SDK's ``upload_refs`` fan-in. The output
field names are the ones the platform's publish node reads by JSONPath
(``$.extract.outputs.<field>``), so they are not free to rename.
"""

from __future__ import annotations

import json
from typing import Annotated, Any

from application_sdk.contracts.base import Input, Output
from application_sdk.contracts.types import ConnectionRef, FileReference, MaxItems
from application_sdk.credentials import CredentialMap, InlineCredentials
from application_sdk.credentials.ref import CredentialRef
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# Form and manifest layers can hand booleans over as strings, and
# bool("false") is True. A blank, "null" or "none" means the field was never
# set (a workflow saved before the field existed sends it blank), so it takes
# the default rather than reading as false.
_UNSET = ("", "null", "none")
_FALSEY = ("false", "0", "no", "off")


def to_bool(value: object, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in _UNSET:
        return default
    return text not in _FALSEY


def _optional_int(value: Any) -> Any:
    if value in ("", "null", "None"):
        return None
    return value


_DEFAULTED_NUMBERS = ("page_size", "max_concurrency", "rate_limit_rpm")


# Omni connectionId -> Atlan source-connection qualifiedName. Bounded because
# every contract field must be; an org with more warehouse connections than
# this is not one the form's free-text JSON field could express anyway.
SourceConnectionMap = Annotated[dict[str, str], MaxItems(500)]


class OmniRunInput(Input):
    """Input for the ``run()`` entry point.

    Credentials arrive on one of three channels, routed by the SDK's
    ``route_credentials``: ``omni_app_credential`` (a ``CredentialRef``),
    ``credential_guid`` (the setup form's credential widget), or inline
    ``credentials`` for in-process local runs.
    """

    workflow_id: str = ""
    credential_guid: str = ""
    omni_app_credential: CredentialRef | None = None
    credentials: InlineCredentials = Field(default_factory=list)
    connection: ConnectionRef = Field(default_factory=ConnectionRef)

    page_size: int = Field(default=50, ge=1)
    max_pages: int | None = None
    max_concurrency: int = Field(default=10, ge=1)
    rate_limit_rpm: int = Field(default=60, ge=1)
    # Default True: on a large org most WORKBOOK models are ephemeral sessions
    # Omni creates on its own and are not worth crawling.
    crawl_only_content_backed_workbooks: bool = True
    # The form sends this as free-text JSON; an empty string means "no
    # source-side lineage".
    atlan_source_connection_map: str = ""

    _coerce_max_pages = field_validator("max_pages", mode="before")(_optional_int)

    @model_validator(mode="before")
    @classmethod
    def _blank_numbers_take_defaults(cls, data: Any) -> Any:
        # A cleared form field, or an older config without the key, arrives as
        # an empty string or "null". Treat it as unset rather than fail the run.
        if isinstance(data, dict):
            blank = ("", "null", "None", None)
            data = {
                k: v
                for k, v in data.items()
                if not (k in _DEFAULTED_NUMBERS and v in blank)
            }
        return data

    @field_validator("connection", mode="before")
    @classmethod
    def _parse_connection(cls, value: object) -> object:
        # Workflow parameters can arrive as strings, so the connection widget's
        # object may be delivered as JSON text. An unparseable string is passed
        # through for pydantic to reject with its own error.
        if isinstance(value, str):
            if not value.strip():
                return {}
            try:
                return json.loads(value)
            except ValueError:
                return value
        return value

    @field_validator("crawl_only_content_backed_workbooks", mode="before")
    @classmethod
    def _coerce_bool(cls, value: object) -> bool:
        return to_bool(value, True)


class OmniRunOutput(Output):
    """Output of the ``run()`` entry point, read by the publish node."""

    transformed_data_prefix: str = ""
    connection_qualified_name: str = ""
    publish_state_prefix: str = ""
    current_state_prefix: str = ""
    # The Atlan connections publish may resolve warehouse lineage against.
    # Empty means publish discovers them from the refs' connector types.
    ars_lookup_connection_qns: Annotated[list[str], MaxItems(500)] = Field(
        default_factory=list
    )
    entity_count: int = 0
    # Warehouse lineage sent to publish to resolve, and anything the worker
    # could see wrong with it. Publish's own drops are not visible here.
    source_lineage_processes: int = 0
    source_lineage_inputs: int = 0
    warnings: Annotated[list[str], MaxItems(20)] = Field(default_factory=list)


class ExtractTransformInput(Input):
    """Input for ``extract_and_transform``."""

    credential_ref: CredentialRef | None = None
    inline_credentials: CredentialMap = Field(default_factory=dict)
    rate_limit_rpm: int = 60
    connection_epoch_ms: str = ""
    page_size: int = 50
    max_pages: int | None = None
    max_concurrency: int = 10
    crawl_only_content_backed_workbooks: bool = True
    atlan_source_connection_map: SourceConnectionMap = Field(default_factory=dict)
    # Where the crawl saves finished models so a retried attempt can resume.
    # Empty turns checkpointing off.
    checkpoint_prefix: str = ""


class TransformedFile(BaseModel):
    """One file the transform wrote: ``<typeName>/result-0.json``, or
    ``resolvable/0.json`` when ``type_name`` is ``"resolvable"``."""

    model_config = ConfigDict(frozen=True)

    type_name: str = ""
    record_count: int = 0
    file: FileReference | None = None


class ExtractTransformOutput(Output):
    """Output of ``extract_and_transform``: one file per emitted typeName."""

    files: Annotated[list[TransformedFile], MaxItems(50)] = Field(
        default_factory=list
    )
    entity_count: int = 0
    # Swallowed-error tallies by category, kept in the task result so a run
    # that reports success but lost most of its topics is visible from the
    # workflow history, not only from the worker log.
    fetch_failures: Annotated[dict[str, int], MaxItems(32)] = Field(
        default_factory=dict
    )
    forbidden_models_total: int = 0
    source_lineage_processes: int = 0
    source_lineage_inputs: int = 0
    warnings: Annotated[list[str], MaxItems(20)] = Field(default_factory=list)


class DeleteCheckpointInput(Input):
    """Input for ``delete_checkpoint``."""

    prefix: str = ""


class DeleteCheckpointOutput(Output):
    """Output of ``delete_checkpoint``."""

    deleted: int = 0
