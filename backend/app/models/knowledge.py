"""Strict domain contracts for the knowledge inbox pipeline."""

from enum import StrEnum
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr, model_validator


class EntityType(StrEnum):
    RESTAURANT = "restaurant"
    ATTRACTION = "attraction"
    ITINERARY_TIP = "itinerary_tip"


class KnowledgePredicate(StrEnum):
    RECOMMENDATION_REASON = "recommendation_reason"
    SUITABLE_SCENE = "suitable_scene"
    RECOMMENDED_DISH = "recommended_dish"
    TASTE = "taste"
    ATMOSPHERE = "atmosphere"
    QUEUE_EXPERIENCE = "queue_experience"
    LOCATION_DESCRIPTION = "location_description"
    BUSINESS_HOURS = "business_hours"
    PRICE = "price"
    RESERVATION_INFO = "reservation_info"
    SUITABLE_AUDIENCE = "suitable_audience"
    SUGGESTED_TIME = "suggested_time"
    SUGGESTED_DURATION = "suggested_duration"
    VISIT_EXPERIENCE = "visit_experience"
    ADDRESS = "address"
    OPENING_HOURS = "opening_hours"
    TICKET_PRICE = "ticket_price"
    RESERVATION_RULE = "reservation_rule"
    SEASON = "season"
    AREA_COMBINATION = "area_combination"
    ORDER_SUGGESTION = "order_suggestion"
    TRANSPORT_SUGGESTION = "transport_suggestion"
    PITFALL_TIP = "pitfall_tip"


ALLOWED_PREDICATES: dict[EntityType, frozenset[KnowledgePredicate]] = {
    EntityType.RESTAURANT: frozenset(
        {
            KnowledgePredicate.RECOMMENDATION_REASON,
            KnowledgePredicate.SUITABLE_SCENE,
            KnowledgePredicate.RECOMMENDED_DISH,
            KnowledgePredicate.TASTE,
            KnowledgePredicate.ATMOSPHERE,
            KnowledgePredicate.QUEUE_EXPERIENCE,
            KnowledgePredicate.LOCATION_DESCRIPTION,
            KnowledgePredicate.BUSINESS_HOURS,
            KnowledgePredicate.PRICE,
            KnowledgePredicate.RESERVATION_INFO,
            KnowledgePredicate.TRANSPORT_SUGGESTION,
            KnowledgePredicate.PITFALL_TIP,
        }
    ),
    EntityType.ATTRACTION: frozenset(
        {
            KnowledgePredicate.RECOMMENDATION_REASON,
            KnowledgePredicate.SUITABLE_AUDIENCE,
            KnowledgePredicate.SUGGESTED_TIME,
            KnowledgePredicate.SUGGESTED_DURATION,
            KnowledgePredicate.VISIT_EXPERIENCE,
            KnowledgePredicate.ADDRESS,
            KnowledgePredicate.OPENING_HOURS,
            KnowledgePredicate.TICKET_PRICE,
            KnowledgePredicate.RESERVATION_RULE,
            KnowledgePredicate.TRANSPORT_SUGGESTION,
            KnowledgePredicate.PITFALL_TIP,
        }
    ),
    EntityType.ITINERARY_TIP: frozenset(
        {
            KnowledgePredicate.SEASON,
            KnowledgePredicate.SUGGESTED_TIME,
            KnowledgePredicate.AREA_COMBINATION,
            KnowledgePredicate.ORDER_SUGGESTION,
            KnowledgePredicate.TRANSPORT_SUGGESTION,
            KnowledgePredicate.PITFALL_TIP,
        }
    ),
}


class FactType(StrEnum):
    SOFT = "soft"
    HARD = "hard"


class ItemStatus(StrEnum):
    RECEIVED = "received"
    PROCESSING = "processing"
    REVIEW_REQUIRED = "review_required"
    PUBLISHED = "published"
    FAILED = "failed"
    RECYCLED = "recycled"


class JobType(StrEnum):
    OCR = "ocr"
    EXTRACT = "extract"
    PURGE = "purge"


class JobStatus(StrEnum):
    QUEUED = "queued"
    LEASED = "leased"
    SUCCEEDED = "succeeded"
    RETRY_WAIT = "retry_wait"
    FAILED = "failed"


class PolicyStatus(StrEnum):
    CANDIDATE = "candidate"
    PUBLISHED = "published"
    REVIEW_REQUIRED = "review_required"
    SUPERSEDED = "superseded"
    REJECTED = "rejected"


class DecisionType(StrEnum):
    ACCEPT = "accept"
    REJECT = "reject"
    EDIT = "edit"


ClaimValue = Annotated[
    StrictStr | StrictInt | StrictFloat | StrictBool | list[StrictStr],
    Field(union_mode="left_to_right"),
]


class ExtractedClaim(BaseModel):
    model_config = ConfigDict(extra="forbid")

    predicate: KnowledgePredicate
    value: ClaimValue
    evidence_text: str = Field(min_length=1, max_length=4000)
    evidence_start: int = Field(ge=0)
    evidence_end: int = Field(gt=0)
    fact_type: FactType
    model_confidence: float | None = Field(default=None, ge=0, le=1)

    @model_validator(mode="after")
    def validate_evidence_range(self) -> "ExtractedClaim":
        if self.evidence_end <= self.evidence_start:
            raise ValueError("evidence_end must be greater than evidence_start")
        return self


class ExtractedEntity(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entity_type: EntityType
    name: str = Field(min_length=1, max_length=200)
    city: str | None = Field(default=None, max_length=100)
    claims: list[ExtractedClaim] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def validate_predicates(self) -> "ExtractedEntity":
        allowed = ALLOWED_PREDICATES[self.entity_type]
        invalid = sorted({claim.predicate.value for claim in self.claims if claim.predicate not in allowed})
        if invalid:
            raise ValueError(
                f"predicates not allowed for {self.entity_type.value}: {', '.join(invalid)}"
            )
        return self


class ExtractionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entities: list[ExtractedEntity] = Field(default_factory=list, max_length=100)
