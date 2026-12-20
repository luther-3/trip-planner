import pytest

from app.db import Database
from app.repositories.hotel_property_repository import (
    HotelPropertyError,
    HotelPropertyRepository,
)


def test_property_candidate_requires_explicit_resolution_and_appends_decision(tmp_path) -> None:
    database = Database(tmp_path)
    database.initialize()
    repository = HotelPropertyRepository(database)
    property_id = repository.create_candidate(
        city="杭州",
        name="全季酒店（西湖店）",
        address="杭州市测试路 1 号",
        longitude=120.1,
        latitude=30.2,
    )
    with database.connect() as connection:
        issue = connection.execute(
            "SELECT id FROM hotel_review_issues WHERE target_id=? AND status='open'",
            (property_id,),
        ).fetchone()
    repository.resolve_property(
        property_id,
        expected_issue_id=issue["id"],
        provider="ctrip",
        source_property_id="ctrip-1",
    )
    with database.connect() as connection:
        prop = connection.execute(
            "SELECT resolution_status FROM hotel_properties WHERE id=?", (property_id,)
        ).fetchone()
        resolved = connection.execute(
            "SELECT status,resolution_json FROM hotel_review_issues WHERE id=?",
            (issue["id"],),
        ).fetchone()
    assert prop["resolution_status"] == "resolved"
    assert resolved["status"] == "resolved" and "local_user" in resolved["resolution_json"]


def test_source_mapping_cannot_silently_merge_properties_or_cities(tmp_path) -> None:
    database = Database(tmp_path)
    database.initialize()
    repository = HotelPropertyRepository(database)
    first = repository.create_candidate(city="杭州", name="汉庭 A")
    second = repository.create_candidate(city="上海", name="汉庭 A")
    with database.connect() as connection:
        issues = {
            row["target_id"]: row["id"]
            for row in connection.execute(
                "SELECT id,target_id FROM hotel_review_issues WHERE status='open'"
            )
        }
    repository.resolve_property(
        first, expected_issue_id=issues[first], provider="meituan", source_property_id="same"
    )
    repository.resolve_property(second, expected_issue_id=issues[second])
    with pytest.raises(HotelPropertyError) as error:
        repository.bind_source(second, "meituan", "same")
    assert error.value.code == "hotel_property_city_conflict"


def test_amap_poi_id_is_exact_and_city_bound(tmp_path) -> None:
    database = Database(tmp_path)
    database.initialize()
    repository = HotelPropertyRepository(database)
    first = repository.create_candidate(city="杭州", name="酒店", amap_poi_id="B001")
    assert repository.create_candidate(city="杭州", name="酒店别名", amap_poi_id="B001") == first
    with pytest.raises(HotelPropertyError):
        repository.create_candidate(city="上海", name="酒店", amap_poi_id="B001")
