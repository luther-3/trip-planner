"""Strict wire models for mobile trip listings and immutable snapshots."""

from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from .schemas import TripPlan
from .ticket import TicketReleaseRule


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MobileTripItem(_StrictModel):
    trip_id: UUID
    trip_version_id: UUID
    version_no: int = Field(ge=1)
    plan_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    city: str
    start_date: date
    end_date: date
    updated_at: datetime


class MobileTripList(_StrictModel):
    server_id: UUID
    items: list[MobileTripItem]
    total: int = Field(ge=0)
    offset: int = Field(ge=0)
    limit: int = Field(ge=1, le=100)


ChecklistState = Literal[
    "disabled", "absent", "pending", "ready", "partial", "stale", "failed"
]


class MobileReadinessEvidence(_StrictModel):
    title: str | None
    excerpt: str | None
    authority: str
    captured_at: datetime
    valid_until: datetime | None


class MobileReadinessItem(_StrictModel):
    id: str
    title: str
    description: str
    target_label: str
    domain: Literal["audit", "restaurant", "ticket", "manual"]
    action_type: Literal[
        "reservation",
        "ticket_purchase",
        "identity_prepare",
        "requirement_check",
        "document_prepare",
        "other",
    ]
    severity: Literal["blocking", "important", "info"]
    progress: Literal["pending", "completed", "dismissed", "stale"]
    official_open_at: datetime | None
    official_deadline: datetime | None
    suggested_check_at: datetime | None
    deadline_kind: Literal["none", "official", "suggested"]
    trusted_url: str | None
    materials: list[str]
    user_note: str | None
    user_due_at: datetime | None
    evidence: list[MobileReadinessEvidence]


class MobileReadinessSection(_StrictModel):
    state: ChecklistState
    run_id: str | None
    trip_version_id: UUID | None
    plan_hash: str | None
    captured_at: datetime | None
    items: list[MobileReadinessItem]


class MobileTicketEvidence(_StrictModel):
    title: str | None
    excerpt: str | None
    authority: str
    source_url: str | None
    captured_at: datetime
    valid_until: datetime | None
    is_stale: bool


class MobileTicketItem(_StrictModel):
    id: str
    target_label: str
    visit_date: date
    requirement: Literal[
        "not_required",
        "free_reservation",
        "timed_reservation",
        "paid_ticket",
        "on_site",
        "unknown",
        "conflict",
    ]
    real_name_status: Literal["required", "not_required", "unknown", "conflict"]
    release_rule: TicketReleaseRule
    official_open_at: datetime | None
    official_deadline: datetime | None
    suggested_check_at: datetime | None
    official_url: str | None
    materials: list[str]
    ticket_price_text: str | None
    rule_text: str | None
    status: Literal["confirmed", "unknown", "conflict", "unavailable"]
    checked_at: datetime
    valid_until: datetime | None
    evidence: list[MobileTicketEvidence]


class MobileTicketSection(_StrictModel):
    state: ChecklistState
    run_id: str | None
    trip_version_id: UUID | None
    plan_hash: str | None
    captured_at: datetime | None
    items: list[MobileTicketItem]


class MobileHotelSelection(_StrictModel):
    status: Literal["user_selected"]
    name: str
    property_id: str
    source_version_id: UUID


class MobileSnapshotPayload(_StrictModel):
    schema_version: Literal[1]
    server_id: UUID
    trip_id: UUID
    trip_version_id: UUID
    version_no: int = Field(ge=1)
    plan_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    trip_created_at: datetime
    exported_at: datetime
    plan: TripPlan
    hotel_selection: MobileHotelSelection | None
    readiness: MobileReadinessSection
    tickets: MobileTicketSection


class MobileSnapshotWire(_StrictModel):
    schema_version: Literal[1]
    payload_json: str
    payload_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
