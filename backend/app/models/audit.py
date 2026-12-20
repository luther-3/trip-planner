"""Strict transport/domain contracts for itinerary audits."""

from enum import StrEnum
from typing import Any
from pydantic import BaseModel, ConfigDict, Field


class AuditRunStatus(StrEnum):
    QUEUED = "queued"; RUNNING = "running"; COMPLETED = "completed"; PARTIAL = "partial"; FAILED = "failed"; CANCELLED = "cancelled"

class FindingStatus(StrEnum):
    CONFIRMED = "confirmed"; RISK = "risk"; CONFLICT = "conflict"; UNKNOWN = "unknown"; UNAVAILABLE = "unavailable"

class FindingSeverity(StrEnum):
    INFO = "info"; WARNING = "warning"; BLOCKING = "blocking"

class TargetKind(StrEnum):
    TRIP = "trip"; DAY = "day"; ATTRACTION = "attraction"; LEG = "leg"; BOOKING = "booking"

class EvidenceSourceKind(StrEnum):
    KNOWLEDGE_CLAIM = "knowledge_claim"; AMAP_POI = "amap_poi"; AMAP_ROUTE = "amap_route"; OFFICIAL_PAGE = "official_page"

class AuthorityLevel(StrEnum):
    OFFICIAL = "official"; PROFESSIONAL = "professional"; USER_CONFIRMED = "user_confirmed"; KNOWLEDGE = "knowledge"

class RequirementStatus(StrEnum):
    NOT_REQUIRED = "not_required"; REQUIRED = "required"; UNKNOWN = "unknown"; UNAVAILABLE = "unavailable"

class ReservationType(StrEnum):
    FREE_RESERVATION = "free_reservation"; TIMED_ENTRY = "timed_entry"; TICKET_PURCHASE = "ticket_purchase"; ON_SITE = "on_site"; UNKNOWN = "unknown"

class SuggestionKind(StrEnum):
    REMOVE_ATTRACTION = "remove_attraction"; MANUAL_ACTION = "manual_action"

class SourceAttemptStatus(StrEnum):
    SUCCEEDED = "succeeded"; NOT_CONFIGURED = "not_configured"; NOT_FOUND = "not_found"; TIMEOUT = "timeout"; REJECTED = "rejected"; RATE_LIMITED = "rate_limited"; FAILED = "failed"


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AuditRun(StrictModel):
    id: str; trip_id: str; trip_version_id: str; trip_version_no: int = Field(gt=0)
    plan_hash: str; status: AuditRunStatus; idempotency_key_hash: str; request_hash: str
    config_snapshot: dict[str, Any]; cancel_requested: bool = False; previous_run_id: str | None = None
    summary_json: dict[str, Any] | None = None; error_code: str | None = None; error_message: str | None = None
    created_at: str; started_at: str | None = None; finished_at: str | None = None; updated_at: str


class Finding(StrictModel):
    id: str; audit_run_id: str; rule_code: str = Field(pattern=r"^[A-Za-z0-9_.-]+$")
    target_kind: TargetKind; target_pointer: str; target_label: str = Field(max_length=200)
    target_hash: str; status: FindingStatus; severity: FindingSeverity; message: str
    details_json: dict[str, Any]; checked_at: str; error_code: str | None = None


class EvidenceRef(StrictModel):
    id: str; finding_id: str; source_kind: EvidenceSourceKind; authority_level: AuthorityLevel
    source_ref: str = Field(max_length=500); source_url: str | None = None; title: str | None = Field(default=None, max_length=300)
    excerpt: str | None = Field(default=None, max_length=2000); fact_json: dict[str, Any]
    captured_at: str; valid_until: str | None = None; content_hash: str; is_stale: bool = False


class SourceAttempt(StrictModel):
    id: str; audit_run_id: str; provider: str; purpose: str; target_pointer: str
    status: SourceAttemptStatus; attempt_no: int = Field(gt=0); error_code: str | None = None
    error_message: str | None = Field(default=None, max_length=500); started_at: str; finished_at: str | None = None


class PatchSuggestion(StrictModel):
    id: str; audit_run_id: str; finding_id: str; kind: SuggestionKind; summary: str; rationale: str
    base_plan_hash: str; operations_json: list[dict[str, Any]] = Field(default_factory=list); created_at: str


class BookingReadiness(StrictModel):
    id: str; audit_run_id: str; finding_id: str | None = None; target_pointer: str
    requirement_status: RequirementStatus; reservation_type: ReservationType; official_url: str | None = None
    release_time_text: str | None = None; real_name_required: bool | None = None; deadline_text: str | None = None; checked_at: str
