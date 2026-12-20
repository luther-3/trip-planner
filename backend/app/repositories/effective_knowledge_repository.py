"""Read-only effective projection of human-approved knowledge claims.

The repository is intentionally the only place that decides whether an
inbox claim is eligible for downstream consumers. Every projection below
uses the same three gates: the item has not been recycled; the claim is
published or has a latest manual accept/edit decision and is not latest-
rejected; and the stored evidence span still matches the immutable artifact
text.

No original article text is returned. Callers receive only the bounded claim
fields needed for a planning or audit decision.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
import json

from ..db import Database
from ..services.entity_resolution import normalize_name


@dataclass(frozen=True)
class EffectiveKnowledgeClaim:
    claim_id: str
    item_id: str
    entity_id: str
    entity_type: str
    entity_name: str
    city: str | None
    predicate: str
    value: object
    evidence_text: str
    source_url: str | None
    confirmed_at: str
    valid_until: str | None
    decision: str | None
    decision_id: str | None
    # Kept last and optional for compatibility with existing audit test
    # doubles that construct this dataclass directly.
    fact_type: str = "soft"


@dataclass(frozen=True)
class EffectiveKnowledgeEntity:
    """A bounded entity projection with its effective claims."""

    entity_id: str
    entity_type: str
    name: str
    normalized_name: str
    city: str | None
    claims: tuple[EffectiveKnowledgeClaim, ...]


@dataclass(frozen=True)
class EffectiveRestaurant:
    """Grouped, traceable projection used by the restaurant pipeline."""

    entity_id: str
    name: str
    normalized_name: str
    city: str | None
    claims: tuple[EffectiveKnowledgeClaim, ...]

    @property
    def signals(self) -> dict[str, list[object]]:
        result: dict[str, list[object]] = {}
        for claim in self.claims:
            result.setdefault(claim.predicate, []).append(claim.value)
        return result

    @property
    def source_count(self) -> int:
        return len({claim.item_id for claim in self.claims})


class EffectiveKnowledgeRepository:
    """Read-only access to effective claims and grouped entities."""

    MAX_LIST_LIMIT = 500
    MAX_ENTITY_SCAN = 5000

    def __init__(self, database: Database) -> None:
        self.database = database

    def find(
        self,
        *,
        name: str,
        city: str | None = None,
        predicates: set[str] | None = None,
        now: datetime | None = None,
    ) -> list[EffectiveKnowledgeClaim]:
        """Find effective claims for one normalized entity name.

        This compatibility lookup intentionally allows an entity without a
        city when the caller supplies a city, matching historical audit
        behavior. City-scoped list methods require an exact city.
        """

        if not name or not name.strip():
            return []
        params: list[object] = [normalize_name(name)]
        sql = self._base_query() + """
            WHERE i.status != 'recycled'
              AND lower(e.normalized_name)=?
              AND (
                  c.policy_status='published'
                  OR d.decision IN ('accept','edit')
              )
              AND COALESCE(d.decision,'accept') != 'reject'
              AND substr(a.content_text, c.evidence_start + 1,
                         c.evidence_end - c.evidence_start) = c.evidence_text
        """
        if city:
            sql += " AND (e.city IS NULL OR lower(e.city)=?)"
            params.append(city.strip().casefold())
        if predicates:
            marks = ",".join("?" for _ in predicates)
            sql += f" AND c.predicate IN ({marks})"
            params.extend(sorted(predicates))
        sql += " ORDER BY c.created_at DESC, c.id"
        with self.database.connect() as connection:
            rows = connection.execute(sql, params).fetchall()
        return self._claims_from_rows(rows, now=now)

    def list_effective_claims(
        self,
        *,
        city: str,
        entity_type: str | Enum,
        limit: int = 100,
        now: datetime | None = None,
    ) -> list[EffectiveKnowledgeClaim]:
        """List effective claims for an exact city/type with a hard bound."""

        normalized_city = self._validate_listing(city, limit)
        normalized_type = self._entity_type(entity_type)
        return self._find_entity_claims(
            entity_type=normalized_type,
            city=normalized_city,
            limit=limit,
            now=now,
        )

    # Short aliases make the read-only contract convenient for callers while
    # keeping explicit effective semantics in the canonical method name.
    def list_claims(
        self,
        *,
        city: str,
        entity_type: str | Enum,
        limit: int = 100,
        now: datetime | None = None,
    ) -> list[EffectiveKnowledgeClaim]:
        return self.list_effective_claims(
            city=city, entity_type=entity_type, limit=limit, now=now
        )

    def list_effective_entities(
        self,
        *,
        city: str,
        entity_type: str | Enum,
        limit: int = 100,
        max_claims_per_entity: int = 100,
        now: datetime | None = None,
    ) -> list[EffectiveKnowledgeEntity]:
        """List bounded effective entities and their effective claims.

        The query scans at most ``limit * 20`` claims (capped at
        ``MAX_ENTITY_SCAN``), then returns at most ``limit`` deterministic
        entity groups. This prevents a large knowledge inbox from becoming an
        unbounded planner input while still allowing sparse entities to be
        discovered.
        """

        normalized_city = self._validate_listing(city, limit)
        if not 1 <= max_claims_per_entity <= self.MAX_LIST_LIMIT:
            raise ValueError("invalid max_claims_per_entity")
        normalized_type = self._entity_type(entity_type)
        scan_limit = min(self.MAX_ENTITY_SCAN, max(limit, limit * 20))
        claims = self._find_entity_claims(
            entity_type=normalized_type,
            city=normalized_city,
            limit=scan_limit,
            now=now,
        )
        grouped: dict[str, list[EffectiveKnowledgeClaim]] = {}
        for claim in claims:
            grouped.setdefault(claim.entity_id, []).append(claim)
        entities: list[EffectiveKnowledgeEntity] = []
        for entity_id, entity_claims in grouped.items():
            first = entity_claims[0]
            entities.append(
                EffectiveKnowledgeEntity(
                    entity_id=entity_id,
                    entity_type=first.entity_type,
                    name=first.entity_name,
                    normalized_name=normalize_name(first.entity_name),
                    city=first.city,
                    claims=tuple(entity_claims[:max_claims_per_entity]),
                )
            )
        entities.sort(key=lambda item: (normalize_name(item.name), item.entity_id))
        return entities[:limit]

    def list_entities(
        self,
        *,
        city: str,
        entity_type: str | Enum,
        limit: int = 100,
        max_claims_per_entity: int = 100,
        now: datetime | None = None,
    ) -> list[EffectiveKnowledgeEntity]:
        return self.list_effective_entities(
            city=city,
            entity_type=entity_type,
            limit=limit,
            max_claims_per_entity=max_claims_per_entity,
            now=now,
        )

    def list_effective_restaurants(
        self,
        *,
        city: str,
        now: datetime | None = None,
        limit: int = 100,
        include_location_only: bool = False,
    ) -> list[EffectiveRestaurant]:
        """List only published/effective claims, grouped per restaurant.

        Strict callers require a recommendation signal. The lightweight meal
        flow may additionally recall accepted location/transport clues as
        lower-priority discovery candidates. Dynamic-only entities and latest
        manually rejected claims never pass this projection.
        """

        entities = self.list_effective_entities(
            city=city,
            entity_type="restaurant",
            # Scan the bounded projection before applying the restaurant
            # recommendation-signal filter; dynamic-only entities must not
            # crowd static candidates out of a small requested limit.
            limit=self.MAX_LIST_LIMIT,
            now=now,
        )
        signals = {
            "recommendation_reason",
            "recommended_dish",
            "suitable_scene",
            "taste",
            "atmosphere",
            "queue_experience",
            "pitfall_tip",
        }
        location_signals = {"location_description", "transport_suggestion"}
        eligible = [
            (entity, bool(signals.intersection({claim.predicate for claim in entity.claims})))
            for entity in entities
            if signals.intersection({claim.predicate for claim in entity.claims})
            or (
                include_location_only
                and location_signals.intersection({claim.predicate for claim in entity.claims})
            )
        ]
        eligible.sort(key=lambda row: (not row[1], normalize_name(row[0].name), row[0].entity_id))
        restaurants = [
            EffectiveRestaurant(
                entity_id=entity.entity_id,
                name=entity.name,
                normalized_name=entity.normalized_name,
                city=entity.city,
                claims=entity.claims,
            )
            for entity, _recommended in eligible
        ]
        return restaurants[:limit]

    @staticmethod
    def _entity_type(value: str | Enum) -> str:
        value = value.value if isinstance(value, Enum) else str(value)
        value = value.strip().casefold()
        if value not in {"attraction", "itinerary_tip", "restaurant"}:
            raise ValueError("invalid entity_type")
        return value

    def _validate_listing(self, city: str, limit: int) -> str:
        if not city or not city.strip() or not 1 <= int(limit) <= self.MAX_LIST_LIMIT:
            raise ValueError("invalid knowledge listing arguments")
        return city.strip().casefold()

    @staticmethod
    def _base_query() -> str:
        return """
            SELECT c.*, e.entity_type, e.canonical_name, e.normalized_name, e.city,
                   i.source_url, d.id AS decision_id, d.decision, d.decided_value_json
            FROM knowledge_claims c
            JOIN knowledge_entities e ON e.id=c.entity_id
            JOIN knowledge_items i ON i.id=c.item_id
            JOIN knowledge_artifacts a ON a.id=c.artifact_id
            LEFT JOIN knowledge_decisions d ON d.id = (
                SELECT d2.id FROM knowledge_decisions d2
                WHERE d2.claim_id=c.id ORDER BY d2.created_at DESC, d2.id DESC LIMIT 1
            )
        """

    def _find_entity_claims(
        self,
        *,
        entity_type: str,
        city: str,
        limit: int,
        now: datetime | None = None,
    ) -> list[EffectiveKnowledgeClaim]:
        """Shared bounded effective projection query; never source text."""

        sql = self._base_query() + """
            WHERE e.entity_type=? AND e.status != 'merged' AND i.status != 'recycled'
              AND lower(e.city)=?
              AND (c.policy_status='published' OR d.decision IN ('accept','edit'))
              AND COALESCE(d.decision,'accept') != 'reject'
              AND substr(a.content_text, c.evidence_start + 1,
                         c.evidence_end - c.evidence_start) = c.evidence_text
            ORDER BY c.created_at DESC, c.id
            LIMIT ?
        """
        with self.database.connect() as connection:
            rows = connection.execute(sql, (entity_type, city, int(limit))).fetchall()
        return self._claims_from_rows(rows, now=now)

    @staticmethod
    def _claims_from_rows(rows, *, now: datetime | None = None) -> list[EffectiveKnowledgeClaim]:
        # ``now`` remains explicit for callers that need a stable projection
        # timestamp. Claims currently expose a conservative 180-day validity
        # window but are not silently filtered by it.
        _ = now or datetime.now(timezone.utc)
        result: list[EffectiveKnowledgeClaim] = []
        for row in rows:
            try:
                value = json.loads(
                    row["decided_value_json"]
                    if row["decision"] == "edit"
                    else row["value_json"]
                )
            except (TypeError, json.JSONDecodeError):
                continue
            try:
                confirmed = datetime.fromisoformat(
                    row["created_at"].replace("Z", "+00:00")
                )
            except (AttributeError, TypeError, ValueError):
                # Corrupt timestamps are not useful effective claims.
                continue
            result.append(
                EffectiveKnowledgeClaim(
                    claim_id=row["id"],
                    item_id=row["item_id"],
                    entity_id=row["entity_id"],
                    entity_type=row["entity_type"],
                    entity_name=row["canonical_name"],
                    city=row["city"],
                    predicate=row["predicate"],
                    value=value,
                    evidence_text=row["evidence_text"],
                    source_url=row["source_url"],
                    confirmed_at=row["created_at"],
                    valid_until=(confirmed + timedelta(days=180)).isoformat(),
                    decision=row["decision"],
                    decision_id=row["decision_id"],
                    fact_type=row["fact_type"] if "fact_type" in row.keys() else "soft",
                )
            )
        return result
