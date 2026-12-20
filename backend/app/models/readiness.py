"""Strict, producer-neutral contracts for versioned trip readiness."""

from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ReadinessRunStatus(StrEnum):
    QUEUED = "queued"; RUNNING = "running"; READY = "ready"; PARTIAL = "partial"
    FAILED = "failed"; CANCELLED = "cancelled"; STALE = "stale"


class ReadinessOrigin(StrEnum):
    SYSTEM = "system"; USER = "user"


class ReadinessDomain(StrEnum):
    AUDIT = "audit"; RESTAURANT = "restaurant"; TICKET = "ticket"; MANUAL = "manual"


class ReadinessActionType(StrEnum):
    RESERVATION = "reservation"; TICKET_PURCHASE = "ticket_purchase"
    IDENTITY_PREPARE = "identity_prepare"; REQUIREMENT_CHECK = "requirement_check"
    DOCUMENT_PREPARE = "document_prepare"; OTHER = "other"


class ReadinessSeverity(StrEnum):
    BLOCKING = "blocking"; IMPORTANT = "important"; INFO = "info"


class ReadinessProgress(StrEnum):
    PENDING = "pending"; COMPLETED = "completed"; DISMISSED = "dismissed"; STALE = "stale"


class ReadinessEventType(StrEnum):
    COMPLETE = "complete"; DISMISS = "dismiss"; REOPEN = "reopen"


class ReadinessDeadlineKind(StrEnum):
    NONE = "none"; OFFICIAL = "official"; SUGGESTED = "suggested"


class ReadinessEvidenceKind(StrEnum):
    AUDIT_FINDING = "audit_finding"; AUDIT_BOOKING = "audit_booking"
    AUDIT_EVIDENCE = "audit_evidence"; KNOWLEDGE_CLAIM = "knowledge_claim"
    OFFICIAL_PAGE = "official_page"; USER = "user"


class ReadinessAuthority(StrEnum):
    OFFICIAL = "official"; PROFESSIONAL = "professional"; USER_CONFIRMED = "user_confirmed"
    KNOWLEDGE = "knowledge"; USER = "user"


class ReadinessEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_kind: ReadinessEvidenceKind
    source_ref: str = Field(min_length=1, max_length=500)
    authority: ReadinessAuthority
    title: str | None = Field(default=None, max_length=300)
    excerpt: str | None = Field(default=None, max_length=2000)
    fact_snapshot: dict[str, Any] = Field(default_factory=dict)
    captured_at: datetime
    valid_until: datetime | None = None
    content_hash: str = Field(min_length=1, max_length=128)


class ReadinessProposal(BaseModel):
    """A candidate action; only policy-validated proposals may be persisted."""
    model_config = ConfigDict(extra="forbid")
    action_key_parts: list[str] = Field(min_length=7)
    domain: ReadinessDomain
    action_type: ReadinessActionType
    target_kind: str = Field(min_length=1, max_length=64)
    target_pointer: str = Field(min_length=1, max_length=500)
    target_label: str = Field(min_length=1, max_length=200)
    target_hash: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=300)
    description: str = Field(min_length=1, max_length=4000)
    severity: ReadinessSeverity
    official_open_at: datetime | None = None
    official_deadline: datetime | None = None
    suggested_check_at: datetime | None = None
    trusted_url: str | None = None
    materials: list[str] = Field(default_factory=list, max_length=50)
    source_rule: str = Field(min_length=1, max_length=100)
    source_rule_version: str = Field(min_length=1, max_length=50)
    evidence: list[ReadinessEvidence] = Field(default_factory=list)


class ReadinessAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str; readiness_run_id: str; action_key: str
    origin: ReadinessOrigin; domain: ReadinessDomain; action_type: ReadinessActionType
    target_kind: str; target_pointer: str; target_label: str; target_hash: str
    title: str; description: str; severity: ReadinessSeverity
    official_open_at: datetime | None = None
    official_deadline: datetime | None = None; suggested_check_at: datetime | None = None
    deadline_kind: ReadinessDeadlineKind = ReadinessDeadlineKind.NONE
    trusted_url: str | None = None; materials: list[str] = Field(default_factory=list)
    source_rule: str; source_rule_version: str; created_at: datetime
