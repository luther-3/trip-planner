"""Strict M2 wire, notebook and durable-receipt models."""

from datetime import datetime
import re
from typing import Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)


MAX_SAFE_REVISION = 9_007_199_254_740_991
MAX_NOTEBOOK_ENTRIES = 500
MAX_NOTEBOOK_PAYLOAD_BYTES = 1024 * 1024
_ISO_TIMESTAMP = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _require_aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp_requires_timezone")
    return value


def _require_timestamp_string(value: object) -> object:
    if not isinstance(value, str) or not _ISO_TIMESTAMP.fullmatch(value):
        raise ValueError("timestamp_must_be_iso_string")
    return value


def _require_schema_version_one(value: object) -> object:
    if type(value) is not int or value != 1:
        raise ValueError("schema_version_must_be_integer_one")
    return value


class MobileNotebookAnchor(_StrictModel):
    kind: Literal["trip", "readiness"]
    target_id: StrictStr = Field(min_length=1, max_length=128)
    label: StrictStr = Field(max_length=300)


class MobileNotebookEntry(_StrictModel):
    id: UUID
    kind: Literal["note", "todo"]
    text: StrictStr = Field(max_length=4000)
    completed: StrictBool
    deleted: StrictBool
    revision: StrictInt = Field(ge=1, le=MAX_SAFE_REVISION)
    created_at: datetime
    updated_at: datetime
    source_trip_version_id: UUID
    source_plan_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    anchor: MobileNotebookAnchor

    _created_at_string = field_validator("created_at", "updated_at", mode="before")(
        _require_timestamp_string
    )
    _created_at_aware = field_validator("created_at")(_require_aware)
    _updated_at_aware = field_validator("updated_at")(_require_aware)

    @model_validator(mode="after")
    def validate_entry_shape(self):
        if self.kind == "note" and self.completed:
            raise ValueError("note_cannot_be_completed")
        if self.anchor.kind == "readiness" and self.kind != "todo":
            raise ValueError("readiness_anchor_requires_todo")
        return self


class MobileNotebook(_StrictModel):
    schema_version: Literal[1]
    notebook_id: UUID
    server_id: UUID
    trip_id: UUID
    revision: StrictInt = Field(ge=1, le=MAX_SAFE_REVISION)
    updated_at: datetime
    entries: list[MobileNotebookEntry] = Field(max_length=MAX_NOTEBOOK_ENTRIES)

    _schema_version_int = field_validator("schema_version", mode="before")(
        _require_schema_version_one
    )
    _updated_at_string = field_validator("updated_at", mode="before")(
        _require_timestamp_string
    )
    _updated_at_aware = field_validator("updated_at")(_require_aware)

    @model_validator(mode="after")
    def validate_entry_identities(self):
        entry_ids: set[UUID] = set()
        active_readiness_anchors: set[tuple[UUID, str, str]] = set()
        for entry in self.entries:
            if entry.id in entry_ids:
                raise ValueError("duplicate_entry_id")
            entry_ids.add(entry.id)
            if entry.revision > self.revision:
                raise ValueError("entry_revision_exceeds_notebook_revision")
            if entry.anchor.kind == "trip":
                if entry.anchor.target_id != str(self.trip_id):
                    raise ValueError("trip_anchor_must_target_notebook_trip")
                continue
            if not entry.deleted:
                anchor = (
                    entry.source_trip_version_id,
                    entry.source_plan_hash,
                    entry.anchor.target_id,
                )
                if anchor in active_readiness_anchors:
                    raise ValueError("duplicate_active_readiness_anchor")
                active_readiness_anchors.add(anchor)
        return self


class MobileNotebookWire(_StrictModel):
    schema_version: Literal[1]
    payload_json: StrictStr
    payload_sha256: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")

    _schema_version_int = field_validator("schema_version", mode="before")(
        _require_schema_version_one
    )


class MobileNotebookReceipt(_StrictModel):
    schema_version: Literal[1]
    receipt_id: UUID
    server_id: UUID
    trip_id: UUID
    notebook_id: UUID
    revision: StrictInt = Field(ge=1, le=MAX_SAFE_REVISION)
    payload_sha256: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    received_at: datetime
    status: Literal["stored"]

    _schema_version_int = field_validator("schema_version", mode="before")(
        _require_schema_version_one
    )
    _received_at_string = field_validator("received_at", mode="before")(
        _require_timestamp_string
    )
    _received_at_aware = field_validator("received_at")(_require_aware)
