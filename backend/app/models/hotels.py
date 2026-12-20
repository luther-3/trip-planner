"""Strict domain contracts for hotel import, evidence, and decisions."""

from datetime import date, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class TransportPreference(StrEnum):
    PUBLIC_TRANSIT = "public_transit"
    TAXI = "taxi"


class HotelSessionStatus(StrEnum):
    QUEUED = "queued"
    DISCOVERING = "discovering"
    READY = "ready"
    PARTIAL = "partial"
    FAILED = "failed"
    CANCELLED = "cancelled"


class HotelImportPurpose(StrEnum):
    MAIN = "main"
    DEPARTURE = "departure"


class HotelImportType(StrEnum):
    TEXT = "text"
    IMAGES = "images"


class HotelImportStatus(StrEnum):
    RECEIVED = "received"
    PROCESSING = "processing"
    REVIEW_REQUIRED = "review_required"
    CONFIRMED = "confirmed"
    FAILED = "failed"
    RECYCLED = "recycled"


class HotelArtifactKind(StrEnum):
    OCR_TEXT = "ocr_text"
    EXTRACTION_JSON = "extraction_json"


class AvailabilityStatus(StrEnum):
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    UNKNOWN = "unknown"


class PriceScope(StrEnum):
    PER_ROOM_PER_NIGHT = "per_room_per_night"
    ALL_ROOMS_PER_NIGHT = "all_rooms_per_night"
    STAY_TOTAL_ALL_ROOMS = "stay_total_all_rooms"


class TaxStatus(StrEnum):
    INCLUDED = "included"
    EXCLUDED = "excluded"
    UNKNOWN = "unknown"


class PropertyResolutionStatus(StrEnum):
    RESOLVED = "resolved"
    REVIEW_REQUIRED = "review_required"
    REJECTED = "rejected"


class EvidenceField(StrEnum):
    OPENING_DATE = "opening_date"
    BRAND_ID = "brand_id"


class EvidenceSourceKind(StrEnum):
    OFFICIAL_PAGE = "official_page"
    ACCOMMODATION_SOURCE = "accommodation_source"
    USER_PASTE = "user_paste"


class EvidenceStatus(StrEnum):
    CANDIDATE = "candidate"
    CONFIRMED = "confirmed"
    CONFLICT = "conflict"
    REJECTED = "rejected"


class OpeningPrecision(StrEnum):
    DAY = "day"
    MONTH = "month"
    YEAR = "year"


class HotelDecisionStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    PARTIAL = "partial"
    FAILED = "failed"
    CANCELLED = "cancelled"


class CandidateEligibility(StrEnum):
    ELIGIBLE = "eligible"
    PENDING_PRICE = "pending_price"
    INELIGIBLE = "ineligible"
    ROUTE_UNKNOWN = "route_unknown"
    EVIDENCE_UNKNOWN = "evidence_unknown"


class CandidateSlot(StrEnum):
    STRICT_1 = "strict_1"
    STRICT_2 = "strict_2"
    ALTERNATIVE = "alternative"
    UNSELECTED = "unselected"


class DepartureKind(StrEnum):
    DOMESTIC_FLIGHT = "domestic_flight"
    INTERNATIONAL_FLIGHT = "international_flight"
    TRAIN = "train"


class StrictHotelModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class DepartureContext(StrictHotelModel):
    kind: DepartureKind
    terminal_name: str = Field(min_length=1, max_length=200)
    terminal_poi_id: str | None = Field(default=None, max_length=100)
    departure_at: datetime
    arrival_buffer_minutes: int | None = Field(default=None, gt=0, le=24 * 60)


class HotelSearchContext(StrictHotelModel):
    check_in_date: date
    check_out_date: date
    adults: int = Field(ge=1)
    children: int = Field(ge=0)
    rooms: int = Field(ge=1)
    currency: str = Field(pattern=r"^CNY$")
    max_total_price_minor: int = Field(gt=0)
    transportation: TransportPreference
    center_preference: bool
    departure: DepartureContext | None = None

    @model_validator(mode="after")
    def validate_stay(self) -> "HotelSearchContext":
        if self.check_out_date <= self.check_in_date:
            raise ValueError("check_out_date must be after check_in_date")
        return self

    @property
    def nights(self) -> int:
        return (self.check_out_date - self.check_in_date).days


class EvidenceSpan(StrictHotelModel):
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    exact_text: str = Field(min_length=1)

    @model_validator(mode="after")
    def validate_range(self) -> "EvidenceSpan":
        if self.end <= self.start:
            raise ValueError("evidence span end must be greater than start")
        return self


class ExtractedHotelOffer(StrictHotelModel):
    source_offer_ref: str | None = Field(default=None, max_length=300)
    hotel_name: str = Field(min_length=1, max_length=300)
    address: str | None = Field(default=None, max_length=500)
    displayed_price_minor: int = Field(gt=0)
    price_scope: PriceScope
    tax_status: TaxStatus
    availability: AvailabilityStatus
    room_name: str | None = Field(default=None, max_length=300)
    rating_text: str | None = Field(default=None, max_length=100)
    review_count: int | None = Field(default=None, ge=0)
    opening_text: str | None = Field(default=None, max_length=300)
    brand_text: str | None = Field(default=None, max_length=300)
    evidence_spans: dict[str, EvidenceSpan]

    @field_validator("evidence_spans")
    @classmethod
    def require_core_evidence(cls, value: dict[str, EvidenceSpan]) -> dict[str, EvidenceSpan]:
        required = {
            "hotel_name",
            "displayed_price_minor",
            "price_scope",
            "tax_status",
            "availability",
        }
        missing = required.difference(value)
        if missing:
            raise ValueError(f"missing evidence spans: {', '.join(sorted(missing))}")
        return value


