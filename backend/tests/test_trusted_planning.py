"""Batch 1 trusted Python AMap boundary regression coverage."""

import asyncio
import json
from pathlib import Path
import inspect
import sqlite3
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from hello_agents import SimpleAgent as SDKSimpleAgent
from fastapi.testclient import TestClient

from app.adapters.planning.amap import AmapPlanningMapProvider
from app.adapters.planning.base import PlanningMapSnapshot
from app.agents import trip_planner_agent
from app.agents.trip_planner_agent import MultiAgentTripPlanner, TripPlanningError
from app.api.main import create_app
from app import db as db_module
from app.config import Settings
from app.db import Database
from app.models.planning import (
    PlanningProviderResult,
    PlanningResult,
    PlanningRunStatus,
    ProviderBudget,
    ProviderStatus,
)
from app.models.schemas import (
    Attraction,
    DayPlan,
    Location,
    POIInfo,
    TripPlan,
    TripRequest,
    WeatherInfo,
)
from app.repositories.planning_repository import PlanningRunRepository
from app.repositories.trip_repository import TripRepository, TripVersionConflictError


class FakeAmapService:
    is_configured = True

    def __init__(self, *, weather: list[WeatherInfo] | None = None, timeout: bool = False):
        self.weather = weather or []
        self.timeout = timeout
        self.thread_ids: list[int] = []
        self.search_calls: list[tuple[str, str, bool]] = []

    def search_poi(self, keywords, city, citylimit):
        self.thread_ids.append(threading.get_ident())
        self.search_calls.append((keywords, city, citylimit))
        if self.timeout:
            raise TimeoutError("provider secret should not leak")
        return [
            POIInfo(
                id="poi-1",
                name="Museum",
                type="科教文化服务;博物馆",
                address="1 Main Street",
                location=Location(longitude=120.0, latitude=30.0),
            )
        ]

    def get_weather(self, city):
        self.thread_ids.append(threading.get_ident())
        if self.timeout:
            raise TimeoutError("provider secret should not leak")
        return self.weather


def _request(days: int = 1) -> TripRequest:
    return TripRequest(
        city="Test City",
        start_date="2026-09-01",
        end_date=f"2026-09-{days:02d}",
        travel_days=days,
        transportation="public_transit",
        accommodation="budget",
    )


def _plan(request: TripRequest, *, name: str = "Museum") -> TripPlan:
    days = [
        DayPlan(
            date=(request.start_date if index == 0 else f"2026-09-{index + 1:02d}"),
            day_index=index,
            description="",
            transportation="public_transit",
            accommodation="budget",
            attractions=[
                Attraction(
                    name=name,
                    address="",
                    location=Location(longitude=120, latitude=30),
                    visit_duration=60,
                    description="",
                )
            ],
        )
        for index in range(request.travel_days)
    ]
    return TripPlan(
        city=request.city,
        start_date=request.start_date,
        end_date=request.end_date,
        days=days,
        overall_suggestions="",
    )


def _source(
    purpose: str,
    status: ProviderStatus = ProviderStatus.SUCCESS,
    *,
    error_code: str | None = None,
    used: int = 1,
) -> PlanningProviderResult:
    return PlanningProviderResult(
        provider="amap",
        purpose=purpose,
        status=status,
        data=[],
        source_ref=f"amap:{purpose}:test" if status in {ProviderStatus.SUCCESS, ProviderStatus.PARTIAL} else None,
        captured_at="2026-09-09T00:00:00+00:00",
        budget=ProviderBudget(limit=2, used=used),
        error_code=error_code,
    )


def test_core_planner_module_has_no_mcp_or_uvx_path() -> None:
    source = inspect.getsource(trip_planner_agent)
    assert "MCPTool" not in source
    assert "amap-mcp-server" not in source
    assert "uvx" not in source


