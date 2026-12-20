"""Typed contracts for the trusted planning boundary.

The planning provider is deliberately narrower than the existing audit and
hotel adapters.  A result contains facts that may be shown to the planner,
and a small operational envelope that may be persisted for provenance.  In
particular, provider exception text is never part of the planner payload.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from hashlib import sha256
import json
from typing import Any, Generic, Mapping, TypeVar


class ProviderStatus(StrEnum):
    SUCCESS = "success"
    PARTIAL = "partial"
    UNAVAILABLE = "unavailable"
    FAILED = "failed"


class PlanningRunStatus(StrEnum):
    RUNNING = "running"
    SUCCESS = "success"
    PARTIAL = "partial"
    FAILED = "failed"


@dataclass(frozen=True)
class PlanningKnowledgeRef:
    """A minimal, immutable reference to knowledge actually used by a plan.

    This is deliberately a snapshot rather than a live join to the knowledge
    inbox.  A later recycle or edit must not rewrite the provenance of an old
    planning run.  ``target_pointer`` is a JSON pointer into the generated
    plan (for example ``/days/0/attractions/0``).
    """

    claim_id: str
    entity_type: str
    entity_id: str
    entity_name: str
    predicate: str
    evidence_text: str
    source_url: str | None
    target_pointer: str
    usage: str = "used"
    usage_basis: str = "used_fact"

    def __post_init__(self) -> None:
        if self.usage != "used":
            raise ValueError("planning knowledge refs must describe used claims")
        if self.usage_basis not in {"used_fact", "entity_recall"}:
            raise ValueError("invalid planning knowledge usage basis")
        if not self.claim_id or not self.entity_id or not self.entity_name:
            raise ValueError("planning knowledge ref identity is required")
        if not self.target_pointer.startswith("/"):
            raise ValueError("planning knowledge ref target pointer is invalid")

    def as_dict(self) -> dict[str, Any]:
        return {
            "claim_id": self.claim_id,
            "entity_type": self.entity_type,
            "entity_id": self.entity_id,
            "entity_name": self.entity_name,
            "predicate": self.predicate,
            "evidence_text": self.evidence_text,
            "source_url": self.source_url,
            "target_pointer": self.target_pointer,
            "usage": self.usage,
            "usage_basis": self.usage_basis,
        }


@dataclass(frozen=True)
class PlanningKnowledgeSnapshot:
    """Persisted generation-input snapshot and considered claim identity."""

    city: str
    context: dict[str, Any]
    considered_claim_ids: tuple[str, ...]
    used_refs: tuple[PlanningKnowledgeRef, ...] = ()

    def as_dict(self, *, include_context: bool = True) -> dict[str, Any]:
        result = {
            "city": self.city,
            "considered_claim_ids": list(self.considered_claim_ids),
            "used_claim_refs": [item.as_dict() for item in self.used_refs],
        }
        if include_context:
            result["context"] = self.context
        return result

    def public_dict(self) -> dict[str, Any]:
        """Metadata-safe projection; never expose the full typed snapshot."""

        return {
            "city": self.city,
            "considered_claim_ids": list(self.considered_claim_ids),
            "considered_count": len(self.considered_claim_ids),
            "used_claim_refs": [item.as_dict() for item in self.used_refs],
            "used_count": len(self.used_refs),
        }


@dataclass(frozen=True)
class PlanningKnowledgeClaim:
    """A safe, typed claim projection allowed into the Planner context."""

    claim_id: str
    entity_id: str
    entity_type: str
    entity_name: str
    normalized_name: str
    predicate: str
    value: object
    fact_type: str
    evidence_text: str
    source_url: str | None
    prompt_eligible: bool = False
    usage_basis: str = "entity_recall"

    def prompt_dict(self) -> dict[str, Any]:
        """Return bounded prompt data without internal claim identifiers."""

        return {
            "entity_name": self.entity_name,
            "predicate": self.predicate,
            "value": _bounded_knowledge_value(self.value),
            "evidence_excerpt": _bounded_knowledge_text(self.evidence_text, 240),
            "source_url": self.source_url,
        }

    def candidate_prompt_dict(self) -> dict[str, Any]:
        """Expose only entity identity when claim content is not prompt-safe."""

        return {
            "entity_name": self.entity_name,
            "candidate_only": True,
            "usage_basis": "entity_recall",
        }

    def storage_dict(self) -> dict[str, Any]:
        """Return the bounded snapshot representation retained for audit."""

        return {
            "claim_id": self.claim_id,
            "entity_id": self.entity_id,
            "entity_type": self.entity_type,
            "entity_name": self.entity_name,
            "normalized_name": self.normalized_name,
            **self.prompt_dict(),
        }


PLANNING_KNOWLEDGE_DYNAMIC_PREDICATES = frozenset(
    {
        "business_hours",
        "opening_hours",
        "price",
        "ticket_price",
        "reservation_info",
        "reservation_rule",
        # Seasonality is time-dependent and must not become a silent hard
        # constraint in a static planning run.
        "season",
    }
)

PLANNING_KNOWLEDGE_ALLOWED_PREDICATES: dict[str, frozenset[str]] = {
    "attraction": frozenset(
        {
            "recommendation_reason",
            "suitable_audience",
            "suggested_time",
            "suggested_duration",
            "visit_experience",
            "transport_suggestion",
            "pitfall_tip",
        }
    ),
    "itinerary_tip": frozenset(
        {
            "suggested_time",
            "area_combination",
            "order_suggestion",
            "transport_suggestion",
            "pitfall_tip",
        }
    ),
    "restaurant": frozenset(
        {
            "recommendation_reason",
            "suitable_scene",
            "recommended_dish",
            "taste",
            "atmosphere",
            "queue_experience",
            "location_description",
            "transport_suggestion",
            "pitfall_tip",
        }
    ),
}

# Effective claims outside the soft-prompt allow-list can support a nominated
# entity for bounded name-only recall. Their values/evidence never enter the
# Planner prompt and cannot nominate an attraction or become a route/schedule
# fact by themselves.
PLANNING_KNOWLEDGE_ENTITY_RECALL_PREDICATES: dict[str, frozenset[str]] = {
    "attraction": PLANNING_KNOWLEDGE_ALLOWED_PREDICATES["attraction"] | frozenset(
        {"address", "opening_hours", "ticket_price", "reservation_rule", "season"}
    ),
    "itinerary_tip": PLANNING_KNOWLEDGE_ALLOWED_PREDICATES["itinerary_tip"] | frozenset(
        {"season"}
    ),
    "restaurant": PLANNING_KNOWLEDGE_ALLOWED_PREDICATES["restaurant"] | frozenset(
        {"business_hours", "price", "reservation_info", "opening_hours", "ticket_price", "reservation_rule", "season"}
    ),
}

# An attraction entity must be explicitly nominated as something to visit
# before it can enter the initial Planner candidate set.  Location, transport,
# ticket and other supporting claims may enrich that entity, but cannot name a
# new attraction by themselves.  Keep this deliberately conservative: the
# first supported nomination signal is the explicit recommendation reason.
PLANNING_KNOWLEDGE_NOMINATION_PREDICATES: dict[str, frozenset[str]] = {
    "attraction": frozenset({"recommendation_reason"}),
}


def _bounded_knowledge_text(value: object, limit: int = 240) -> str:
    text = "" if value is None else str(value)
    return text if len(text) <= limit else text[:limit] + "…"


def _bounded_knowledge_value(value: object) -> object:
    if isinstance(value, str):
        return _bounded_knowledge_text(value, 200)
    if isinstance(value, list):
        return [_bounded_knowledge_text(item, 100) for item in value[:8]]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return _bounded_knowledge_text(value, 200)


@dataclass(frozen=True)
class PlanningKnowledgeContext:
    """Bounded, type-isolated local knowledge supplied to one Planner run."""

    city: str
    attractions: tuple[PlanningKnowledgeClaim, ...] = ()
    itinerary_tips: tuple[PlanningKnowledgeClaim, ...] = ()
    restaurants: tuple[PlanningKnowledgeClaim, ...] = ()
    max_chars: int = 6000
    max_claims_per_type: int = 20
    max_total_claims: int = 48

    @property
    def attraction_claims(self) -> tuple[PlanningKnowledgeClaim, ...]:
        return self.attractions

    @property
    def itinerary_tip_claims(self) -> tuple[PlanningKnowledgeClaim, ...]:
        return self.itinerary_tips

    @property
    def restaurant_claims(self) -> tuple[PlanningKnowledgeClaim, ...]:
        return self.restaurants

    @property
    def considered_claim_ids(self) -> tuple[str, ...]:
        result: list[str] = []
        seen: set[str] = set()
        for claim in (*self.attractions, *self.itinerary_tips, *self.restaurants):
            if claim.claim_id not in seen:
                seen.add(claim.claim_id)
                result.append(claim.claim_id)
        return tuple(result)

    def prompt_dict(self) -> dict[str, Any]:
        """Return only the three allowed categories for LLM input."""

        return {
            "attractions": [
                item.prompt_dict() if item.prompt_eligible else item.candidate_prompt_dict()
                for item in self.attractions
            ],
            "itinerary_tips": [item.prompt_dict() for item in self.itinerary_tips if item.prompt_eligible],
            # Restaurant knowledge is persisted in the typed snapshot and
            # counted as considered, but is intentionally not sent to the
            # initial Planner. It belongs to the later restaurant domain
            # pipeline and must never leak into daily ``meals``.
            "restaurants": [],
            "limits": {
                "max_chars": self.max_chars,
                "max_claims_per_type": self.max_claims_per_type,
                "max_total_claims": self.max_total_claims,
            },
        }

    def storage_dict(self) -> dict[str, Any]:
        """Return the same bounded context with claim ids for replay evidence."""

        return {
            "city": self.city,
            "attractions": [item.storage_dict() for item in self.attractions],
            "itinerary_tips": [item.storage_dict() for item in self.itinerary_tips],
            "restaurants": [item.storage_dict() for item in self.restaurants],
            "limits": {
                "max_chars": self.max_chars,
                "max_claims_per_type": self.max_claims_per_type,
                "max_total_claims": self.max_total_claims,
            },
        }

    def to_snapshot(self) -> PlanningKnowledgeSnapshot:
        return PlanningKnowledgeSnapshot(
            city=self.city,
            context=self.storage_dict(),
            considered_claim_ids=self.considered_claim_ids,
        )

    @classmethod
    def from_claims(
        cls,
        *,
        city: str,
        attractions: Any = (),
        itinerary_tips: Any = (),
        restaurants: Any = (),
        max_chars: int = 6000,
        max_claims_per_type: int = 20,
        max_total_claims: int = 48,
    ) -> "PlanningKnowledgeContext":
        if not city or not city.strip():
            raise ValueError("planning knowledge city is required")
        if not 1 <= max_chars <= 12000:
            raise ValueError("invalid planning knowledge character limit")
        if not 1 <= max_claims_per_type <= 100 or not 1 <= max_total_claims <= 200:
            raise ValueError("invalid planning knowledge claim limit")

        def prepare(values: Any, expected_type: str) -> list[PlanningKnowledgeClaim]:
            candidates: list[PlanningKnowledgeClaim] = []
            for raw in values or ():
                # Entity-group projections are accepted for repository callers.
                grouped = getattr(raw, "claims", None)
                if grouped is not None and not hasattr(raw, "claim_id"):
                    nested = prepare(grouped, expected_type)
                    candidates.extend(nested)
                    continue
                claim = cls._coerce_claim(raw, expected_type)
                if claim is None:
                    continue
                candidates.append(claim)
            nomination_predicates = PLANNING_KNOWLEDGE_NOMINATION_PREDICATES.get(
                expected_type, frozenset()
            )
            candidates.sort(
                key=lambda item: (
                    item.predicate not in nomination_predicates,
                    not item.prompt_eligible,
                    item.normalized_name,
                    item.predicate,
                    item.claim_id,
                )
            )
            unique: list[PlanningKnowledgeClaim] = []
            seen: set[str] = set()
            for claim in candidates:
                if claim.claim_id in seen:
                    continue
                seen.add(claim.claim_id)
                unique.append(claim)
            if expected_type == "attraction":
                # Apply the nomination gate per entity, rather than per
                # claim.  A valid recommendation_reason keeps the entity's
                # other allowed claims as supporting context; an entity made
                # only of location/transport/ticket claims is removed as a
                # whole and cannot consume the provider verification budget.
                nominated_entity_ids = {
                    claim.entity_id
                    for claim in unique
                    if claim.predicate
                    in PLANNING_KNOWLEDGE_NOMINATION_PREDICATES["attraction"]
                }
                unique = [
                    claim for claim in unique if claim.entity_id in nominated_entity_ids
                ]
            return unique

        prepared = {
            "attractions": prepare(attractions, "attraction"),
            "itinerary_tips": prepare(itinerary_tips, "itinerary_tip"),
            "restaurants": prepare(restaurants, "restaurant"),
        }
        selected: dict[str, list[PlanningKnowledgeClaim]] = {key: [] for key in prepared}
        total = 0
        # Round-robin preserves representation for each type and prevents a
        # large restaurant inbox from crowding out tips or attractions.
        index = 0
        while total < max_total_claims:
            added = False
            for key in ("attractions", "itinerary_tips", "restaurants"):
                values = prepared[key]
                if index >= len(values) or len(selected[key]) >= max_claims_per_type:
                    continue
                candidate = values[index]
                trial = cls(
                    city=city.strip(),
                    attractions=tuple(selected["attractions"] + ([candidate] if key == "attractions" else [])),
                    itinerary_tips=tuple(selected["itinerary_tips"] + ([candidate] if key == "itinerary_tips" else [])),
                    restaurants=tuple(selected["restaurants"] + ([candidate] if key == "restaurants" else [])),
                    max_chars=max_chars,
                    max_claims_per_type=max_claims_per_type,
                    max_total_claims=max_total_claims,
                )
                serialized = json.dumps(trial.prompt_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                snapshot_serialized = json.dumps(trial.storage_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                if len(serialized) <= max_chars and len(snapshot_serialized) <= max_chars:
                    selected[key].append(candidate)
                    total += 1
                    added = True
            if not added:
                break
            index += 1
        return cls(
            city=city.strip(),
            attractions=tuple(selected["attractions"]),
            itinerary_tips=tuple(selected["itinerary_tips"]),
            restaurants=tuple(selected["restaurants"]),
            max_chars=max_chars,
            max_claims_per_type=max_claims_per_type,
            max_total_claims=max_total_claims,
        )

    @classmethod
    def from_repository(
        cls,
        repository: Any,
        *,
        city: str,
        max_chars: int = 6000,
        max_claims_per_type: int = 20,
        max_total_claims: int = 48,
    ) -> "PlanningKnowledgeContext":
        """Read three bounded lists from the effective repository."""

        recall_limit = min(500, max_claims_per_type * 20)
        lists = {
            kind: repository.list_effective_claims(
                city=city, entity_type=kind, limit=recall_limit
            )
            for kind in ("attraction", "itinerary_tip", "restaurant")
        }
        return cls.from_claims(
            city=city,
            attractions=lists["attraction"],
            itinerary_tips=lists["itinerary_tip"],
            restaurants=lists["restaurant"],
            max_chars=max_chars,
            max_claims_per_type=max_claims_per_type,
            max_total_claims=max_total_claims,
        )

    @staticmethod
    def _coerce_claim(raw: Any, expected_type: str) -> PlanningKnowledgeClaim | None:
        if raw is None:
            return None
        entity_type = str(getattr(raw, "entity_type", expected_type) or expected_type)
        if hasattr(entity_type, "value"):
            entity_type = entity_type.value
        if entity_type != expected_type:
            return None
        fact_type = str(getattr(raw, "fact_type", "soft") or "soft")
        if hasattr(fact_type, "value"):
            fact_type = fact_type.value
        predicate = str(getattr(raw, "predicate", "") or "")
        if predicate not in PLANNING_KNOWLEDGE_ENTITY_RECALL_PREDICATES.get(expected_type, ()):
            return None
        prompt_eligible = (
            fact_type == "soft"
            and predicate not in PLANNING_KNOWLEDGE_DYNAMIC_PREDICATES
            and predicate in PLANNING_KNOWLEDGE_ALLOWED_PREDICATES.get(expected_type, ())
        )
        entity_name = str(getattr(raw, "entity_name", "") or getattr(raw, "name", ""))
        claim_id = str(getattr(raw, "claim_id", "") or "")
        entity_id = str(getattr(raw, "entity_id", "") or "")
        if not claim_id or not entity_id or not entity_name:
            return None
        normalized = str(
            getattr(raw, "normalized_name", "")
            or "".join(character.casefold() for character in entity_name if character.isalnum())
        )
        evidence = str(getattr(raw, "evidence_text", "") or "")
        if not evidence:
            return None
        return PlanningKnowledgeClaim(
            claim_id=claim_id,
            entity_id=entity_id,
            entity_type=expected_type,
            entity_name=entity_name,
            normalized_name=normalized,
            predicate=predicate,
            value=getattr(raw, "value", None),
            fact_type=fact_type,
            evidence_text=_bounded_knowledge_text(evidence, 240),
            source_url=getattr(raw, "source_url", None),
            prompt_eligible=prompt_eligible,
            usage_basis="used_fact" if prompt_eligible else "entity_recall",
        )


T = TypeVar("T")


@dataclass(frozen=True)
class ProviderBudget:
    """External-call accounting for one provider result."""

    limit: int
    used: int

    def __post_init__(self) -> None:
        if self.limit < 0 or self.used < 0 or self.used > self.limit:
            raise ValueError("invalid provider call budget")

    @property
    def remaining(self) -> int:
        return self.limit - self.used

    def as_dict(self) -> dict[str, int]:
        return {
            "limit": self.limit,
            "used": self.used,
            "remaining": self.remaining,
        }


@dataclass(frozen=True)
class PlanningProviderResult(Generic[T]):
    """A bounded, source-aware result from a planning provider.

    ``error_code`` is intentionally a stable machine code.  The underlying
    exception and provider error message are not carried by this object.
    """

    provider: str
    purpose: str
    status: ProviderStatus
    data: T
    source_ref: str | None
    captured_at: str
    budget: ProviderBudget
    error_code: str | None = None
    missing: tuple[str, ...] = ()

    @classmethod
    def now(cls) -> str:
        return datetime.now(timezone.utc).isoformat()

    @property
    def available(self) -> bool:
        return self.status in (ProviderStatus.SUCCESS, ProviderStatus.PARTIAL)

    def planner_payload(self, *, data: Any | None = None) -> dict[str, Any]:
        """Return the only representation allowed into the Planner prompt."""
        payload: dict[str, Any] = {
            "status": self.status.value,
            "source_ref": self.source_ref if self.available else None,
            "captured_at": self.captured_at if self.available else None,
            "data": self._json_safe(self.data if data is None else data) if self.available else [],
        }
        if self.status != ProviderStatus.SUCCESS:
            payload["unknown"] = True
            if self.missing:
                payload["missing"] = list(self.missing)
        return payload

    def public_dict(self) -> dict[str, Any]:
        """Return provenance safe for the API and persistence layer."""
        return {
            "provider": self.provider,
            "purpose": self.purpose,
            "status": self.status.value,
            "source_ref": self.source_ref,
            "captured_at": self.captured_at,
            "call_budget": self.budget.as_dict(),
            "error_code": self.error_code,
            "missing": list(self.missing),
        }

    def storage_data(self) -> Any:
        """Persist only successful/partial structured facts."""
        if not self.available:
            return None
        return self._json_safe(self.data)

    @staticmethod
    def _json_safe(value: Any) -> Any:
        if hasattr(value, "model_dump"):
            return value.model_dump(mode="json")
        if isinstance(value, Mapping):
            return {str(key): PlanningProviderResult._json_safe(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [PlanningProviderResult._json_safe(item) for item in value]
        if hasattr(value, "__dict__") and not isinstance(value, type):
            return {
                str(key): PlanningProviderResult._json_safe(item)
                for key, item in vars(value).items()
                if not key.startswith("_")
            }
        return value


@dataclass(frozen=True)
class PlanningResult:
    """The Planner output plus the trusted provider evidence it consumed."""

    plan: Any
    run_id: str
    status: PlanningRunStatus
    sources: tuple[PlanningProviderResult[Any], ...]
    call_budget: int
    calls_used: int
    knowledge_context: PlanningKnowledgeContext | None = None
    knowledge_used_refs: tuple[PlanningKnowledgeRef, ...] = ()

    @property
    def error_code(self) -> str | None:
        for item in self.sources:
            if item.error_code:
                return item.error_code
        return None

    def source_dicts(self) -> list[dict[str, Any]]:
        return [item.public_dict() for item in self.sources]


@dataclass(frozen=True)
class PlanningRunSnapshot:
    id: str
    city: str
    status: str
    call_budget: int
    calls_used: int
    request_hash: str
    trip_id: str | None
    trip_version_id: str | None
    error_code: str | None
    summary: dict[str, Any] | None
    created_at: str
    started_at: str | None
    finished_at: str | None
    sources: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    knowledge: PlanningKnowledgeSnapshot | None = None

    @property
    def legacy(self) -> bool:
        return False

    def as_dict(self, *, include_sources: bool = True) -> dict[str, Any]:
        result = {
            "run_id": self.id,
            "city": self.city,
            "status": self.status,
            "call_budget": self.call_budget,
            "calls_used": self.calls_used,
            "request_hash": self.request_hash,
            "trip_id": self.trip_id,
            "trip_version_id": self.trip_version_id,
            "error_code": self.error_code,
            "summary": self.summary,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "legacy": False,
        }
        if include_sources:
            result["sources"] = list(self.sources)
        if self.knowledge is not None:
            knowledge = self.knowledge.public_dict()
            # Keep compact fields at the metadata top level for clients that
            # do not need to understand the nested knowledge envelope.
            result["knowledge"] = knowledge
            result["considered_claim_ids"] = list(self.knowledge.considered_claim_ids)
            result["used_claim_refs"] = [item.as_dict() for item in self.knowledge.used_refs]
        return result


def planning_request_hash(request: Any) -> str:
    """Stable request digest without persisting the original free text."""
    if hasattr(request, "model_dump"):
        value = request.model_dump(mode="json")
    elif isinstance(request, Mapping):
        value = dict(request)
    else:
        value = {"value": str(request)}
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(payload.encode("utf-8")).hexdigest()


def planning_request_summary(request: Any) -> dict[str, Any]:
    """Bounded, non-secret request summary retained with a planning run."""
    values = request.model_dump(mode="json") if hasattr(request, "model_dump") else dict(request)
    return {
        key: values.get(key)
        for key in ("city", "start_date", "end_date", "travel_days", "transportation", "accommodation", "preferences")
        if key in values
    }
