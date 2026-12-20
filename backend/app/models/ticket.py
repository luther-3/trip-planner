"""Evidence-bound ticket contracts.

Ticket facts are deliberately separate from planner estimates.  Candidates are
untrusted proposals; only deterministic policy output may become a TicketItem.
"""
from datetime import date, datetime
from enum import StrEnum
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, model_validator


class TicketRunStatus(StrEnum):
    QUEUED = "queued"; RUNNING = "running"; REVIEW_REQUIRED = "review_required"
    READY = "ready"; PARTIAL = "partial"; FAILED = "failed"; CANCELLED = "cancelled"; STALE = "stale"


class TicketRequirement(StrEnum):
    NOT_REQUIRED = "not_required"; FREE_RESERVATION = "free_reservation"
    TIMED_RESERVATION = "timed_reservation"; PAID_TICKET = "paid_ticket"
    ON_SITE = "on_site"; UNKNOWN = "unknown"; CONFLICT = "conflict"


class RealNameStatus(StrEnum):
    REQUIRED = "required"; NOT_REQUIRED = "not_required"; UNKNOWN = "unknown"; CONFLICT = "conflict"


class ReleaseRuleKind(StrEnum):
    NONE = "none"; FIXED_DATETIME = "fixed_datetime"
    ROLLING_ADVANCE_DAYS = "rolling_advance_days"; DAILY_TIME_UNKNOWN_DATE = "daily_time_unknown_date"
    UNKNOWN = "unknown"


class TicketEvidenceAuthority(StrEnum):
    OFFICIAL = "official"; USER_CONFIRMED = "user_confirmed"; PROFESSIONAL = "professional"; KNOWLEDGE = "knowledge"


class TicketEvidenceSourceKind(StrEnum):
    OFFICIAL = "official"; USER_CONFIRMED = "user_confirmed"; PROFESSIONAL = "professional"
    KNOWLEDGE = "knowledge"; AUDIT = "audit"


class TicketItemStatus(StrEnum):
    CONFIRMED = "confirmed"; UNKNOWN = "unknown"; CONFLICT = "conflict"; UNAVAILABLE = "unavailable"


class TicketIssueKind(StrEnum):
    IDENTITY = "identity"; REQUIREMENT_CONFLICT = "requirement_conflict"
    RELEASE_RULE_CONFLICT = "release_rule_conflict"; EVIDENCE_INVALID = "evidence_invalid"
    OFFICIAL_SOURCE_MISSING = "official_source_missing"


class TicketIssueStatus(StrEnum):
    OPEN = "open"; RESOLVED = "resolved"; REJECTED = "rejected"


class TicketSourceAttemptStatus(StrEnum):
    SUCCEEDED = "succeeded"; NOT_CONFIGURED = "not_configured"; NOT_FOUND = "not_found"
    TIMEOUT = "timeout"; REJECTED = "rejected"; RATE_LIMITED = "rate_limited"; FAILED = "failed"


class TicketReleaseRule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: ReleaseRuleKind
    fixed_datetime: datetime | None = None
    advance_days: int | None = Field(default=None, ge=0, le=365)
    daily_time: str | None = Field(default=None, pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    timezone: str = "Asia/Shanghai"

    @model_validator(mode="after")
    def timezone_and_shape(self):
        if self.timezone != "Asia/Shanghai":
            raise ValueError("ticket timezone must be Asia/Shanghai")
        if self.kind is ReleaseRuleKind.FIXED_DATETIME and self.fixed_datetime is None:
            raise ValueError("fixed release rule requires fixed_datetime")
        if self.kind is ReleaseRuleKind.FIXED_DATETIME and (self.advance_days is not None or self.daily_time is not None):
            raise ValueError("fixed release rule cannot include rolling fields")
        if self.kind is ReleaseRuleKind.ROLLING_ADVANCE_DAYS and (self.advance_days is None or self.daily_time is None):
            raise ValueError("rolling release rule requires advance_days and daily_time")
        if self.kind is ReleaseRuleKind.ROLLING_ADVANCE_DAYS and self.fixed_datetime is not None:
            raise ValueError("rolling release rule cannot include fixed_datetime")
        if self.kind is ReleaseRuleKind.DAILY_TIME_UNKNOWN_DATE and self.daily_time is None:
            raise ValueError("daily release rule requires daily_time")
        if self.kind is ReleaseRuleKind.DAILY_TIME_UNKNOWN_DATE and (self.fixed_datetime is not None or self.advance_days is not None):
            raise ValueError("daily release rule cannot include fixed or rolling fields")
        if self.kind in (ReleaseRuleKind.NONE, ReleaseRuleKind.UNKNOWN) and (self.fixed_datetime is not None or self.advance_days is not None or self.daily_time is not None):
            raise ValueError("unknown release rule cannot include calculated fields")
        if self.fixed_datetime is not None:
            if self.fixed_datetime.tzinfo is None or self.fixed_datetime.utcoffset() is None:
                raise ValueError("release datetime must be timezone-aware")
            object.__setattr__(self, "fixed_datetime", self.fixed_datetime.astimezone(ZoneInfo("Asia/Shanghai")))
        return self


class TicketEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str | None = None
    source_kind: TicketEvidenceSourceKind
    authority: TicketEvidenceAuthority
    source_ref: str = Field(min_length=1, max_length=500)
    source_url: str | None = Field(default=None, max_length=2000)
    title: str | None = Field(default=None, max_length=300)
    excerpt: str | None = Field(default=None, max_length=2000)
    fact: dict[str, Any] = Field(default_factory=dict)
    captured_at: datetime
    valid_until: datetime | None = None
    content_hash: str = Field(min_length=1, max_length=128)
    is_stale: bool = False


class TicketRuleCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_pointer: str = Field(min_length=1, max_length=500)
    target_label: str = Field(min_length=1, max_length=200)
    requirement: TicketRequirement
    real_name_status: RealNameStatus
    release_rule: TicketReleaseRule
    official_deadline: datetime | None = None
    official_url: str | None = Field(default=None, max_length=2000)
    materials: list[str] = Field(default_factory=list, max_length=50)
    ticket_price_text: str | None = Field(default=None, max_length=300)
    rule_text: str | None = Field(default=None, max_length=4000)
    evidence_spans: dict[str, str] = Field(default_factory=dict)


class TicketItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    run_id: str
    target_pointer: str
    target_label: str
    target_hash: str
    visit_date: date
    requirement: TicketRequirement
    real_name_status: RealNameStatus
    release_rule: TicketReleaseRule
    official_open_at: datetime | None = None
    official_deadline: datetime | None = None
    suggested_check_at: datetime | None = None
    official_url: str | None = None
    materials: list[str] = Field(default_factory=list)
    ticket_price_text: str | None = None
    rule_text: str | None = None
    status: TicketItemStatus
    checked_at: datetime
    valid_until: datetime | None = None
    item_version: int = Field(ge=1)

    @model_validator(mode="after")
    def valid_window(self):
        for value in (self.official_open_at, self.official_deadline, self.suggested_check_at, self.checked_at, self.valid_until):
            if value is not None and (value.tzinfo is None or value.utcoffset() is None):
                raise ValueError("ticket datetimes must be timezone-aware")
        if self.official_open_at and self.official_deadline and self.official_open_at > self.official_deadline:
            raise ValueError("official release window is inverted")
        if self.status is TicketItemStatus.CONFIRMED and self.official_url is None and self.requirement is not TicketRequirement.NOT_REQUIRED:
            raise ValueError("confirmed actionable ticket item requires official URL")
        return self