def test_concurrent_planner_calls_have_isolated_agent_history(monkeypatch) -> None:
    barrier = threading.Barrier(2)
    agent_calls: list[int] = []
    model_messages: list[list[dict[str, str]]] = []
    observations_lock = threading.Lock()

    class FakeLLM:
        def invoke(self, messages: list[dict[str, str]], **_kwargs: object) -> str:
            with observations_lock:
                model_messages.append(list(messages))
            barrier.wait(timeout=5)
            query = next(message["content"] for message in reversed(messages) if message["role"] == "user")
            city = next(line.removeprefix("- 城市: ") for line in query.splitlines() if line.startswith("- 城市: "))
            return json.dumps({
                "city": city,
                "start_date": "2026-09-01",
                "end_date": "2026-09-01",
                "days": [{"date": "2026-09-01", "day_index": 0, "attractions": [{
                    "name": "Museum", "address": "", "location": {"longitude": 120, "latitude": 30},
                    "visit_duration": 60, "description": "",
                }]}],
            }, ensure_ascii=False)

    class TrackingSimpleAgent(SDKSimpleAgent):
        def run(self, input_text: str, **kwargs: object) -> str:
            with observations_lock:
                agent_calls.append(id(self))
            return super().run(input_text, **kwargs)

    monkeypatch.setattr(trip_planner_agent, "SimpleAgent", TrackingSimpleAgent)
    planner = MultiAgentTripPlanner(provider=object(), llm=FakeLLM())
    context = {
        "verified_attractions": {"status": "success", "data": [{
            "id": "museum", "name": "Museum", "address": "Museum Road",
            "location": {"longitude": 120, "latitude": 30},
        }]},
        "weather": {"status": "unavailable", "data": []},
        "knowledge": {"attractions": [], "itinerary_tips": [], "restaurants": []},
        "provider_call_budget": 0,
        "provider_calls_used": 0,
    }
    request_a = _request().model_copy(update={"city": "Trip A"})
    request_b = _request().model_copy(update={"city": "Trip B"})

    with ThreadPoolExecutor(max_workers=2) as pool:
        plans = list(pool.map(
            lambda request: planner._generate_plan_window(request, context),
            (request_a, request_b),
        ))

    assert {plan.city for plan in plans} == {"Trip A", "Trip B"}
    assert len(agent_calls) == 2
    assert len(set(agent_calls)) == 2
    assert len(model_messages) == 2
    for messages in model_messages:
        assert [message["role"] for message in messages] == ["system", "user"]
        query = messages[-1]["content"]
        assert ("Trip A" in query) != ("Trip B" in query)


def test_amap_provider_success_and_budget() -> None:
    service = FakeAmapService(
        weather=[
            WeatherInfo(
                date="2026-09-01",
                day_weather="clear",
                night_weather="clear",
                day_temp=28,
                night_temp=18,
            )
        ]
    )
    provider = AmapPlanningMapProvider(service, max_external_calls=2)
    snapshot = asyncio.run(
        provider.collect(
            city="Test City",
            start_date="2026-09-01",
            end_date="2026-09-01",
        )
    )
    assert snapshot.attractions.status == ProviderStatus.SUCCESS
    assert snapshot.weather.status == ProviderStatus.SUCCESS
    assert snapshot.attractions.source_ref.startswith("amap:")
    assert snapshot.weather.captured_at
    assert snapshot.calls_used == 2
    assert snapshot.call_budget == 2
    assert service.search_calls[0] == ("景点", "Test City", True)
    assert service.thread_ids
    assert all(thread_id != threading.get_ident() for thread_id in service.thread_ids)


def test_planner_does_not_use_food_preference_as_attraction_keywords() -> None:
    service = FakeAmapService()
    planner = MultiAgentTripPlanner(
        provider=AmapPlanningMapProvider(service, max_external_calls=2), llm=object()
    )
    request = _request().model_copy(update={"preferences": ["美食"]})

    snapshot = planner._collect_provider(request)

    assert snapshot.attractions.status == ProviderStatus.SUCCESS
    assert service.search_calls[0] == ("景点", "Test City", True)
    planner_context = planner._build_planning_context(snapshot)
    assert "- 偏好: 美食" in planner._build_planner_query(request, planner_context)


def _poi(poi_id: str, name: str, poi_type: str) -> POIInfo:
    return POIInfo(
        id=poi_id,
        name=name,
        type=poi_type,
        address="测试地址",
        location=Location(longitude=120.0, latitude=30.0),
    )


def test_generic_attraction_search_filters_non_attraction_pois() -> None:
    class TypedService:
        is_configured = True

        def search_poi(self, _keywords, _city, _citylimit):
            return [
                _poi("scenic", "景区", "风景名胜;风景名胜"),
                _poi("mall", "购物中心", "购物服务;商场;购物中心"),
                _poi("street", "特色商业街", "购物服务;特色商业街"),
                _poi("food", "阿福板凳面", "050000"),
                _poi("hotel", "某酒店", "100000"),
                _poi("retail", "普通服装店", "购物服务;服装鞋包"),
                _poi("traffic", "地铁站", "交通设施服务;地铁站"),
                _poi("address", "某道路", "地名地址信息;道路名"),
            ]

    result = asyncio.run(
        AmapPlanningMapProvider(TypedService()).search_attractions("重庆", "景点")
    )

    assert result.status == ProviderStatus.SUCCESS
    assert [item.id for item in result.data] == ["scenic", "mall", "street"]
    assert result.error_code is None


