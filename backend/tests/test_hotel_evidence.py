from datetime import datetime, timezone
import json

import pytest

from app.db import Database
from app.models.hotels import EvidenceField, EvidenceSourceKind, OpeningPrecision
from app.repositories.hotel_property_repository import (
    HotelPropertyError,
    HotelPropertyRepository,
)
from app.services.hotel_evidence_service import HotelEvidenceService


def setup_service(tmp_path):
    database = Database(tmp_path)
    database.initialize()
    repository = HotelPropertyRepository(database)
    property_id = repository.create_candidate(city="杭州", name="全季酒店（西湖店）")
    return database, repository, HotelEvidenceService(repository), property_id


def record(
    service,
    property_id,
    *,
    value="2025",
    provider="ctrip",
    kind=EvidenceSourceKind.ACCOMMODATION_SOURCE,
    excerpt="全季酒店（西湖店）开业时间：2025年",
    entity_matched=False,
):
    return service.record_fact(
        property_id,
        field=EvidenceField.OPENING_DATE,
        value=value,
        precision=OpeningPrecision.YEAR,
        source_kind=kind,
        provider=provider,
        source_platform=provider,
        source_url=f"https://{provider}.example/hotel?id=secret",
        title="酒店资料",
        excerpt=excerpt,
        entity_matched=entity_matched,
        captured_at=datetime.now(timezone.utc),
    )


def test_one_official_source_confirms_and_url_is_sanitized(tmp_path) -> None:
    database, repository, service, property_id = setup_service(tmp_path)
    evidence_id = record(
        service,
        property_id,
        provider="hotel-official",
        kind=EvidenceSourceKind.OFFICIAL_PAGE,
        entity_matched=True,
    )
    effective = repository.effective_evidence(property_id, EvidenceField.OPENING_DATE)
    assert effective.status == "confirmed" and effective.value == "2025"
    with database.connect() as connection:
        url = connection.execute(
            "SELECT source_url FROM hotel_property_evidence WHERE id=?", (evidence_id,)
        ).fetchone()[0]
    assert url == "https://hotel-official.example/hotel"


def test_two_independent_accommodation_sources_confirm_but_duplicates_do_not(tmp_path) -> None:
    _, repository, service, property_id = setup_service(tmp_path)
    first = record(service, property_id, provider="ctrip")
    duplicate = record(service, property_id, provider="ctrip")
    assert duplicate == first
    assert repository.effective_evidence(
        property_id, EvidenceField.OPENING_DATE
    ).status == "candidate"
    record(
        service,
        property_id,
        provider="meituan",
        excerpt="全季酒店（西湖店）于2025年开业，开业时间：2025年",
    )
    effective = repository.effective_evidence(property_id, EvidenceField.OPENING_DATE)
    assert effective.status == "confirmed" and len(effective.evidence_ids) == 2


def test_conflict_creates_review_and_manual_resolution_is_append_only(tmp_path) -> None:
    database, repository, service, property_id = setup_service(tmp_path)
    selected = record(
        service,
        property_id,
        value="2024",
        provider="official",
        kind=EvidenceSourceKind.OFFICIAL_PAGE,
        entity_matched=True,
        excerpt="全季酒店（西湖店）开业时间：2024年",
    )
    record(
        service,
        property_id,
        value="2025",
        provider="ctrip",
        excerpt="全季酒店（西湖店）开业时间：2025年",
    )
    assert repository.effective_evidence(
        property_id, EvidenceField.OPENING_DATE
    ).status == "conflict"
    with database.connect() as connection:
        issue = connection.execute(
            "SELECT id,updated_at FROM hotel_review_issues WHERE issue_kind='evidence_conflict' AND status='open'"
        ).fetchone()
        before = connection.execute(
            "SELECT COUNT(*) FROM hotel_property_evidence"
        ).fetchone()[0]
    resolution = repository.resolve_evidence_conflict(
        issue["id"],
        selected_evidence_id=selected,
        expected_updated_at=issue["updated_at"],
    )
    effective = repository.effective_evidence(property_id, EvidenceField.OPENING_DATE)
    assert effective.status == "confirmed" and effective.value == "2024"
    assert effective.evidence_ids == [resolution]
    with database.connect() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM hotel_property_evidence"
        ).fetchone()[0] == before + 1


