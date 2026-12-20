"""Strict contracts for progressive hotel-list evidence and shortlists."""

from datetime import date
from enum import StrEnum
from typing import Literal

from pydantic import Field, field_validator, model_validator

from .hotels import EvidenceSpan, StrictHotelModel, TransportPreference


class HotelListBatchStatus(StrEnum):
    RECEIVED = "received"
    PROCESSING = "processing"
    PARTIAL = "partial"
    REVIEW_REQUIRED = "review_required"
    SHORTLIST_READY = "shortlist_ready"
    CONFIRMED = "confirmed"
    ARCHIVED = "archived"
    FAILED = "failed"
    RECYCLED = "recycled"


class HotelListAssetRole(StrEnum):
    ORIGINAL = "original"
    SUPPLEMENT = "supplement"


class HotelListSliceStatus(StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class HotelListArtifactKind(StrEnum):
    OCR_TEXT = "ocr_text"
    CARD_EXTRACTION_JSON = "card_extraction_json"


class HotelListCardCompleteness(StrEnum):
    COMPLETE = "complete"
    TOP_CUT = "top_cut"
    BOTTOM_CUT = "bottom_cut"
    UNCERTAIN = "uncertain"


class HotelListCandidateStatus(StrEnum):
    USABLE = "usable"
    ISSUE = "issue"
    EXCLUDED = "excluded"


class HotelListIssueKind(StrEnum):
    TILE_FAILED = "tile_failed"
    TRUNCATED_CARD = "truncated_card"
    LOW_QUALITY = "low_quality"
    SUSPECTED_DUPLICATE = "suspected_duplicate"
    PROPERTY_MATCH = "property_match"
    CONTEXT_CONFLICT = "context_conflict"


class HotelListIssueStatus(StrEnum):
    OPEN = "open"
    RESOLVED = "resolved"
    DISMISSED = "dismissed"


class HotelShortlistKind(StrEnum):
    AUTO_DRAFT = "auto_draft"
    PROPOSAL = "proposal"
    USER_OVERRIDE = "user_override"


class HotelShortlistSlot(StrEnum):
    CORE_1 = "core_1"
    CORE_2 = "core_2"
    CORE_3 = "core_3"
    DIVERSITY_PRICE = "diversity_price"
    DIVERSITY_AREA_OR_NEWNESS = "diversity_area_or_newness"


HotelStrategyKind = Literal["central_convenience", "balanced", "value_potential"]
HotelRankingPreference = Literal["central_convenience", "balanced", "value_potential"]
HOTEL_RANKING_PREFERENCES = frozenset({
    "central_convenience", "balanced", "value_potential",
})


def effective_hotel_ranking_preference(
    context: dict[str, object], area_strategy_kind: str | None
) -> HotelRankingPreference | None:
    """Resolve the saved sort preference, preserving pre-field batch behavior."""
    preference = context.get("ranking_preference")
    if preference is None:
        preference = area_strategy_kind
    if preference is not None and (
        not isinstance(preference, str) or preference not in HOTEL_RANKING_PREFERENCES
    ):
        raise ValueError("ranking_preference must be one of the supported hotel ranking preferences")
    return preference  # type: ignore[return-value]


class HotelShortlistReason(StrEnum):
    COMMUTE_CORE = "commute_core"
    VISIBLE_PRICE_ADVANTAGE = "visible_price_advantage"
    DIFFERENT_AREA = "different_area"
    VISIBLE_OPENING_SIGNAL = "visible_opening_signal"
    CORE_BACKFILL = "core_backfill"
    USER_OVERRIDE = "user_override"


class HotelListFilterClaims(StrictHotelModel):
    near_metro: bool | None = None
    opening_or_renovation_within_years: int | None = Field(default=None, ge=1, le=20)
    displayed_price_min_minor: int | None = Field(default=None, ge=0)
    displayed_price_max_minor: int | None = Field(default=None, gt=0)
    platform_tags: list[str] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def validate_price_range(self) -> "HotelListFilterClaims":
        if (
            self.displayed_price_min_minor is not None
            and self.displayed_price_max_minor is not None
            and self.displayed_price_min_minor > self.displayed_price_max_minor
        ):
            raise ValueError("displayed price minimum cannot exceed maximum")
        return self


class HotelListQueryContext(StrictHotelModel):
    check_in_date: date
    check_out_date: date
    adults: int = Field(ge=1)
    children: int = Field(ge=0)
    rooms: int = Field(ge=1)
    currency: str = Field(pattern=r"^CNY$")
    max_total_price_minor: int = Field(gt=0)
    transportation: TransportPreference
    accepted_area_ids: list[str] = Field(default_factory=list, max_length=50)
    # Nullable keeps legacy list batches readable. In the thin facade these
    # area-source fields are derived from the user-accepted area and never
    # accepted as client overrides.
    strategy_kind: HotelStrategyKind | None = None
    strategy_area_id: str | None = Field(default=None, max_length=100)
    area_anchor_text: str | None = Field(default=None, max_length=300)
    # New thin uploads always set this independently from the accepted area's
    # strategy role.  None remains readable for old serialized contexts, whose
    # ranking continues to follow strategy_kind.
    ranking_preference: HotelRankingPreference | None = None
    sort_label: str = Field(min_length=1, max_length=100)
    filter_claims: HotelListFilterClaims = Field(default_factory=HotelListFilterClaims)

    @model_validator(mode="after")
    def validate_stay(self) -> "HotelListQueryContext":
        if self.check_out_date <= self.check_in_date:
            raise ValueError("check_out_date must be after check_in_date")
        return self


class ExtractedHotelListCard(StrictHotelModel):
    hotel_name: str = Field(min_length=1, max_length=300)
    visible_start_price_minor: int | None = Field(default=None, gt=0)
    rating_text: str | None = Field(default=None, max_length=100)
    review_count: int | None = Field(default=None, ge=0)
    distance_text: str | None = Field(default=None, max_length=300)
    visible_tags: list[str] = Field(default_factory=list, max_length=20)
    opening_signal_text: str | None = Field(default=None, max_length=300)
    low_stock_text: str | None = Field(default=None, max_length=300)
    card_order: int = Field(ge=0)
    completeness: HotelListCardCompleteness
    evidence_spans: dict[str, EvidenceSpan]

    @field_validator("evidence_spans")
    @classmethod
    def require_name_evidence(cls, value: dict[str, EvidenceSpan]) -> dict[str, EvidenceSpan]:
        if "hotel_name" not in value:
            raise ValueError("hotel_name evidence is required")
        return value


class HotelListExtractionResponse(StrictHotelModel):
    cards: list[ExtractedHotelListCard] = Field(max_length=12)