def test_generic_attraction_search_all_non_attractions_is_not_found() -> None:
    class NonAttractionService:
        is_configured = True

        def search_poi(self, _keywords, _city, _citylimit):
            return [
                _poi("food", "火锅", "050000"),
                _poi("hotel", "某酒店", "100000"),
                _poi("retail", "普通商店", "购物服务;服装鞋包"),
                _poi("traffic", "公交站", "交通设施服务;公交车站"),
                _poi("address", "某地址", "地名地址信息;普通地名"),
            ]

    result = asyncio.run(
        AmapPlanningMapProvider(NonAttractionService()).search_attractions("重庆", "景点")
    )

    assert result.status == ProviderStatus.FAILED
    assert result.data == []
    assert result.source_ref is None
    assert result.error_code == "amap_attractions_not_found"


def test_weather_partial_is_explicit_and_missing_dates_are_unknown() -> None:
    service = FakeAmapService(
        weather=[
            WeatherInfo(
                date="2026-09-01",
                day_weather="clear",
                night_weather="clear",
                day_temp=28,
                night_temp=18,
            )
        ]
    )
    result = asyncio.run(
        AmapPlanningMapProvider(service).get_weather(
            "Test City", "2026-09-01", "2026-09-02"
        )
    )
    assert result.status == ProviderStatus.PARTIAL
    assert result.missing == ("2026-09-02",)
    assert result.error_code == "amap_weather_partial"
    payload = result.planner_payload()
    assert payload["unknown"] is True
    assert "provider secret" not in repr(payload)


def test_unconfigured_and_timeout_results_are_structured() -> None:
    unavailable = asyncio.run(
        AmapPlanningMapProvider(None).search_attractions("Test City")
    )
    assert unavailable.status == ProviderStatus.UNAVAILABLE
    assert unavailable.error_code == "amap_not_configured"
    assert unavailable.source_ref is None

    timeout = asyncio.run(
        AmapPlanningMapProvider(FakeAmapService(timeout=True)).search_attractions(
            "Test City"
        )
    )
    assert timeout.status == ProviderStatus.FAILED
    assert timeout.error_code == "amap_timeout"
    assert "provider secret" not in repr(timeout.planner_payload())


def test_planner_context_drops_provider_error_text() -> None:
    planner = MultiAgentTripPlanner(provider=object(), llm=object())
    request = _request()
    context = {
        "verified_attractions": _source("attractions", error_code="amap_timeout").planner_payload(),
        "weather": _source("weather", ProviderStatus.FAILED, error_code="SECRET_PROVIDER_TEXT").planner_payload(),
        "provider_call_budget": 2,
        "provider_calls_used": 2,
    }
    query = planner._build_planner_query(request, context)
    assert "SECRET_PROVIDER_TEXT" not in query
    assert "provider secret" not in query
    assert '"unknown": true' in query


def test_real_planner_failure_shape_is_structurally_normalized() -> None:
    fixture = Path(__file__).parent / "fixtures" / "trusted_planning" / "deepseek_v4_flash_missing_structure.json"
    payload = json.loads(fixture.read_text(encoding="utf-8"))
    request = _request()
    planner = MultiAgentTripPlanner(provider=object(), llm=object())
    normalized = planner._parse_response(json.dumps(payload), request)

    day = normalized.days[0]
    assert day.day_index == 0
    assert day.date == request.start_date
    assert day.description == ""
    assert day.transportation == request.transportation
    assert day.accommodation == request.accommodation
    assert day.meals == []
    assert normalized.overall_suggestions == ""
    assert normalized.budget is not None
    assert normalized.budget.total == 640
    # Facts supplied by the model remain untouched by structural normalization.
    assert normalized.days[0].attractions[0].address == "model supplied address"


