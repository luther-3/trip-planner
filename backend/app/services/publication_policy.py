"""Deterministic claim-level publication policy."""

from dataclasses import dataclass

from ..models.knowledge import FactType, PolicyStatus


@dataclass(frozen=True)
class PublicationInput:
    evidence_valid: bool
    entity_deterministic: bool
    fact_type: FactType
    has_conflict: bool
    model_confidence: float | None


@dataclass(frozen=True)
class PublicationDecision:
    status: PolicyStatus
    reason: str | None


def decide_publication(value: PublicationInput, *, confidence_threshold: float = 0.8) -> PublicationDecision:
    if not value.evidence_valid:
        return PublicationDecision(PolicyStatus.REVIEW_REQUIRED, "evidence_invalid")
    if not value.entity_deterministic:
        return PublicationDecision(PolicyStatus.REVIEW_REQUIRED, "entity_ambiguous")
    if value.has_conflict:
        return PublicationDecision(PolicyStatus.REVIEW_REQUIRED, "active_claim_conflict")
    if value.fact_type == FactType.HARD:
        return PublicationDecision(PolicyStatus.REVIEW_REQUIRED, "hard_fact_requires_review")
    if value.model_confidence is None or value.model_confidence < confidence_threshold:
        return PublicationDecision(PolicyStatus.REVIEW_REQUIRED, "model_signal_below_threshold")
    return PublicationDecision(PolicyStatus.PUBLISHED, None)
