"""Validate and project hotel opening-date and brand evidence."""

from datetime import date, datetime, timezone
import re
from urllib.parse import urlsplit

from ..adapters.audit.base import SourceFailure
from ..adapters.audit.official_fact_extract import extract_hotel_official_facts
from ..adapters.audit.official_page import SafeOfficialPageProvider
from ..models.hotels import EvidenceField, EvidenceSourceKind, OpeningPrecision
from ..repositories.hotel_property_repository import (
    HotelPropertyError,
    HotelPropertyRepository,
)


class HotelEvidenceService:
    def __init__(
        self,
        repository: HotelPropertyRepository,
        official_pages: SafeOfficialPageProvider | None = None,
    ) -> None:
        self.repository = repository
        self.official_pages = official_pages

    async def ingest_official_page(self, property_id: str, url: str) -> list[str]:
        if self.official_pages is None:
            raise HotelPropertyError("official_page_not_configured", "官方页面读取未配置")
        with self.repository.database.connect() as connection:
            row = connection.execute(
                "SELECT canonical_name FROM hotel_properties WHERE id=?", (property_id,)
            ).fetchone()
        if row is None:
            raise HotelPropertyError("hotel_property_not_found", "酒店物业不存在")
        page = await self.official_pages.fetch(url)
        if isinstance(page, SourceFailure):
            raise HotelPropertyError(page.error_code, page.message)
        facts = extract_hotel_official_facts(page, property_name=row["canonical_name"])
        created: list[str] = []
        provider = (urlsplit(page.url).hostname or "official").lower()
        for fact in facts:
            if not fact.entity_matched:
                continue
            created.append(
                self.record_fact(
                    property_id,
                    field=fact.field,
                    value=fact.value,
                    precision=fact.precision,
                    source_kind=EvidenceSourceKind.OFFICIAL_PAGE,
                    provider=provider,
                    source_platform=None,
                    source_url=page.url,
                    title=page.title,
                    excerpt=fact.excerpt,
                    entity_matched=True,
                )
            )
        return created

    def record_fact(
        self,
        property_id: str,
        *,
        field: EvidenceField,
        value: str,
        precision: OpeningPrecision | None,
        source_kind: EvidenceSourceKind,
        provider: str,
        source_platform: str | None,
        source_url: str | None,
        title: str | None,
        excerpt: str,
        entity_matched: bool = False,
        captured_at: datetime | None = None,
        trusted_single_source: bool = False,
    ) -> str:
        if field == EvidenceField.OPENING_DATE:
            self._validate_opening(value, precision, excerpt)
        return self.repository.add_evidence(
            property_id,
            field=field,
            value=value,
            precision=precision,
            source_kind=source_kind,
            provider=provider,
            source_platform=source_platform,
            source_url=source_url,
            title=title,
            excerpt=excerpt,
            captured_at=captured_at or datetime.now(timezone.utc),
            valid_until=None,
            entity_matched=entity_matched,
            trusted_single_source=trusted_single_source,
        )

    def record_trusted_ota_opening(self, property_id: str, *, source_platform: str, excerpt: str, captured_at: datetime | None = None) -> str:
        trusted={"ctrip","meituan","fliggy"}
        if source_platform not in trusted:
            raise HotelPropertyError("hotel_opening_source_untrusted", "该平台开业年份需要人工审核")
        if re.search(r"装修|翻新|重装|升级|开业\s*/\s*装修", excerpt):
            raise HotelPropertyError("hotel_opening_evidence_rejected", "装修或混合标签不能作为首次开业时间")
        match=re.search(r"(?<!\d)(20\d{2})年(?:首次|正式)?开业", excerpt)
        if match is None:
            raise HotelPropertyError("hotel_opening_evidence_rejected", "未找到明确开业年份")
        return self.record_fact(
            property_id,field=EvidenceField.OPENING_DATE,value=match.group(1),precision=OpeningPrecision.YEAR,
            source_kind=EvidenceSourceKind.ACCOMMODATION_SOURCE,provider=source_platform,
            source_platform=source_platform,source_url=None,title=None,excerpt=excerpt,
            entity_matched=True,captured_at=captured_at,
            trusted_single_source=True,
        )

    @staticmethod
    def _validate_opening(
        value: str, precision: OpeningPrecision | None, excerpt: str
    ) -> None:
        if precision is None:
            raise HotelPropertyError("hotel_evidence_invalid", "开业日期缺少精度")
        if re.search(r"装修|翻新|重装|更名|换牌|品牌升级", excerpt) and not re.search(
            r"首次开业|正式开业|开业时间|开业日期", excerpt
        ):
            raise HotelPropertyError(
                "hotel_opening_evidence_rejected", "装修或换牌时间不能作为首次开业时间"
            )
        try:
            if precision == OpeningPrecision.YEAR:
                if not re.fullmatch(r"20\d{2}", value):
                    raise ValueError
                date(int(value), 1, 1)
            elif precision == OpeningPrecision.MONTH:
                parsed = datetime.strptime(value, "%Y-%m")
                date(parsed.year, parsed.month, 1)
            else:
                date.fromisoformat(value)
        except ValueError as exc:
            raise HotelPropertyError("hotel_evidence_invalid", "开业日期格式非法") from exc