def test_unverified_attraction_is_still_rejected_after_normalization() -> None:
    request = _request()
    planner = MultiAgentTripPlanner(provider=object(), llm=object())
    payload = {
        "city": request.city,
        "start_date": request.start_date,
        "end_date": request.end_date,
        "days": [
            {
                "date": request.start_date,
                "day_index": 1,
                "attractions": [
                    {
                        "name": "Not From Provider",
                        "address": "model address",
                        "location": {"longitude": 120, "latitude": 30},
                        "visit_duration": 60,
                        "description": "",
                    }
                ],
            }
        ],
    }
    plan = planner._parse_response(json.dumps(payload), request)
    with pytest.raises(TripPlanningError) as raised:
        planner._apply_verified_attractions(
            plan,
            {
                "data": [
                    {
                        "id": "poi-1",
                        "name": "Museum",
                        "address": "1 Main Street",
                        "location": {"longitude": 120, "latitude": 30},
                    }
                ]
            },
        )
    assert raised.value.code == "planner_attraction_unverified"


def test_planner_validation_failure_keeps_provider_provenance(monkeypatch) -> None:
    attraction = PlanningProviderResult(
        provider="amap",
        purpose="attractions",
        status=ProviderStatus.SUCCESS,
        data=[POIInfo(id="poi-1", name="Museum", type="museum", address="1 Main Street", location=Location(longitude=120, latitude=30))],
        source_ref="amap:poi-search:test",
        captured_at="2026-09-09T00:00:00+00:00",
        budget=ProviderBudget(limit=2, used=1),
    )
    weather = _source("weather", ProviderStatus.PARTIAL, error_code="amap_weather_partial", used=2)
    snapshot = PlanningMapSnapshot(attractions=attraction, weather=weather)

    class Provider:
        def collect_sync(self, **_kwargs):
            return snapshot

    planner = MultiAgentTripPlanner(provider=Provider(), llm=object())
    monkeypatch.setattr(
        planner,
        "_generate_plan",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            TripPlanningError("model detail", code="planner_attraction_unverified")
        ),
    )

    with pytest.raises(TripPlanningError) as raised:
        planner.plan_trip_with_metadata(_request(), run_id="run-provenance")

    assert raised.value.run_id == "run-provenance"
    assert raised.value.sources == (attraction, weather)
    assert raised.value.call_budget == 2
    assert raised.value.calls_used == 2


def test_migration_19_to_20_preserves_old_trip_as_legacy(tmp_path: Path) -> None:
    database = Database(tmp_path)
    original_migrations = db_module.MIGRATIONS
    original_latest = db_module.LATEST_SCHEMA_VERSION
    trip_id = str(uuid.uuid4())
    version_id = str(uuid.uuid4())
    payload = json.dumps(_plan(_request()).model_dump(mode="json"), ensure_ascii=False, sort_keys=True)
    try:
        db_module.MIGRATIONS = original_migrations[:19]
        db_module.LATEST_SCHEMA_VERSION = 19
        database.initialize()
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) VALUES(?,?, 'now','now',1,'Test City','2026-09-01','2026-09-01',?)",
                (trip_id, version_id, payload),
            )
            connection.execute(
                "INSERT INTO trip_versions(id,trip_id,version_no,parent_version_id,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) VALUES(?,?,1,NULL,1,'hash','Test City','2026-09-01','2026-09-01',?,'now')",
                (version_id, trip_id, payload),
            )
        db_module.MIGRATIONS = original_migrations
        db_module.LATEST_SCHEMA_VERSION = original_latest
        database.initialize()
        with database.connect() as connection:
            row = connection.execute(
                "SELECT generation_source,planning_run_id FROM trip_versions WHERE id=?",
                (version_id,),
            ).fetchone()
            assert tuple(row) == ("legacy", None)
            assert connection.execute("SELECT COUNT(*) FROM planning_runs").fetchone()[0] == 0
            assert connection.execute("PRAGMA user_version").fetchone()[0] == original_latest
    finally:
        db_module.MIGRATIONS = original_migrations
        db_module.LATEST_SCHEMA_VERSION = original_latest


def test_trip_repository_rejects_binding_to_finished_run(tmp_path: Path) -> None:
    database = Database(tmp_path)
    database.initialize()
    runs = PlanningRunRepository(database)
    run = runs.start(_request(), call_budget=2)
    runs.finish(run.id, status=PlanningRunStatus.FAILED, calls_used=0, error_code="test")
    with pytest.raises(TripVersionConflictError):
        TripRepository(database).save(_plan(_request()), planning_run_id=run.id)
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM trips").fetchone()[0] == 0