def test_two_independent_sources_with_different_values_create_conflict(tmp_path) -> None:
    database, repository, service, property_id = setup_service(tmp_path)
    record(service, property_id, value="2024", provider="ctrip", excerpt="开业时间：2024年")
    record(service, property_id, value="2025", provider="meituan", excerpt="开业时间：2025年")
    assert repository.effective_evidence(
        property_id, EvidenceField.OPENING_DATE
    ).status == "conflict"
    with database.connect() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM hotel_review_issues WHERE issue_kind='evidence_conflict' AND status='open'"
        ).fetchone()[0] == 1


def test_year_precision_is_preserved_and_renovation_or_rebrand_is_rejected(tmp_path) -> None:
    _, repository, service, property_id = setup_service(tmp_path)
    record(service, property_id, provider="ctrip")
    candidate = repository.effective_evidence(property_id, EvidenceField.OPENING_DATE)
    assert candidate.status == "candidate"
    with pytest.raises(HotelPropertyError) as renovation:
        record(
            service,
            property_id,
            excerpt="全季酒店（西湖店）2025年装修",
        )
    assert renovation.value.code == "hotel_opening_evidence_rejected"
    with pytest.raises(HotelPropertyError):
        record(
            service,
            property_id,
            excerpt="全季酒店（西湖店）2025年换牌",
        )


def test_brand_aliases_are_allowlisted_and_unknown_brand_is_rejected(tmp_path) -> None:
    _, repository, service, property_id = setup_service(tmp_path)
    service.record_fact(
        property_id,
        field=EvidenceField.BRAND_ID,
        value="CitiGO 欢阁",
        precision=None,
        source_kind=EvidenceSourceKind.OFFICIAL_PAGE,
        provider="official",
        source_platform=None,
        source_url="https://hotel.example/brand",
        title="品牌",
        excerpt="全季酒店（西湖店）酒店品牌：CitiGO 欢阁",
        entity_matched=True,
    )
    assert repository.effective_evidence(
        property_id, EvidenceField.BRAND_ID
    ).value == "citigo"
    with pytest.raises(HotelPropertyError) as error:
        service.record_fact(
            property_id,
            field=EvidenceField.BRAND_ID,
            value="未确认品牌",
            precision=None,
            source_kind=EvidenceSourceKind.USER_PASTE,
            provider="user",
            source_platform=None,
            source_url=None,
            title=None,
            excerpt="品牌：未确认品牌",
        )
    assert error.value.code == "hotel_brand_not_allowed"


def test_trusted_ota_opening_year_is_precise_but_renovation_and_unknown_platform_are_rejected(tmp_path) -> None:
    database, _, service, property_id = setup_service(tmp_path)
    evidence_id = service.record_trusted_ota_opening(
        property_id, source_platform="ctrip", excerpt="酒店于2025年开业"
    )
    with database.connect() as connection:
        row = connection.execute(
            "SELECT value_json,precision,status FROM hotel_property_evidence WHERE id=?",
            (evidence_id,),
        ).fetchone()
    assert (json.loads(row["value_json"])["value"], row["precision"], row["status"]) == (
        "2025", "year", "confirmed"
    )
    with pytest.raises(HotelPropertyError, match="装修"):
        service.record_trusted_ota_opening(
            property_id, source_platform="meituan", excerpt="2025年开业/装修"
        )
    with pytest.raises(HotelPropertyError, match="人工审核"):
        service.record_trusted_ota_opening(
            property_id, source_platform="other", excerpt="2025年开业"
        )