class HotelOfferSnapshot(StrictHotelModel):
    id: str
    import_id: str
    property_id: str
    artifact_id: str
    source_platform: str
    source_offer_ref: str | None = None
    context_hash: str
    check_in_date: date
    check_out_date: date
    adults: int = Field(ge=1)
    children: int = Field(ge=0)
    rooms: int = Field(ge=1)
    currency: str = Field(pattern=r"^CNY$")
    hotel_name: str
    address: str | None = None
    displayed_price_minor: int = Field(gt=0)
    price_scope: PriceScope
    tax_status: TaxStatus
    normalized_total_price_minor: int = Field(gt=0)
    availability: AvailabilityStatus
    room_name: str | None = None
    rating_text: str | None = None
    review_count: int | None = Field(default=None, ge=0)
    opening_text: str | None = None
    brand_text: str | None = None
    captured_at: datetime
    expires_at: datetime
    confirmed_by: str = Field(pattern=r"^local_user$")
    confirmation_hash: str
    created_at: datetime

    @model_validator(mode="after")
    def validate_snapshot(self) -> "HotelOfferSnapshot":
        if self.check_out_date <= self.check_in_date:
            raise ValueError("snapshot stay must contain at least one night")
        if self.expires_at <= self.captured_at:
            raise ValueError("snapshot expiry must follow capture time")
        return self


class HotelProperty(StrictHotelModel):
    id: str
    city: str = Field(min_length=1, max_length=100)
    canonical_name: str = Field(min_length=1, max_length=300)
    canonical_address: str | None = Field(default=None, max_length=500)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    amap_poi_id: str | None = Field(default=None, max_length=100)
    resolution_status: PropertyResolutionStatus
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="after")
    def coordinates_are_paired(self) -> "HotelProperty":
        if (self.longitude is None) != (self.latitude is None):
            raise ValueError("longitude and latitude must be supplied together")
        return self


class HotelPropertyEvidence(StrictHotelModel):
    id: str
    property_id: str
    field: EvidenceField
    value_json: dict[str, Any]
    precision: OpeningPrecision | None = None
    source_kind: EvidenceSourceKind
    provider: str
    source_platform: str | None = None
    source_url: str | None = None
    title: str | None = Field(default=None, max_length=300)
    excerpt: str = Field(max_length=2000)
    content_hash: str
    captured_at: datetime
    valid_until: datetime | None = None
    status: EvidenceStatus

    @model_validator(mode="after")
    def precision_only_applies_to_opening_date(self) -> "HotelPropertyEvidence":
        if self.field == EvidenceField.OPENING_DATE and self.precision is None:
            raise ValueError("opening_date evidence requires precision")
        if self.field == EvidenceField.BRAND_ID and self.precision is not None:
            raise ValueError("brand_id evidence cannot have opening precision")
        return self


class HotelDecisionRun(StrictHotelModel):
    id: str
    trip_id: str
    trip_version_id: str
    trip_version_no: int = Field(gt=0)
    plan_hash: str
    session_id: str
    input_hash: str
    accepted_area_ids: list[str] = Field(default_factory=list)
    transportation: TransportPreference
    max_total_price_minor: int = Field(gt=0)
    departure: DepartureContext | None = None
    brand_allowlist: list[str]
    config_snapshot: dict[str, Any]
    provider_budget: dict[str, int]
    status: HotelDecisionStatus
    idempotency_key_hash: str
    request_hash: str
    cancel_requested: bool = False
    summary_json: dict[str, Any] | None = None
    error_code: str | None = None
    error_message: str | None = None
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    updated_at: datetime


class HotelRouteMetric(StrictHotelModel):
    id: str
    run_id: str
    property_id: str
    leg_key: str
    direction: str
    trip_date: date | None = None
    origin_name: str
    destination_name: str
    route_mode: TransportPreference
    distance_meters: int = Field(ge=0)
    duration_seconds: int = Field(ge=0)
    walking_distance_meters: int | None = Field(default=None, ge=0)
    transfer_count: int | None = Field(default=None, ge=0)
    source_ref: str
    captured_at: datetime


class HotelDecisionCandidate(StrictHotelModel):
    id: str
    run_id: str
    property_id: str
    snapshot_id: str | None = None
    eligibility: CandidateEligibility
    eligibility_reasons: list[str] = Field(default_factory=list)
    newness_tier: int | None = Field(default=None, ge=0, le=1)
    opening_status: str
    maturity_risk: bool = False
    total_commute_seconds: int | None = Field(default=None, ge=0)
    worst_day_commute_seconds: int | None = Field(default=None, ge=0)
    total_transfer_count: int | None = Field(default=None, ge=0)
    metro_entrance_walk_meters: int | None = Field(default=None, ge=0)
    normalized_total_price_minor: int | None = Field(default=None, gt=0)
    comparable_group: str | None = None
    strict_rank: int | None = Field(default=None, gt=0)
    slot: CandidateSlot
    alternative_dimensions: list[str] = Field(default_factory=list)
    alternative_score: float | None = Field(default=None, ge=0)
    explanation: str
    evidence_ids: list[str] = Field(default_factory=list)
    route_metric_ids: list[str] = Field(default_factory=list)
