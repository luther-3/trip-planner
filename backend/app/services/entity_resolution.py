"""Conservative deterministic entity normalization and matching."""

from dataclasses import dataclass
import re
import unicodedata

from ..db import Database
from ..models.knowledge import EntityType


AMBIGUITY_MARKERS = ("可能", "大概", "疑似", "也许", "不确定", "某家", "附近")


def normalize_name(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).strip().casefold()
    return re.sub(r"[\s·•・\-_（）()]+", "", normalized)


@dataclass(frozen=True)
class EntityMatch:
    entity_id: str | None
    normalized_name: str
    deterministic: bool
    review_reason: str | None = None


class EntityResolver:
    def __init__(self, database: Database) -> None:
        self.database = database

    def resolve(self, entity_type: EntityType, name: str, city: str | None) -> EntityMatch:
        normalized = normalize_name(name)
        clean_city = city.strip() if city else None
        ambiguous = (
            not normalized
            or any(marker in name for marker in AMBIGUITY_MARKERS)
            or clean_city is None
            or any(marker in clean_city for marker in AMBIGUITY_MARKERS)
        )
        with self.database.connect() as connection:
            row = connection.execute(
                """SELECT id FROM knowledge_entities
                   WHERE entity_type = ? AND normalized_name = ? AND city IS ? AND status != 'merged'
                   ORDER BY created_at LIMIT 1""",
                (entity_type.value, normalized, clean_city),
            ).fetchone()
        if row:
            return EntityMatch(row["id"], normalized, not ambiguous, "entity_ambiguous" if ambiguous else None)
        return EntityMatch(None, normalized, not ambiguous, "entity_ambiguous" if ambiguous else None)
