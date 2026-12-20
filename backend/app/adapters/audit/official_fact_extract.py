"""Deterministic extraction of a small set of official-page facts."""

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import re
from html.parser import HTMLParser

from .base import FactCandidate
from ...models.audit import AuthorityLevel, EvidenceSourceKind
from ...models.hotels import EvidenceField, OpeningPrecision


ALLOWED_FACT_TYPES = {"poi_identity", "opening_hours", "temporary_closure", "reservation_requirement", "reservation_type"}


@dataclass(frozen=True)
class HotelOfficialFact:
    field: EvidenceField
    value: str
    precision: OpeningPrecision | None
    excerpt: str
    entity_matched: bool


class _TextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.text_parts: list[str] = []
        self.json_ld: list[str] = []
        self._in_script = False
        self._script_type = ""

    def handle_starttag(self, tag, attrs):
        if tag.lower() == "script":
            self._in_script = True
            self._script_type = dict(attrs).get("type", "")

    def handle_endtag(self, tag):
        if tag.lower() == "script":
            self._in_script = False
            self._script_type = ""

    def handle_data(self, data):
        if self._in_script and self._script_type.lower() == "application/ld+json":
            self.json_ld.append(data)
        elif not self._in_script:
            self.text_parts.append(data)


def extract_official_facts(page, *, captured_at: datetime | None = None) -> list[FactCandidate]:
    now = captured_at or datetime.now(timezone.utc)
    parser = _TextParser()
    parser.feed(page.text)
    candidates: list[FactCandidate] = []
    for raw_json in parser.json_ld:
        try:
            payload = json.loads(raw_json)
        except (TypeError, json.JSONDecodeError):
            continue
        values = payload if isinstance(payload, list) else [payload]
        for value in values:
            if not isinstance(value, dict):
                continue
            if value.get("@type") in {"TouristAttraction", "Place", "LocalBusiness"} and value.get("name"):
                candidates.append(FactCandidate(EvidenceSourceKind.OFFICIAL_PAGE, AuthorityLevel.OFFICIAL, page.url,
                    {"type": "poi_identity", "name": str(value["name"])}, now, source_url=page.url, title=str(value["name"])))
            if value.get("openingHours"):
                candidates.append(FactCandidate(EvidenceSourceKind.OFFICIAL_PAGE, AuthorityLevel.OFFICIAL, page.url,
                    {"type": "opening_hours", "value": value["openingHours"]}, now, source_url=page.url))
    text = " ".join(" ".join(parser.text_parts).split())
    for match in re.finditer(r"(预约|需预约|实名预约|免预约)", text):
        start, end = max(0, match.start() - 80), min(len(text), match.end() + 120)
        excerpt = text[start:end]
        candidates.append(FactCandidate(EvidenceSourceKind.OFFICIAL_PAGE, AuthorityLevel.OFFICIAL, page.url,
            {"type": "reservation_requirement", "required": "免预约" not in match.group(0)}, now,
            source_url=page.url, excerpt=excerpt))
    return [candidate for candidate in candidates if candidate.fact.get("type") in ALLOWED_FACT_TYPES]


def extract_hotel_official_facts(page, *, property_name: str) -> list[HotelOfficialFact]:
    """Extract only explicit first-opening and allowlisted brand facts."""
    parser = _TextParser()
    parser.feed(page.text)
    text = " ".join(" ".join(parser.text_parts).split())
    normalized_name = re.sub(r"\s+", "", property_name).lower()
    normalized_text = re.sub(r"\s+", "", text).lower()
    entity_matched = normalized_name in normalized_text
    for raw_json in parser.json_ld:
        try:
            payload = json.loads(raw_json)
        except (TypeError, json.JSONDecodeError):
            continue
        values = payload if isinstance(payload, list) else [payload]
        for value in values:
            if isinstance(value, dict) and value.get("name"):
                candidate_name = re.sub(r"\s+", "", str(value["name"])).lower()
                entity_matched = entity_matched or candidate_name == normalized_name

    facts: list[HotelOfficialFact] = []
    opening_pattern = re.compile(
        r"(?:首次开业|正式开业|开业时间|开业日期)\s*[:：]?\s*"
        r"(20\d{2})(?:[年./-](\d{1,2}))?(?:[月./-](\d{1,2}))?日?"
    )
    for match in opening_pattern.finditer(text):
        context = text[max(0, match.start() - 20) : min(len(text), match.end() + 20)]
        year, month, day = match.groups()
        if day and month:
            value = f"{int(year):04d}-{int(month):02d}-{int(day):02d}"
            precision = OpeningPrecision.DAY
        elif month:
            value = f"{int(year):04d}-{int(month):02d}"
            precision = OpeningPrecision.MONTH
        else:
            value = year
            precision = OpeningPrecision.YEAR
        facts.append(
            HotelOfficialFact(
                EvidenceField.OPENING_DATE, value, precision, context, entity_matched
            )
        )

    brand_pattern = re.compile(
        r"(?:所属品牌|酒店品牌|品牌)\s*[:：]?\s*"
        r"(汉庭|你好|星程|桔子水晶|桔子|全季|CitiGO\s*欢阁|CitiGO|城际|漫心)",
        re.IGNORECASE,
    )
    for match in brand_pattern.finditer(text):
        context = text[max(0, match.start() - 30) : min(len(text), match.end() + 30)]
        facts.append(
            HotelOfficialFact(
                EvidenceField.BRAND_ID,
                match.group(1),
                None,
                context,
                entity_matched,
            )
        )
    return facts
