from datetime import date, datetime, timezone
import json

import pytest

from app.adapters.hotel.amap import HotelAmapError, HotelPOI, HotelRouteFact
from app.db import Database
from app.models.hotels import HotelArtifactKind, HotelSearchContext, TransportPreference
from app.models.schemas import TripPlan
from app.repositories.hotel_decision_repository import HotelDecisionRepository
from app.repositories.hotel_import_repository import HotelImportRepository
from app.repositories.hotel_property_repository import HotelPropertyRepository
from app.repositories.hotel_session_repository import HotelSessionRepository
from app.repositories.trip_repository import TripRepository
from app.services.hotel_decision_pipeline import HotelDecisionPipeline
from app.storage.hotel_storage import HotelStorage


def _plan() -> TripPlan:
    return TripPlan.model_validate(
        {
            "city": "杭州",
            "start_date": "2026-09-01",
            "end_date": "2026-09-03",
            "days": [
                {
                    "date": "2026-09-01",
                    "day_index": 0,
                    "description": "测试",
                    "transportation": "公共交通",
                    "accommodation": "",
                    "attractions": [
                        {
                            "name": "西湖",
                            "address": "杭州",
                            "location": {"longitude": 120.15, "latitude": 30.25},
                            "visit_duration": 120,
                            "description": "测试",
                        }
                    ],
                    "meals": [],
                }
            ],
            "overall_suggestions": "测试",
        }
    )


class FakeAmap:
    async def nearby_metro_entrances(self, location, **_kwargs):
        if location.longitude > 120.3:
            raise HotelAmapError("amap_unavailable", "fake unavailable", retryable=True)
        return [HotelPOI("metro-1", "地铁 A 口", "杭州", 120.101, 30.201)]

    async def route(self, origin, destination, *, city, mode):
        del city
        distance = 1000 if mode == "walking" else 5000
        return HotelRouteFact(distance, 600, 100, 1 if mode == "transit" else 0, mode)


def _setup(tmp_path, longitudes=(120.1,)):
    database = Database(tmp_path)
    database.initialize()
    trips = TripRepository(database)
    trip_id = trips.save(_plan())
    sessions = HotelSessionRepository(database, trips)
    context = HotelSearchContext(
        check_in_date=date(2026, 9, 1),
        check_out_date=date(2026, 9, 3),
        adults=2,
        children=0,
        rooms=1,
        currency="CNY",
        max_total_price_minor=200_000,
        transportation=TransportPreference.PUBLIC_TRANSIT,
        center_preference=True,
    )
    session = sessions.create(trip_id, context, idempotency_key="session-key")
    storage = HotelStorage(
        tmp_path, max_bytes=1_000_000, max_count=4, max_pixels=1_000_000,
        quota_bytes=10_000_000,
    )
    imports = HotelImportRepository(database, storage)
    imported = imports.create_text(
        session.session_id,
        "人工 OTA 样本",
        purpose="main",
        source_platform="ctrip",
        captured_at=datetime.now(timezone.utc),
    )
    drafts = []
    confirmed = []
    with database.transaction() as connection:
        connection.execute("DELETE FROM jobs")
        for index, longitude in enumerate(longitudes):
            property_id = f"property-{index}"
            source_ref = f"source-{index}"
            connection.execute(
                "INSERT INTO hotel_properties(id,city,canonical_name,longitude,latitude,resolution_status,created_at,updated_at) VALUES (?,?,?, ?,30.2,'resolved','now','now')",
                (property_id, "杭州", f"酒店{index}", longitude),
            )
            connection.execute(
                "INSERT INTO hotel_property_source_ids(id,provider,source_property_id,property_id,created_at) VALUES (?,?,?,?, 'now')",
                (f"mapping-{index}", "ctrip", source_ref, property_id),
            )
            drafts.append({"rating_text": "4.8", "review_count": 100})
            confirmed.append(
                {
                    "draft_index": index,
                    "include": True,
                    "hotel_name": f"酒店{index}",
                    "address": "杭州",
                    "displayed_price_minor": 50_000 + index * 1_000,
                    "price_scope": "stay_total_all_rooms",
                    "tax_status": "included",
                    "availability": "available",
                    "source_offer_ref": source_ref,
                }
            )
    artifact_id = imports.append_artifact(
        imported.import_id,
        kind=HotelArtifactKind.EXTRACTION_JSON,
        content_text=json.dumps({"offers": drafts}),
        provider="fake",
        model_id="fake",
        prompt_version="v1",
        source_hash="hash",
    )
    imports.confirm(
        imported.import_id,
        expected_artifact_id=artifact_id,
        offers=confirmed,
        idempotency_key_hash="confirm-key",
    )
    decisions = HotelDecisionRepository(database)
    created = decisions.create(
        session.session_id,
        confirmed_import_ids=[imported.import_id],
        accepted_area_ids=[],
        include_departure_calculation=False,
        idempotency_key="decision-key",
        config_snapshot={"max_external_calls": 100, "metro_walk_max_meters": 1000},
    )
    return database, decisions, created.decision_id


@pytest.mark.asyncio
async def test_decision_pipeline_pins_routes_and_recovers_after_refresh(tmp_path) -> None:
    database, decisions, decision_id = _setup(tmp_path, (120.1, 120.2))
    job = decisions.jobs.lease_next("worker", lease_seconds=60)
    assert job is not None
    await HotelDecisionPipeline(decisions, HotelPropertyRepository(database), FakeAmap()).process(job)
    detail = decisions.get_detail(decision_id)
    refreshed = HotelDecisionRepository(database).get_detail(decision_id)
    assert detail["status"] == "completed"
    assert detail["summary"]["eligible_count"] == 2
    assert [item["candidate_slot"] for item in detail["candidates"][:2]] == ["strict_1", "strict_2"]
    assert all(item["metro_entrance_walk_meters"] <= 1000 for item in detail["candidates"])
    assert len(detail["routes"]) == 6
    assert refreshed["input_hash"] == detail["input_hash"]
    assert refreshed["inputs"] == detail["inputs"]


@pytest.mark.asyncio
async def test_decision_pipeline_reports_partial_without_inventing_failed_routes(tmp_path) -> None:
    database, decisions, decision_id = _setup(tmp_path, (120.1, 120.4))
    job = decisions.jobs.lease_next("worker", lease_seconds=60)
    await HotelDecisionPipeline(decisions, HotelPropertyRepository(database), FakeAmap()).process(job)
    detail = decisions.get_detail(decision_id)
    assert detail["status"] == "partial"
    assert detail["summary"]["route_unknown_count"] == 1
    unknown = next(item for item in detail["candidates"] if item["eligibility"] == "route_unknown")
    assert unknown["route_metric_ids"] == []


@pytest.mark.asyncio
async def test_decision_pipeline_returns_failed_when_no_candidate_has_routes(tmp_path) -> None:
    database, decisions, decision_id = _setup(tmp_path, (120.4,))
    job = decisions.jobs.lease_next("worker", lease_seconds=60)
    await HotelDecisionPipeline(decisions, HotelPropertyRepository(database), FakeAmap()).process(job)
    detail = decisions.get_detail(decision_id)
    assert detail["status"] == "failed"
    assert detail["summary"]["no_solution_reason"] == "hotel_no_eligible_candidates"
    assert detail["candidates"][0]["eligibility"] == "route_unknown"
