"""Restaurant planning domain contracts.

The models intentionally keep dynamic facts separate from soft knowledge: an
unknown opening or reservation state is a valid value, never a default.
"""
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class RestaurantRunStatus(StrEnum):
    QUEUED = "queued"; RUNNING = "running"; READY = "ready"; PARTIAL = "partial"
    FAILED = "failed"; CANCELLED = "cancelled"; STALE = "stale"


class RestaurantCandidateSource(StrEnum):
    KNOWLEDGE = "knowledge"; PLANNER_MEAL = "planner_meal"


class RestaurantResolution(StrEnum):
    UNRESOLVED = "unresolved"; RESOLVED = "resolved"; REVIEW_REQUIRED = "review_required"; REJECTED = "rejected"


class RestaurantDynamicStatus(StrEnum):
    CONFIRMED_OPEN = "confirmed_open"; CONFIRMED_CLOSED = "confirmed_closed"; UNKNOWN = "unknown"; CONFLICT = "conflict"


class RestaurantReservationStatus(StrEnum):
    REQUIRED = "required"; NOT_REQUIRED = "not_required"; UNKNOWN = "unknown"; CONFLICT = "conflict"


class RestaurantCandidateEligibility(StrEnum):
    ELIGIBLE = "eligible"; ROUTE_UNKNOWN = "route_unknown"; PROPERTY_UNKNOWN = "property_unknown"; EXCLUDED = "excluded"


class RestaurantAnchorSlot(StrEnum):
    ANCHOR_1 = "anchor_1"; ANCHOR_2 = "anchor_2"; ANCHOR_3 = "anchor_3"; UNSELECTED = "unselected"


class RestaurantChoiceEvent(StrEnum):
    ACCEPT = "accept"; DISMISS = "dismiss"; REOPEN = "reopen"


class DiningAreaKind(StrEnum):
    MIDDAY = "midday"; EVENING = "evening"; FALLBACK = "fallback"


class RestaurantPreferences(BaseModel):
    model_config = ConfigDict(extra="forbid")
    budget_per_person_minor: int | None = Field(default=None, ge=0)
    dietary_restrictions: list[str] = Field(default_factory=list, max_length=20)
    preferred_tags: list[str] = Field(default_factory=list, max_length=20)
    avoid_tags: list[str] = Field(default_factory=list, max_length=20)
    party_size: int | None = Field(default=None, ge=1, le=100)


class MealOptionProposal(BaseModel):
    """One bounded candidate proposed by the lightweight meal planner.

    The model is deliberately narrower than the legacy restaurant candidate
    contract.  It does not accept opening hours, price, queue or reservation
    facts, all of which remain dynamic and must be confirmed before travel.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    day_pointer: str = Field(min_length=1, max_length=32)
    meal_segment: Literal["lunch", "dinner"]
    display_name: str = Field(min_length=1, max_length=120)
    cuisine_type: str = Field(min_length=1, max_length=80)
    area_label: str = Field(default="", max_length=120)
    reason: str = Field(default="", max_length=240)


class MealOptionBatch(BaseModel):
    """Strict single-call LLM response for lightweight meal candidates."""

    model_config = ConfigDict(extra="forbid", strict=True)

    options: list[MealOptionProposal] = Field(default_factory=list, max_length=80)


class RestaurantCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    run_id: str
    logical_key: str
    display_name: str
    normalized_name: str
    city: str
    source_kind: RestaurantCandidateSource
    source_ref: str
    knowledge_entity_id: str | None = None
    planner_pointer: str | None = None
    property_id: str | None = None
    amap_poi_id: str | None = None
    resolution_status: RestaurantResolution = RestaurantResolution.UNRESOLVED
    knowledge_signals: dict[str, Any] = Field(default_factory=dict)
    dynamic_status: RestaurantDynamicStatus = RestaurantDynamicStatus.UNKNOWN
    reservation_status: RestaurantReservationStatus = RestaurantReservationStatus.UNKNOWN
    address: str | None = None
    location: dict[str, float] | None = None
    tel: str | None = None
    eligibility: RestaurantCandidateEligibility = RestaurantCandidateEligibility.PROPERTY_UNKNOWN
    reasons: list[str] = Field(default_factory=list)


class RestaurantAnchor(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    run_id: str
    candidate_id: str
    day_pointer: str
    meal_segment: str
    slot: RestaurantAnchorSlot
    detour_seconds: int
    reason: str
    risk: list[str] = Field(default_factory=list)


class DiningArea(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    run_id: str
    day_pointer: str
    kind: DiningAreaKind
    center: dict[str, float]
    radius_meters: int
    label: str
    anchor_poi: str | None = None
    nearby_poi_count: int = Field(ge=0)
    knowledge_match_count: int = Field(ge=0)
    applies_to: str
    risks: list[str] = Field(default_factory=list)