class TrustedSuccessAgent:
    def plan_trip_with_metadata(self, request, *, run_id: str):
        return PlanningResult(
            plan=_plan(request),
            run_id=run_id,
            status=PlanningRunStatus.PARTIAL,
            sources=(
                _source("attractions"),
                _source("weather", ProviderStatus.PARTIAL, error_code="amap_weather_partial", used=2),
            ),
            call_budget=2,
            calls_used=2,
        )


class TrustedFailureAgent:
    def plan_trip_with_metadata(self, request, *, run_id: str):
        raise TripPlanningError(
            "internal provider detail must not be returned",
            code="attractions_unavailable",
            run_id=run_id,
            sources=(
                _source("attractions", ProviderStatus.FAILED, error_code="amap_attractions_failed"),
                _source("weather", ProviderStatus.UNAVAILABLE, error_code="amap_not_configured", used=0),
            ),
            call_budget=2,
            calls_used=1,
        )


class ExplodingTrustedAgent:
    def plan_trip_with_metadata(self, request, *, run_id: str):
        raise RuntimeError("database/provider internals must not escape")


def _client(tmp_path: Path, agent) -> TestClient:
    settings = Settings(
        _env_file=None,
        app_env="test",
        app_access_password="password",
        app_data_dir=tmp_path,
        amap_api_key="test",
        llm_api_key="test",
    )
    app = create_app(settings)
    app.state.trip_planner_factory = lambda: agent
    return TestClient(app)


def test_api_exposes_partial_sources_and_trip_version_binding(tmp_path: Path) -> None:
    with _client(tmp_path, TrustedSuccessAgent()) as client:
        assert client.post("/api/auth/login", json={"password": "password"}).status_code == 200
        response = client.post(
            "/api/trip/plan",
            json=_request().model_dump(),
            headers={"Origin": "http://testserver"},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["planning"]["status"] == "partial"
        assert body["planning"]["calls_used"] == 2
        assert {item["status"] for item in body["planning"]["sources"]} == {"success", "partial"}
        trip_id = body["trip_id"]
        loaded = client.get(f"/api/trips/{trip_id}").json()
        assert loaded["planning"]["trip_version_id"]
        assert loaded["planning"]["status"] == "partial"
    with sqlite3.connect(tmp_path / "trip_planner.sqlite3") as connection:
        row = connection.execute(
            "SELECT generation_source,planning_run_id FROM trip_versions"
        ).fetchone()
        assert row[0] == "planning"
        assert row[1]


def test_attraction_failure_does_not_save_trip_and_finishes_run(tmp_path: Path) -> None:
    with _client(tmp_path, TrustedFailureAgent()) as client:
        assert client.post("/api/auth/login", json={"password": "password"}).status_code == 200
        response = client.post(
            "/api/trip/plan",
            json=_request().model_dump(),
            headers={"Origin": "http://testserver"},
        )
        assert response.status_code == 502
        assert "internal provider detail" not in response.text
    with sqlite3.connect(tmp_path / "trip_planner.sqlite3") as connection:
        assert connection.execute("SELECT COUNT(*) FROM trips").fetchone()[0] == 0
        assert connection.execute("SELECT status FROM planning_runs").fetchone()[0] == "failed"
        assert connection.execute("SELECT COUNT(*) FROM planning_source_attempts").fetchone()[0] == 2


def test_trusted_unexpected_failure_finishes_run_without_trip(tmp_path: Path) -> None:
    with _client(tmp_path, ExplodingTrustedAgent()) as client:
        assert client.post("/api/auth/login", json={"password": "password"}).status_code == 200
        response = client.post(
            "/api/trip/plan",
            json=_request().model_dump(),
            headers={"Origin": "http://testserver"},
        )
        assert response.status_code == 500
        assert "database/provider internals" not in response.text
    with sqlite3.connect(tmp_path / "trip_planner.sqlite3") as connection:
        assert connection.execute("SELECT COUNT(*) FROM trips").fetchone()[0] == 0
        row = connection.execute("SELECT status,error_code FROM planning_runs").fetchone()
        assert row == ("failed", "planning_persistence_failed")


def test_old_trip_is_identifiable_as_legacy(tmp_path: Path) -> None:
    database = Database(tmp_path)
    database.initialize()
    trip_id = TripRepository(database).save(_plan(_request()))
    with _client(tmp_path, TrustedSuccessAgent()) as client:
        assert client.post("/api/auth/login", json={"password": "password"}).status_code == 200
        response = client.get(f"/api/trips/{trip_id}")
        assert response.status_code == 200
        assert response.json()["planning"]["legacy"] is True
        assert response.json()["planning"]["status"] == "legacy"
