from datetime import date

import pytest

from app.adapters.hotel.amap import HotelAmapError, HotelPOI, HotelRouteFact
from app.db import Database
from app.models.hotels import HotelSearchContext, TransportPreference
from app.models.schemas import TripPlan
from app.repositories.hotel_session_repository import HotelSessionRepository
from app.repositories.trip_repository import TripRepository
from app.services.hotel_discovery_pipeline import (
    ExternalCallBudget,
    HotelDiscoveryPipeline,
)


def plan(with_coordinates: bool = True) -> TripPlan:
    location = {"longitude": 120.0, "latitude": 30.0} if with_coordinates else None
    attraction = {
        "name": "景点",
        "address": "杭州",
        "location": location,
        "visit_duration": 60,
        "description": "测试",
    }
    if not with_coordinates:
        attraction.pop("location")
        attractions = []
    else:
        attractions = [attraction]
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
                    "attractions": attractions,
                    "meals": [],
                }
            ],
            "overall_suggestions": "测试",
        }
    )


def context(mode=TransportPreference.PUBLIC_TRANSIT) -> HotelSearchContext:
    return HotelSearchContext(
        check_in_date=date(2026, 9, 1),
        check_out_date=date(2026, 9, 3),
        adults=2,
        children=0,
        rooms=1,
        currency="CNY",
        max_total_price_minor=200000,
        transportation=mode,
        center_preference=True,
    )


class FakeProvider:
    async def nearby_metro_entrances(self, _location):
        return [
            HotelPOI("S1", "地铁一", "", 120.000, 30.000),
            HotelPOI("S1", "重复", "", 120.000, 30.000),
            HotelPOI("S2", "过近站", "", 120.005, 30.000),
            HotelPOI("S3", "地铁三", "", 120.030, 30.000),
        ]

    async def route(self, origin, destination, *, city, mode):
        return HotelRouteFact(
            1000,
            600 if origin.longitude < 120.02 else 700,
            100,
            0,
            mode,
        )

    async def nearby_hotels(self, location):
        return [
            HotelPOI("H1", "候选酒店", "杭州", location.longitude, location.latitude),
            HotelPOI("H1", "重复酒店", "杭州", location.longitude, location.latitude),
        ]

    async def nearby_labels(self, location):
        return [HotelPOI("L1", "商圈", "杭州", location.longitude, location.latitude)]


def setup(tmp_path, with_coordinates=True):
    database = Database(tmp_path)
    database.initialize()
    trips = TripRepository(database)
    trip_id = trips.save(plan(with_coordinates))
    sessions = HotelSessionRepository(database, trips)
    created = sessions.create(trip_id, context(), idempotency_key="idem")
    return database, sessions, created.session_id


@pytest.mark.asyncio
async def test_transit_areas_are_spaced_and_discovered_hotels_are_deduplicated(tmp_path) -> None:
    database, sessions, session_id = setup(tmp_path)
    pipeline = HotelDiscoveryPipeline(sessions, FakeProvider(), max_external_calls=50)
    job = sessions.jobs.lease_next("worker", lease_seconds=60)
    assert job is not None
    await pipeline.process(job)
    with database.connect() as connection:
        areas = connection.execute(
            "SELECT name,center_longitude FROM hotel_recommended_areas ORDER BY center_longitude"
        ).fetchall()
        hotels = connection.execute("SELECT * FROM hotel_discovered_properties").fetchall()
        session = connection.execute(
            "SELECT status,summary_json FROM hotel_search_sessions WHERE id=?", (session_id,)
        ).fetchone()
    assert [row["name"] for row in areas] == ["地铁一", "地铁三"]
    assert len(hotels) == 1 and hotels[0]["status"] == "pending_price"
    assert session["status"] == "ready"


@pytest.mark.asyncio
async def test_external_budget_and_missing_anchor_fail_honestly(tmp_path) -> None:
    _, sessions, _ = setup(tmp_path)
    pipeline = HotelDiscoveryPipeline(sessions, FakeProvider(), max_external_calls=1)
    job = sessions.jobs.lease_next("worker", lease_seconds=60)
    with pytest.raises(Exception) as budget:
        await pipeline.process(job)
    assert getattr(budget.value, "code", None) == "hotel_external_budget_exhausted"

    database = Database(tmp_path / "missing")
    database.initialize()
    trips = TripRepository(database)
    trip_id = trips.save(plan(False))
    missing_sessions = HotelSessionRepository(database, trips)
    missing_sessions.create(trip_id, context(), idempotency_key="missing")
    missing_job = missing_sessions.jobs.lease_next("worker", lease_seconds=60)
    with pytest.raises(Exception) as missing:
        await HotelDiscoveryPipeline(missing_sessions, FakeProvider()).process(missing_job)
    assert getattr(missing.value, "code", None) == "hotel_anchor_missing"


@pytest.mark.asyncio
async def test_area_call_budget_object_stops_before_extra_provider_call() -> None:
    budget = ExternalCallBudget(1)
    budget.consume()
    with pytest.raises(HotelAmapError) as error:
        budget.consume()
    assert error.value.code == "hotel_external_budget_exhausted"


@pytest.mark.asyncio
async def test_missing_short_transit_leg_falls_back_to_verified_walking(tmp_path) -> None:
    class NoShortTransitProvider(FakeProvider):
        async def route(self, origin, destination, *, city, mode):
            if mode == "transit" and origin.longitude < 120.02:
                raise HotelAmapError(
                    "hotel_route_unavailable", "no transit route", retryable=False
                )
            if mode == "walking":
                return HotelRouteFact(1800, 1200, 1800, 0, mode)
            return await super().route(origin, destination, city=city, mode=mode)

    database, sessions, session_id = setup(tmp_path)
    pipeline = HotelDiscoveryPipeline(
        sessions, NoShortTransitProvider(), max_external_calls=50,
        walk_fallback_max_meters=2000,
    )
    job = sessions.jobs.lease_next("worker", lease_seconds=60)
    assert job is not None
    await pipeline.process(job)
    with database.connect() as connection:
        session = connection.execute(
            "SELECT status FROM hotel_search_sessions WHERE id=?", (session_id,)
        ).fetchone()
    assert session["status"] in {"ready", "partial"}
