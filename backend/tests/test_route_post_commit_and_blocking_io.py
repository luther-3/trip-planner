"""Regressions for post-commit trip follow-ups and legacy sync map adapters."""

import asyncio
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.api.main import create_app
from app.api.routes import map as map_routes
from app.api.routes import poi as poi_routes
from app.config import Settings
from app.models.planning import (
    PlanningKnowledgeClaim,
    PlanningKnowledgeContext,
    PlanningKnowledgeRef,
    PlanningResult,
    PlanningRunStatus,
)
from app.models.schemas import RouteRequest, TripPlan


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        app_env="test",
        app_access_password="password",
        app_data_dir=tmp_path,
        amap_api_key="test-key",
        llm_api_key="test-key",
    )


def _plan(request) -> TripPlan:
    return TripPlan(
        city=request.city,
        start_date=request.start_date,
        end_date=request.end_date,
        days=[],
        overall_suggestions="isolated regression plan",
    )


class _LegacyAgent:
    def plan_trip(self, request):
        return _plan(request)


class _TrustedAgentWithUsedKnowledge:
    def plan_trip_with_metadata(self, request, *, run_id: str) -> PlanningResult:
        claim = PlanningKnowledgeClaim(
            claim_id="claim-used-by-plan",
            entity_id="museum-1",
            entity_type="attraction",
            entity_name="Museum",
            normalized_name="museum",
            predicate="recommendation_reason",
            value="Worth a visit",
            fact_type="curated",
            evidence_text="Local note used by the planner",
            source_url="https://example.test/note",
            prompt_eligible=True,
            usage_basis="used_fact",
        )
        reference = PlanningKnowledgeRef(
            claim_id=claim.claim_id,
            entity_type=claim.entity_type,
            entity_id=claim.entity_id,
            entity_name=claim.entity_name,
            predicate=claim.predicate,
            evidence_text=claim.evidence_text,
            source_url=claim.source_url,
            target_pointer="/days/0/attractions/0",
            usage_basis="used_fact",
        )
        return PlanningResult(
            plan=_plan(request),
            run_id=run_id,
            status=PlanningRunStatus.SUCCESS,
            sources=(),
            call_budget=0,
            calls_used=0,
            knowledge_context=PlanningKnowledgeContext(
                city=request.city, attractions=(claim,)
            ),
            knowledge_used_refs=(reference,),
        )


class _FailingRestaurantEnsurer:
    def ensure_current(self, _trip_id: str) -> None:
        raise RuntimeError("isolated restaurant enqueue failure")


def _app(tmp_path: Path, agent) -> TestClient:
    application = create_app(_settings(tmp_path))
    application.state.trip_planner_factory = lambda: agent
    return TestClient(application)


def _login(client: TestClient) -> None:
    assert client.post("/api/auth/login", json={"password": "password"}).status_code == 200


def _post_plan(client: TestClient) -> object:
    return client.post(
        "/api/trip/plan",
        json={
            "city": "Test City",
            "start_date": "2026-09-01",
            "end_date": "2026-09-01",
            "travel_days": 1,
            "transportation": "public_transit",
            "accommodation": "budget",
        },
        headers={"Origin": "http://testserver"},
    )


def test_legacy_trip_stays_successful_if_restaurant_enqueue_fails(tmp_path: Path) -> None:
    with _app(tmp_path, _LegacyAgent()) as client:
        client.app.state.restaurant_run_ensurer = _FailingRestaurantEnsurer()
        _login(client)
        response = _post_plan(client)

    assert response.status_code == 200
    assert response.json()["success"] is True
    with sqlite3.connect(tmp_path / "trip_planner.sqlite3") as connection:
        assert connection.execute("SELECT COUNT(*) FROM trips").fetchone()[0] == 1


def test_trusted_post_save_failure_keeps_success_and_used_knowledge_refs(tmp_path: Path) -> None:
    with _app(tmp_path, _TrustedAgentWithUsedKnowledge()) as client:
        client.app.state.restaurant_run_ensurer = _FailingRestaurantEnsurer()
        _login(client)
        response = _post_plan(client)

    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["planning"]["status"] == "success"
    with sqlite3.connect(tmp_path / "trip_planner.sqlite3") as connection:
        assert connection.execute("SELECT COUNT(*) FROM trips").fetchone()[0] == 1
        assert connection.execute("SELECT status FROM planning_runs").fetchone()[0] == "success"
        refs = connection.execute(
            "SELECT claim_id,target_pointer FROM planning_knowledge_refs"
        ).fetchall()
        assert refs == [("claim-used-by-plan", "/days/0/attractions/0")]


_ROUTE_CASES = [
    pytest.param(
        map_routes,
        "search_poi",
        "get_amap_service",
        "search_poi",
        ("museum", "Test City", True),
        [],
        id="map-search-poi",
    ),
    pytest.param(
        map_routes,
        "get_weather",
        "get_amap_service",
        "get_weather",
        ("Test City",),
        [],
        id="map-weather",
    ),
    pytest.param(
        map_routes,
        "plan_route",
        "get_amap_service",
        "plan_route",
        (RouteRequest(origin_address="A", destination_address="B"),),
        {"distance": 100, "duration": 60, "route_type": "walking", "description": "test"},
        id="map-route",
    ),
    pytest.param(
        poi_routes,
        "get_poi_detail",
        "get_amap_service",
        "get_poi_detail",
        ("poi-test",),
        {},
        id="poi-detail",
    ),
    pytest.param(
        poi_routes,
        "search_poi",
        "get_amap_service",
        "search_poi",
        ("museum", "Test City"),
        [],
        id="poi-search",
    ),
    pytest.param(
        poi_routes,
        "get_attraction_photo",
        "get_unsplash_service",
        "get_photo_url",
        ("Museum",),
        "https://images.example.test/photo.jpg",
        id="poi-photo",
    ),
]


@pytest.mark.parametrize(
    "route_module,handler_name,getter_name,method_name,args,result", _ROUTE_CASES
)
def test_map_and_poi_sync_io_yields_event_loop(
    monkeypatch,
    route_module,
    handler_name,
    getter_name,
    method_name,
    args,
    result,
) -> None:
    entered = threading.Event()
    release = threading.Event()
    provider_threads: list[int] = []

    def blocking_provider(*_args, **_kwargs):
        provider_threads.append(threading.get_ident())
        entered.set()
        if not release.wait(timeout=2):
            raise TimeoutError("test did not release the controlled provider")
        return result

    provider = SimpleNamespace(**{method_name: blocking_provider})
    monkeypatch.setattr(route_module, getter_name, lambda: provider)

    # Only a deadlock fallback: a correct route lets the loop probe run and
    # releases the provider itself before this timer fires.
    fallback_release = threading.Timer(3, release.set)
    fallback_release.daemon = True

    async def invoke() -> int:
        loop_thread = threading.get_ident()
        fallback_release.start()
        task = asyncio.create_task(getattr(route_module, handler_name)(*args))
        assert await asyncio.wait_for(asyncio.to_thread(entered.wait, 4), timeout=5)
        assert not release.is_set()
        assert await asyncio.sleep(0, result=True)
        assert not task.done()
        assert not release.is_set()
        release.set()
        await asyncio.wait_for(task, timeout=5)
        return loop_thread

    try:
        loop_thread = asyncio.run(invoke())
    finally:
        release.set()
        fallback_release.cancel()

    assert entered.is_set()
    assert provider_threads and provider_threads[0] != loop_thread
