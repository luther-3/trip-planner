import json
from collections import Counter

import pytest
from fastapi.testclient import TestClient

from hello_agents import HelloAgentsException

from app.api.main import create_app
from app.config import Settings
from app.models.jobs import JobType
from app.repositories.job_repository import JobRepository
from app.services.job_dispatcher import JobDispatcher
from app.services.hotel_itinerary_finalize import HotelItineraryFinalizeHandler
from app.workers.job_worker import JobWorker
from app.services.hotel_itinerary_finalizer import build_attraction_tokens
from app.repositories.restaurant_repository import RestaurantRepository
from app.adapters.restaurant.amap import RestaurantAmapProvider
from app.models.schemas import Hotel, Location, Meal, POIInfo

from test_hotel_thin_flow import _finalizable_flow, _plan, _settings


def _flow_with_hard_gate(tmp_path):
    database, service, session_id, shortlist_id, digest, token = _finalizable_flow(tmp_path)
    selected = service.select_final_hotel(
        session_id,
        selection_token=token,
        expected_shortlist_id=shortlist_id,
        expected_digest=digest,
        idempotency_key="handler-final-1",
    )
    with database.transaction() as connection:
        connection.execute(
            "UPDATE hotel_properties SET longitude=?,latitude=? WHERE id=(SELECT property_id FROM hotel_list_candidates WHERE id=?)",
            (106.55, 29.55, token),
        )
        # The compatibility session also enqueues discovery.  Complete that
        # earlier-stage job so the shared worker leases finalization below.
        connection.execute(
            "UPDATE jobs SET status='succeeded' WHERE job_type=? AND target_id=?",
            (JobType.HOTEL_DISCOVER.value, session_id),
        )
    return database, service, session_id, shortlist_id, digest, token, selected


def _finalizer_output(plan):
    tokens = list(build_attraction_tokens(plan))
    return {
        "days": [
            {"date": plan.days[0].date, "attraction_tokens": [tokens[0]], "explanation": "第一天"},
            {"date": plan.days[1].date, "attraction_tokens": [tokens[1]], "explanation": "第二天"},
        ],
        "change_summary": "保持景点顺序",
        "hotel_return_explanation": "每天从同一酒店出发并返回",
    }


def _swapped_finalizer_output(plan):
    tokens = list(build_attraction_tokens(plan))
    return {
        "days": [
            {"date": plan.days[0].date, "attraction_tokens": [tokens[1]], "explanation": "交换后第一天"},
            {"date": plan.days[1].date, "attraction_tokens": [tokens[0]], "explanation": "交换后第二天"},
        ],
        "change_summary": "按最终安排交换景点",
        "hotel_return_explanation": "每天返回所选酒店",
    }


class _FakeLLM:
    def __init__(self, response=None, error=None, on_invoke=None):
        self.response = response
        self.error = error
        self.on_invoke = on_invoke
        self.calls = []

    def invoke(self, messages):
        self.calls.append(messages)
        if self.on_invoke:
            self.on_invoke()
        if self.error:
            raise self.error
        return self.response


class _RestaurantService:
    is_configured = True

    def __init__(self):
        self.calls = []

    def plan_route_coordinates(self, origin, destination, city, route_type):
        self.calls.append((origin, destination, city, route_type))
        return {"duration": 90, "distance": 1200}


def _seed_restaurant_anchor(database, session_id):
    with database.connect() as connection:
        row = connection.execute(
            "SELECT s.trip_id,s.trip_version_id,v.version_no,v.plan_hash FROM hotel_search_sessions s "
            "JOIN trip_versions v ON v.id=s.trip_version_id WHERE s.id=?", (session_id,)
        ).fetchone()
    repository = RestaurantRepository(database)
    run_id, _ = repository.create_run(
        trip_id=row["trip_id"], trip_version_id=row["trip_version_id"],
        trip_version_no=row["version_no"], plan_hash=row["plan_hash"],
        idempotency_key="restaurant-finalization",
    )
    repository.save_result(
        run_id,
        candidates=[{
            "id": "restaurant-candidate", "logical_key": "knowledge:restaurant",
            "display_name": "最终餐厅", "normalized_name": "最终餐厅", "city": "重庆",
            "source_kind": "knowledge", "source_ref": "knowledge:restaurant",
            "knowledge_entity_id": None, "knowledge_signals": {"atmosphere": ["quiet"]},
            "dynamic_status": "unknown", "reservation_status": "unknown",
            "resolution_status": "resolved", "eligibility": "eligible",
            "property_id": "restaurant-poi", "amap_poi_id": "restaurant-poi",
            "address": "餐厅地址", "location": {"longitude": 106.51, "latitude": 29.51},
            "evidence": [],
        }],
        route_metrics=[{
            "candidate_id": "restaurant-candidate", "day_pointer": "/days/0",
            "meal_segment": "lunch", "origin_ref": "origin", "destination_ref": "destination",
            "detour_seconds": 10, "status": "complete", "source_ref": "amap:route",
        }],
        anchors=[{
            "candidate_id": "restaurant-candidate", "day_pointer": "/days/0",
            "meal_segment": "lunch", "slot": "anchor_1", "detour_seconds": 10,
            "reason": "test", "risk": [],
        }], areas=[], source_attempts=[], summary={"anchors": 1}, status="ready",
    )
    return repository


def _worker(database, service, llm):
    jobs = JobRepository(database)
    handler = HotelItineraryFinalizeHandler(database, service.trips, lambda: llm)
    dispatcher = JobDispatcher({JobType.HOTEL_ITINERARY_FINALIZE: handler.process})
    return jobs, handler, JobWorker(jobs, dispatcher, poll_seconds=0.01, lease_seconds=30)


@pytest.mark.asyncio
async def test_finalization_rechecks_persisted_restaurant_anchor_and_adds_server_meal(tmp_path):
    database, service, session_id, _shortlist_id, _digest, _token, selected = _flow_with_hard_gate(tmp_path)
    repository = _seed_restaurant_anchor(database, session_id)
    plan = _plan()
    llm = _FakeLLM(response=json.dumps(_finalizer_output(plan), ensure_ascii=False))
    jobs = JobRepository(database)
    restaurant_service = _RestaurantService()
    handler = HotelItineraryFinalizeHandler(
        database, service.trips, lambda: llm,
        restaurant_repository=repository,
        restaurant_provider=RestaurantAmapProvider(restaurant_service),
    )
    dispatcher = JobDispatcher({JobType.HOTEL_ITINERARY_FINALIZE: handler.process})
    worker = JobWorker(jobs, dispatcher, poll_seconds=0.01, lease_seconds=30)
    assert await worker.run_once() is True
    finalized = service.trips.get_current_snapshot(
        database.connect().execute("SELECT trip_id FROM hotel_search_sessions WHERE id=?", (session_id,)).fetchone()[0]
    ).plan
    assert finalized.days[0].meals[0].name == "最终餐厅"
    with database.connect() as connection:
        confirmation = connection.execute(
            "SELECT finalization_summary_json FROM hotel_shortlist_confirmations WHERE finalization_job_id=?",
            (selected["job_id"],),
        ).fetchone()
    summary = json.loads(confirmation["finalization_summary_json"])["restaurant"]
    assert summary["status"] == "ready"
    assert summary["external_calls"] == 3
    assert summary["anchors"][0]["status"] == "included"
    assert summary["anchors"][0]["route_calls"] == 3
    assert summary["anchors"][0]["source_kind"] == "knowledge"
    assert summary["anchors"][0]["reason"] == "final_hotel_route_complete"
    assert summary["anchors"][0]["dynamic_status"] == "unknown"
    assert summary["anchors"][0]["reservation_status"] == "unknown"
    # RestaurantAmapProvider expands one route metric into exactly three
    # AMap coordinate calls.  The lunch route starts at the final hotel.
    assert len(restaurant_service.calls) == 3
    assert restaurant_service.calls[0][0] == Location(longitude=106.55, latitude=29.55)
    assert restaurant_service.calls[0][1] == Location(longitude=106.51, latitude=29.51)


@pytest.mark.asyncio
async def test_finalization_rechecks_anchor_on_final_day_without_changing_its_slot(tmp_path):
    database, service, session_id, _shortlist_id, _digest, _token, selected = _flow_with_hard_gate(tmp_path)
    repository = _seed_restaurant_anchor(database, session_id)
    plan = _plan()
    llm = _FakeLLM(response=json.dumps(_swapped_finalizer_output(plan), ensure_ascii=False))
    restaurant_service = _RestaurantService()
    handler = HotelItineraryFinalizeHandler(
        database, service.trips, lambda: llm,
        restaurant_repository=repository,
        restaurant_provider=RestaurantAmapProvider(restaurant_service),
    )
    worker = JobWorker(
        JobRepository(database),
        JobDispatcher({JobType.HOTEL_ITINERARY_FINALIZE: handler.process}),
        poll_seconds=0.01, lease_seconds=30,
    )

    assert await worker.run_once() is True
    with database.connect() as connection:
        trip_id = connection.execute(
            "SELECT trip_id FROM hotel_search_sessions WHERE id=?", (session_id,),
        ).fetchone()[0]
        finalization = connection.execute(
            "SELECT finalization_summary_json,result_trip_version_id FROM hotel_shortlist_confirmations WHERE finalization_job_id=?",
            (selected["job_id"],),
        ).fetchone()
    finalized = service.trips.get_current_snapshot(trip_id)
    summary = json.loads(finalization["finalization_summary_json"])
    anchor = summary["restaurant"]["anchors"][0]

    assert len(llm.calls) == 1
    assert len(restaurant_service.calls) == 3
    # The route's attraction destination is the new day-zero attraction;
    # the selected user slot itself remains day zero lunch.
    assert restaurant_service.calls[1][1] == plan.days[1].attractions[0].location
    assert finalized.version_id == finalization["result_trip_version_id"]
    assert finalized.plan.days[0].attractions[0].name == plan.days[1].attractions[0].name
    assert finalized.plan.days[0].meals[0].name == "最终餐厅"
    assert anchor["status"] == "included"
    assert anchor["day_pointer"] == "/days/0"
    assert anchor["meal_segment"] == "lunch"
    assert summary["restaurant"]["external_calls"] == 3


@pytest.mark.asyncio
async def test_job_worker_finalizes_once_and_persists_fact_preserving_child(tmp_path):
    database, service, session_id, shortlist_id, digest, token, selected = _flow_with_hard_gate(tmp_path)
    plan = _plan()
    llm = _FakeLLM(response=json.dumps(_finalizer_output(plan), ensure_ascii=False))
    _jobs, _handler, worker = _worker(database, service, llm)
    calls = llm.calls
    assert await worker.run_once() is True
    assert len(calls) == 1
    with database.connect() as connection:
        job = connection.execute(
            "SELECT id,status,error_code FROM jobs WHERE id=?", (selected["job_id"],)
        ).fetchone()
        confirmation = connection.execute(
            "SELECT selected_candidate_id,finalization_status,result_trip_version_id,finalization_summary_json "
            "FROM hotel_shortlist_confirmations WHERE finalization_job_id=?", (selected["job_id"],)
        ).fetchone()
        trip_id = connection.execute(
            "SELECT trip_id FROM hotel_search_sessions WHERE id=?", (session_id,)
        ).fetchone()[0]
        versions = connection.execute(
            "SELECT id,parent_version_id,created_by_job_id FROM trip_versions WHERE trip_id=? ORDER BY version_no",
            (trip_id,),
        ).fetchall()
        current = connection.execute(
            "SELECT current_version_id FROM trips WHERE id=?", (trip_id,)
        ).fetchone()[0]

    assert tuple(job) == (selected["job_id"], "succeeded", None)
    assert confirmation["selected_candidate_id"] == token
    assert confirmation["finalization_status"] == "succeeded"
    assert confirmation["result_trip_version_id"] == versions[-1]["id"] == current
    assert confirmation["finalization_summary_json"]
    assert json.loads(confirmation["finalization_summary_json"])["change_summary"] == "保持景点顺序"
    assert len(versions) == 2
    assert versions[-1]["parent_version_id"] == versions[0]["id"]
    assert versions[-1]["created_by_job_id"] == selected["job_id"]

    finalized = service.trips.get_current_snapshot(trip_id).plan
    assert Counter(
        json.dumps(a.model_dump(mode="json"), ensure_ascii=False, sort_keys=True)
        for day in finalized.days for a in day.attractions
    ) == Counter(
        json.dumps(a.model_dump(mode="json"), ensure_ascii=False, sort_keys=True)
        for day in plan.days for a in day.attractions
    )
    assert {day.hotel.name for day in finalized.days} == {"测试酒店"}
    assert {day.hotel.address for day in finalized.days} == {""}


@pytest.mark.asyncio
async def test_finalization_without_ready_meals_enqueues_projection_for_hotel_version(tmp_path):
    database, service, session_id, _shortlist_id, _digest, _token, selected = _flow_with_hard_gate(tmp_path)
    llm = _FakeLLM(response=json.dumps(_finalizer_output(_plan()), ensure_ascii=False))
    with database.connect() as connection:
        trip_id = connection.execute(
            "SELECT trip_id FROM hotel_search_sessions WHERE id=?", (session_id,),
        ).fetchone()[0]
    original = service.trips.get_current_snapshot(trip_id)
    restaurant_repository = RestaurantRepository(database)
    run_id, _created = restaurant_repository.create_run(
        trip_id=trip_id, trip_version_id=original.version_id,
        trip_version_no=original.version_no, plan_hash=original.plan_hash,
        idempotency_key="breakfast-only-before-finalization",
    )
    with database.transaction() as connection:
        connection.execute(
            "UPDATE restaurant_runs SET status='partial',summary_json=? WHERE id=?",
            (json.dumps({
                "mode": "meal_options_v1", "meal_options": [],
                "breakfast_options": [{
                    "day_pointer": "/days/0", "meal_segment": "breakfast",
                    "display_name": "酒店附近早餐：豆花", "cuisine_type": "早餐",
                    "area_label": "最终酒店附近", "source_kind": "system_rule",
                }],
            }, ensure_ascii=False), run_id),
        )

    class Ensurer:
        def __init__(self): self.calls = []
        def ensure_snapshot(self, snapshot, *, project_meals=False):
            self.calls.append((snapshot, project_meals))

    ensurer = Ensurer()
    handler = HotelItineraryFinalizeHandler(
        database, service.trips, lambda: llm,
        restaurant_repository=restaurant_repository, restaurant_ensurer=ensurer,
    )
    worker = JobWorker(
        JobRepository(database),
        JobDispatcher({JobType.HOTEL_ITINERARY_FINALIZE: handler.process}),
        poll_seconds=0.01, lease_seconds=30,
    )
    assert await worker.run_once() is True
    assert len(ensurer.calls) == 1
    snapshot, project_meals = ensurer.calls[0]
    assert project_meals is True and snapshot.version_no == 2
    assert {day.hotel.name for day in snapshot.plan.days} == {"测试酒店"}
    assert [meal.name for day in snapshot.plan.days for meal in day.meals] == ["酒店附近早餐：豆花"]
    assert not any(meal.type in {"lunch", "dinner"} for day in snapshot.plan.days for meal in day.meals)
    with database.connect() as connection:
        summary_row = connection.execute(
            "SELECT finalization_summary_json FROM hotel_shortlist_confirmations WHERE finalization_job_id=?",
            (selected["job_id"],),
        ).fetchone()
        assert connection.execute(
            "SELECT status FROM jobs WHERE id=?", (selected["job_id"],)
        ).fetchone()[0] == "succeeded"
    assert json.loads(summary_row["finalization_summary_json"])["restaurant"]["status"] == "partial"


@pytest.mark.asyncio
async def test_postcommit_restaurant_ensure_failure_keeps_final_trip_and_local_recovery(tmp_path):
    database, service, session_id, _shortlist_id, _digest, _token, selected = _flow_with_hard_gate(tmp_path)
    plan = _plan()
    llm = _FakeLLM(response=json.dumps(_finalizer_output(plan), ensure_ascii=False))

    class FailingEnsurer:
        def __init__(self):
            self.calls = []

        def ensure_snapshot(self, snapshot, *, project_meals=False):
            self.calls.append((snapshot, project_meals))
            raise RuntimeError("private provider detail must not be persisted")

    ensurer = FailingEnsurer()
    handler = HotelItineraryFinalizeHandler(
        database, service.trips, lambda: llm, restaurant_ensurer=ensurer,
    )
    worker = JobWorker(
        JobRepository(database),
        JobDispatcher({JobType.HOTEL_ITINERARY_FINALIZE: handler.process}),
        poll_seconds=0.01, lease_seconds=30,
    )

    assert await worker.run_once() is True
    assert len(llm.calls) == 1
    assert len(ensurer.calls) == 1 and ensurer.calls[0][1] is True
    with database.connect() as connection:
        job = connection.execute(
            "SELECT status,error_code FROM jobs WHERE id=?", (selected["job_id"],),
        ).fetchone()
        confirmation = connection.execute(
            "SELECT finalization_status,result_trip_version_id,finalization_summary_json "
            "FROM hotel_shortlist_confirmations WHERE finalization_job_id=?",
            (selected["job_id"],),
        ).fetchone()
        version_count = connection.execute(
            "SELECT COUNT(*) FROM trip_versions WHERE trip_id=(SELECT trip_id FROM hotel_search_sessions WHERE id=?)",
            (session_id,),
        ).fetchone()[0]
    assert tuple(job) == ("succeeded", None)
    assert confirmation["finalization_status"] == "succeeded"
    assert confirmation["result_trip_version_id"]
    assert version_count == 2
    summary = json.loads(confirmation["finalization_summary_json"])
    assert summary["restaurant"]["followup"] == {
        "status": "failed", "run_id": None, "job_id": None,
        "error_code": "restaurant_ensure_failed",
    }
    assert "private provider detail" not in confirmation["finalization_summary_json"]

    detail = service.detail(session_id)
    assert detail["stage"] == "completed"
    assert detail["final_selection"]["result_trip_version_id"] == confirmation["result_trip_version_id"]
    assert detail["finalization_job"]["status"] == "succeeded"
    assert detail["meal_completion"] == {
        "status": "failed", "run_id": None,
        "result_trip_version_id": confirmation["result_trip_version_id"],
        "error_code": "restaurant_ensure_failed",
    }

    # The existing meal-only recovery path retries against the committed
    # hotel version and does not invoke the finalization model again.
    from app.services.restaurant_run_ensurer import RestaurantRunEnsurer

    service.restaurant_ensurer = RestaurantRunEnsurer(
        RestaurantRepository(database), service.trips, enabled=True,
    )
    recovered = service.retry_meals(session_id)
    assert recovered["status"] == "processing"
    assert recovered["trip_version_id"] == confirmation["result_trip_version_id"]
    assert len(llm.calls) == 1
    with database.connect() as connection:
        run = connection.execute(
            "SELECT trip_version_id,config_snapshot,status FROM restaurant_runs WHERE id=?",
            (recovered["run_id"],),
        ).fetchone()
    assert run["trip_version_id"] == confirmation["result_trip_version_id"]
    assert json.loads(run["config_snapshot"])["project_meals"] is True
    assert run["status"] == "queued"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "expected_status"),
    [
        ("restaurant_disabled", "disabled"),
        ("version_conflict", "stale"),
        ("idempotency_conflict", "unavailable"),
    ],
)
async def test_postcommit_ensure_result_reason_is_not_reported_as_pending(tmp_path, reason, expected_status):
    from types import SimpleNamespace

    database, service, session_id, _shortlist_id, _digest, _token, selected = _flow_with_hard_gate(
        tmp_path / reason,
    )
    llm = _FakeLLM(response=json.dumps(_finalizer_output(_plan()), ensure_ascii=False))

    class ResultEnsurer:
        def ensure_snapshot(self, snapshot, *, project_meals=False):
            assert project_meals is True
            if reason == "restaurant_disabled":
                from app.services.restaurant_run_ensurer import RestaurantRunEnsurer

                return RestaurantRunEnsurer(
                    RestaurantRepository(database), service.trips, enabled=False,
                ).ensure_snapshot(snapshot, project_meals=True)
            return SimpleNamespace(run_id=None, job_id=None, reason=reason)

    handler = HotelItineraryFinalizeHandler(
        database, service.trips, lambda: llm, restaurant_ensurer=ResultEnsurer(),
    )
    worker = JobWorker(
        JobRepository(database),
        JobDispatcher({JobType.HOTEL_ITINERARY_FINALIZE: handler.process}),
        poll_seconds=0.01, lease_seconds=30,
    )
    assert await worker.run_once() is True
    detail = service.detail(session_id)
    assert detail["stage"] == "completed"
    assert detail["finalization_job"]["status"] == "succeeded"
    assert detail["meal_completion"]["status"] == expected_status
    assert detail["meal_completion"]["error_code"] == reason
    assert detail["meal_completion"]["run_id"] is None
    with database.connect() as connection:
        job_status = connection.execute(
            "SELECT status FROM jobs WHERE id=?", (selected["job_id"],),
        ).fetchone()[0]
    assert job_status == "succeeded"


@pytest.mark.asyncio
async def test_finalization_summary_marks_one_unverified_lunch_partial(tmp_path):
    database, service, session_id, _shortlist_id, _digest, _token, selected = _flow_with_hard_gate(tmp_path)
    with database.connect() as connection:
        trip_id = connection.execute(
            "SELECT trip_id FROM hotel_search_sessions WHERE id=?", (session_id,),
        ).fetchone()[0]
    original = service.trips.get_current_snapshot(trip_id)
    repository = RestaurantRepository(database)
    run_id, _created = repository.create_run(
        trip_id=trip_id, trip_version_id=original.version_id,
        trip_version_no=original.version_no, plan_hash=original.plan_hash,
        idempotency_key="one-unverified-lunch",
    )
    with database.transaction() as connection:
        connection.execute(
            "UPDATE restaurant_runs SET status='partial',summary_json=? WHERE id=?",
            (json.dumps({
                "mode": "meal_options_v1",
                "meal_options": [{
                    "day_pointer": "/days/0", "meal_segment": "lunch",
                    "display_name": "待核查本地餐厅", "cuisine_type": "小面",
                    "area_label": "旧区域说明", "source_kind": "local_knowledge",
                    "source_ref": "knowledge:unverified", "verification_status": "unverified",
                    "address": "旧分店地址", "location": {"longitude": 106.58, "latitude": 29.56},
                    "amap_poi_id": "unverified-poi",
                    "risks": ["门店位置未核实，不能保证顺路"],
                }],
                "breakfast_options": [],
            }, ensure_ascii=False), run_id),
        )
    plan = _plan()
    llm = _FakeLLM(response=json.dumps(_finalizer_output(plan), ensure_ascii=False))
    handler = HotelItineraryFinalizeHandler(
        database, service.trips, lambda: llm, restaurant_repository=repository,
    )
    worker = JobWorker(
        JobRepository(database),
        JobDispatcher({JobType.HOTEL_ITINERARY_FINALIZE: handler.process}),
        poll_seconds=0.01, lease_seconds=30,
    )

    assert await worker.run_once() is True
    finalized = service.trips.get_current_snapshot(trip_id)
    with database.connect() as connection:
        summary_row = connection.execute(
            "SELECT finalization_summary_json FROM hotel_shortlist_confirmations WHERE finalization_job_id=?",
            (selected["job_id"],),
        ).fetchone()
    summary = json.loads(summary_row["finalization_summary_json"])
    assert summary["restaurant"]["status"] == "partial"
    assert any(
        item.get("kind") == "meal_option"
        and (item.get("location_fit") or {}).get("status") == "unknown"
        for item in summary["restaurant"]["anchors"]
    )
    assert all(
        meal.location is None and meal.address is None
        for day in finalized.plan.days for meal in day.meals
        if meal.name == "待核查本地餐厅"
    )


@pytest.mark.asyncio
async def test_same_finalization_job_replay_does_not_call_llm_or_write_again(tmp_path):
    database, service, session_id, _shortlist_id, _digest, _token, selected = _flow_with_hard_gate(tmp_path)
    llm = _FakeLLM(response=json.dumps(_finalizer_output(_plan()), ensure_ascii=False))
    _jobs, handler, worker = _worker(database, service, llm)
    assert await worker.run_once() is True
    with database.connect() as connection:
        before_versions = connection.execute(
            "SELECT COUNT(*) FROM trip_versions WHERE trip_id=(SELECT trip_id FROM hotel_search_sessions WHERE id=?)",
            (session_id,),
        ).fetchone()[0]
        before_current = connection.execute(
            "SELECT current_version_id FROM trips WHERE id=(SELECT trip_id FROM hotel_search_sessions WHERE id=?)",
            (session_id,),
        ).fetchone()[0]
        row = connection.execute("SELECT * FROM jobs WHERE id=?", (selected["job_id"],)).fetchone()
    await handler.process(JobRepository._from_row(row))
    with database.connect() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM trip_versions WHERE trip_id=(SELECT trip_id FROM hotel_search_sessions WHERE id=?)",
            (session_id,),
        ).fetchone()[0] == before_versions
        assert connection.execute(
            "SELECT current_version_id FROM trips WHERE id=(SELECT trip_id FROM hotel_search_sessions WHERE id=?)",
            (session_id,),
        ).fetchone()[0] == before_current
    assert len(llm.calls) == 1


def test_final_restaurant_route_reverses_dinner_direction_and_respects_budget():
    from app.services.hotel_itinerary_finalize import FinalizationIntent

    plan = _plan()
    restaurant_service = _RestaurantService()
    provider = RestaurantAmapProvider(restaurant_service)
    candidate = {
        "display_name": "晚餐锚点", "source_kind": "knowledge",
        "source_ref": "knowledge:dinner", "resolution_status": "resolved",
        "location": {"longitude": 106.51, "latitude": 29.51},
        "dynamic_status": "unknown", "reservation_status": "unknown",
    }
    intent = FinalizationIntent(
        "job", "confirmation", "batch", "shortlist", "trip", "version", "hash",
        plan, Hotel(name="酒店", address="", location=Location(longitude=106.55, latitude=29.55)),
        "candidate", None, "fingerprint", "run", ({
            "id": "anchor", "candidate_id": "candidate", "day_pointer": "/days/0",
            "meal_segment": "dinner", "candidate": candidate,
        },),
    )
    handler = HotelItineraryFinalizeHandler(
        database=None, trips=None, llm_factory=lambda: None,
        restaurant_provider=provider, restaurant_max_external_calls=3,
    )
    result = handler._recheck_restaurants(intent)
    assert result[0]["final_hotel_route_status"] == "complete"
    assert len(restaurant_service.calls) == 3
    last_attraction = plan.days[0].attractions[-1].location
    hotel = intent.hotel.location
    assert restaurant_service.calls[0][0] == last_attraction
    assert restaurant_service.calls[0][1] == Location(**candidate["location"])
    assert restaurant_service.calls[1][0] == Location(**candidate["location"])
    assert restaurant_service.calls[1][1] == hotel

    # A second anchor cannot start a new three-call route once the budget is
    # exhausted; it is explicitly omitted later rather than blocking hotel
    # finalization.
    second = {**intent.restaurant_anchors[0], "id": "anchor-2", "candidate_id": "candidate-2"}
    result = handler._recheck_restaurants(
        FinalizationIntent(**{**intent.__dict__, "restaurant_anchors": (intent.restaurant_anchors[0], second)})
    )
    assert result[1]["final_hotel_route_status"] == "unknown"
    assert result[1]["final_hotel_route_reason"] == "final_hotel_route_budget_exhausted"
    assert len(restaurant_service.calls) == 6


def test_final_meal_return_route_uses_persisted_session_transportation(tmp_path):
    database, service, session_id, _shortlist_id, _digest, _token, selected = _flow_with_hard_gate(tmp_path)
    with database.connect() as connection:
        context_json = connection.execute(
            "SELECT context_json FROM hotel_search_sessions WHERE id=?", (session_id,)
        ).fetchone()[0]
    session_context = json.loads(context_json)
    session_context["transportation"] = "taxi"
    with database.transaction() as connection:
        connection.execute(
            "UPDATE hotel_search_sessions SET transportation='taxi',context_json=? WHERE id=?",
            (json.dumps(session_context, ensure_ascii=False), session_id),
        )
    repository = _seed_restaurant_anchor(database, session_id)
    restaurant_service = _RestaurantService()
    provider = RestaurantAmapProvider(restaurant_service)
    handler = HotelItineraryFinalizeHandler(
        database, service.trips, lambda: None,
        restaurant_repository=repository, restaurant_provider=provider,
        restaurant_max_external_calls=3,
    )
    with database.connect() as connection:
        batch_id = connection.execute(
            "SELECT target_id FROM jobs WHERE id=?", (selected["job_id"],)
        ).fetchone()[0]
        intent = handler._load_intent(connection, selected["job_id"], batch_id)

    assert intent.transportation == "taxi"
    result = handler._recheck_restaurants(intent)
    assert result[0]["final_hotel_route_status"] == "complete"
    assert len(restaurant_service.calls) == 3
    assert [call[3] for call in restaurant_service.calls] == ["driving"] * 3


@pytest.mark.asyncio
async def test_restaurant_anchor_choice_change_after_llm_is_cas_rejected(tmp_path):
    database, service, session_id, _shortlist_id, _digest, _token, selected = _flow_with_hard_gate(tmp_path)
    repository = _seed_restaurant_anchor(database, session_id)
    with database.connect() as connection:
        anchor_id = connection.execute("SELECT id FROM restaurant_anchors LIMIT 1").fetchone()[0]
    plan = _plan()
    restaurant_service = _RestaurantService()

    def change_restaurant_choice():
        repository.append_choice_event(anchor_id, event_type="dismiss", idempotency_key="dismiss-after-llm")

    llm = _FakeLLM(
        response=json.dumps(_finalizer_output(plan), ensure_ascii=False),
        on_invoke=change_restaurant_choice,
    )
    handler = HotelItineraryFinalizeHandler(
        database, service.trips, lambda: llm,
        restaurant_repository=repository,
        restaurant_provider=RestaurantAmapProvider(restaurant_service),
    )
    worker = JobWorker(
        JobRepository(database),
        JobDispatcher({JobType.HOTEL_ITINERARY_FINALIZE: handler.process}),
        poll_seconds=0.01, lease_seconds=30,
    )
    assert await worker.run_once() is True
    with database.connect() as connection:
        job = connection.execute("SELECT status,error_code FROM jobs WHERE id=?", (selected["job_id"],)).fetchone()
        confirmation = connection.execute(
            "SELECT finalization_status,result_trip_version_id FROM hotel_shortlist_confirmations WHERE id=?",
            (selected["confirmation_id"],),
        ).fetchone()
        trip_id = connection.execute("SELECT trip_id FROM hotel_search_sessions WHERE id=?", (session_id,)).fetchone()[0]
        versions = connection.execute("SELECT COUNT(*) FROM trip_versions WHERE trip_id=?", (trip_id,)).fetchone()[0]
    assert tuple(job) == ("failed", "finalization_stale")
    assert tuple(confirmation) == ("failed", None)
    assert versions == 1


@pytest.mark.asyncio
async def test_successful_worker_then_same_final_hotel_post_returns_completed_result(tmp_path):
    database, service, session_id, shortlist_id, digest, token, selected = _flow_with_hard_gate(tmp_path)
    llm = _FakeLLM(response=json.dumps(_finalizer_output(_plan()), ensure_ascii=False))
    _jobs, _handler, worker = _worker(database, service, llm)
    assert await worker.run_once() is True
    with database.connect() as connection:
        trip_id = connection.execute(
            "SELECT trip_id FROM hotel_search_sessions WHERE id=?", (session_id,)
        ).fetchone()[0]
        assert connection.execute(
            "SELECT COUNT(*) FROM trip_versions WHERE trip_id=?", (trip_id,)
        ).fetchone()[0] == 2

    app = create_app(Settings(
        _env_file=None,
        app_env="test",
        app_access_password="password",
        app_data_dir=tmp_path,
        job_worker_enabled=False,
    ))
    with TestClient(app) as client:
        app.state.settings.hotel_thin_flow_enabled = True
        login = client.post(
            "/api/auth/login", json={"password": "password"},
            headers={"Origin": "http://testserver"},
        )
        assert login.status_code == 200
        payload = {
            "selection_token": token,
            "expected_shortlist_id": shortlist_id,
            "expected_digest": digest,
        }
        replay = client.post(
            f"/api/hotel-flow/{session_id}/final-hotel",
            json=payload,
            headers={"Origin": "http://testserver", "Idempotency-Key": "handler-final-1"},
        )
        assert replay.status_code == 202, replay.text
        body = replay.json()
        assert body["confirmation_id"] == selected["confirmation_id"]
        assert body["job_id"] == selected["job_id"]
        assert body["stage"] == "completed"
        assert body["reused"] is True
        assert body["result_trip_version_id"]
        different_token = {**payload, "selection_token": "different-token"}
        conflict = client.post(
            f"/api/hotel-flow/{session_id}/final-hotel",
            json=different_token,
            headers={"Origin": "http://testserver", "Idempotency-Key": "handler-final-1"},
        )
        assert conflict.status_code == 409
        assert conflict.json()["detail"]["error_code"] == "idempotency_conflict"
        different_digest = {**payload, "expected_digest": "f" * 64}
        conflict_digest = client.post(
            f"/api/hotel-flow/{session_id}/final-hotel",
            json=different_digest,
            headers={"Origin": "http://testserver", "Idempotency-Key": "handler-final-1"},
        )
        assert conflict_digest.status_code == 409
        assert conflict_digest.json()["detail"]["error_code"] == "idempotency_conflict"
    with database.connect() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM trip_versions WHERE trip_id=?", (trip_id,)
        ).fetchone()[0] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("label", "response", "code"),
    [
        ("invalid_json", "not-json", "finalization_invalid_json"),
        ("unknown_token", "unknown", "finalization_tokens_invalid"),
        ("duplicate_token", "duplicate", "finalization_tokens_invalid"),
        ("missing_token", "missing", "finalization_tokens_invalid"),
        ("wrong_date", "wrong_date", "finalization_dates_invalid"),
    ],
)
async def test_worker_rejects_invalid_finalizer_output_without_trip_version(tmp_path, label, response, code):
    database, service, session_id, _shortlist_id, _digest, _token, selected = _flow_with_hard_gate(tmp_path / label)
    plan = _plan()
    output = _finalizer_output(plan)
    if response == "unknown":
        output["days"][0]["attraction_tokens"] = ["at_unknown"]
    elif response == "duplicate":
        output["days"][0]["attraction_tokens"] = [output["days"][0]["attraction_tokens"][0]] * 2
    elif response == "missing":
        output["days"][0]["attraction_tokens"] = []
    elif response == "wrong_date":
        output["days"][0]["date"] = "2026-09-03"
    raw = response if response == "not-json" else json.dumps(output, ensure_ascii=False)
    llm = _FakeLLM(response=raw)
    _jobs, _handler, worker = _worker(database, service, llm)
    assert await worker.run_once() is True
    with database.connect() as connection:
        job = connection.execute(
            "SELECT status,error_code,error_message FROM jobs WHERE id=?", (selected["job_id"],)
        ).fetchone()
        confirmation = connection.execute(
            "SELECT finalization_status,finalization_error_code,result_trip_version_id FROM hotel_shortlist_confirmations WHERE finalization_job_id=?",
            (selected["job_id"],),
        ).fetchone()
        version_count = connection.execute(
            "SELECT COUNT(*) FROM trip_versions WHERE trip_id=(SELECT trip_id FROM hotel_search_sessions WHERE id=?)",
            (session_id,),
        ).fetchone()[0]
    assert tuple(job) == ("failed", code, {
        "finalization_invalid_json": "最终行程模型输出不是合法 JSON",
        "finalization_tokens_invalid": "最终行程景点 token 不完整或包含未知项",
        "finalization_dates_invalid": "最终行程日期顺序与原行程不一致",
    }[code])
    assert tuple(confirmation) == ("failed", code, None)
    assert version_count == 1
    assert len(llm.calls) == 1


@pytest.mark.asyncio
async def test_provider_failure_retries_then_finishes_failed_with_sanitized_message(tmp_path):
    database, service, session_id, _shortlist_id, _digest, _token, selected = _flow_with_hard_gate(tmp_path)
    llm = _FakeLLM(error=HelloAgentsException("provider secret must not escape"))
    _jobs, _handler, worker = _worker(database, service, llm)
    assert await worker.run_once() is True
    with database.connect() as connection:
        first = connection.execute(
            "SELECT status,error_code,error_message FROM jobs WHERE id=?", (selected["job_id"],)
        ).fetchone()
        confirmation = connection.execute(
            "SELECT finalization_status,result_trip_version_id FROM hotel_shortlist_confirmations WHERE finalization_job_id=?",
            (selected["job_id"],),
        ).fetchone()
    assert tuple(first) == ("retry_wait", "finalization_provider_unavailable", "最终行程模型暂时不可用")
    assert tuple(confirmation) == ("waiting", None)
    with database.transaction() as connection:
        connection.execute("UPDATE jobs SET available_at=? WHERE id=?", ("1970-01-01T00:00:00+00:00", selected["job_id"]))
    assert await worker.run_once() is True
    with database.connect() as connection:
        final = connection.execute(
            "SELECT status,error_code,error_message FROM jobs WHERE id=?", (selected["job_id"],)
        ).fetchone()
        confirmation = connection.execute(
            "SELECT finalization_status,result_trip_version_id FROM hotel_shortlist_confirmations WHERE finalization_job_id=?",
            (selected["job_id"],),
        ).fetchone()
        version_count = connection.execute(
            "SELECT COUNT(*) FROM trip_versions WHERE trip_id=(SELECT trip_id FROM hotel_search_sessions WHERE id=?)",
            (session_id,),
        ).fetchone()[0]
    assert tuple(final) == ("failed", "finalization_provider_unavailable", "最终行程模型暂时不可用")
    assert tuple(confirmation) == ("failed", None)
    assert version_count == 1
    assert len(llm.calls) == 2
    projection = service.detail(session_id)
    assert projection["stage"] == "finalization_failed"
    assert projection["final_selection"]["result_trip_version_id"] is None
    assert projection["pending"]["final_trip_version"] is True


def _mutate_intent(database, session_id, token, kind):
    with database.transaction() as connection:
        if kind == "trip_version":
            connection.execute(
                "UPDATE trips SET current_version_id='changed-current' WHERE id=(SELECT trip_id FROM hotel_search_sessions WHERE id=?)",
                (session_id,),
            )
        elif kind == "selection":
            connection.execute(
                "UPDATE hotel_shortlist_confirmations SET selected_candidate_id='candidate-other' WHERE finalization_job_id=(SELECT id FROM jobs WHERE target_id=(SELECT id FROM hotel_list_batches WHERE session_id=?) AND job_type='hotel_itinerary_finalize')",
                (session_id,),
            )
        elif kind == "digest":
            connection.execute(
                "UPDATE hotel_list_batches SET name_confirmation_hash=? WHERE session_id=?",
                ("f" * 64, session_id),
            )
        elif kind == "area":
            connection.execute(
                "UPDATE hotel_recommended_areas SET selection_status='suggested' WHERE session_id=? AND selection_status='accepted'",
                (session_id,),
            )


def _seed_changed_current_version(database, session_id):
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) "
            "SELECT 'changed-current',trip_id,version_no+1,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,'now' "
            "FROM trip_versions WHERE id=(SELECT trip_version_id FROM hotel_search_sessions WHERE id=?)",
            (session_id,),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["trip_version", "selection", "digest", "area"])
async def test_llm_to_commit_fact_changes_are_rejected_atomically(tmp_path, kind):
    database, service, session_id, _shortlist_id, _digest, token, selected = _flow_with_hard_gate(tmp_path / kind)
    if kind == "trip_version":
        _seed_changed_current_version(database, session_id)
    if kind == "selection":
        _add_alternate_shortlist_entry(database, token)
    plan = _plan()
    llm = _FakeLLM(
        response=json.dumps(_finalizer_output(plan), ensure_ascii=False),
        on_invoke=lambda: _mutate_intent(database, session_id, token, kind),
    )
    _jobs, _handler, worker = _worker(database, service, llm)
    with database.connect() as connection:
        before_versions = connection.execute(
            "SELECT COUNT(*) FROM trip_versions WHERE trip_id=(SELECT trip_id FROM hotel_search_sessions WHERE id=?)",
            (session_id,),
        ).fetchone()[0]
    assert await worker.run_once() is True
    with database.connect() as connection:
        job = connection.execute(
            "SELECT status,error_code FROM jobs WHERE id=?", (selected["job_id"],)
        ).fetchone()
        confirmation = connection.execute(
            "SELECT finalization_status,finalization_error_code,result_trip_version_id FROM hotel_shortlist_confirmations WHERE id=?",
            (selected["confirmation_id"],),
        ).fetchone()
        after_versions = connection.execute(
            "SELECT COUNT(*) FROM trip_versions WHERE trip_id=(SELECT trip_id FROM hotel_search_sessions WHERE id=?)",
            (session_id,),
        ).fetchone()[0]
    assert tuple(job) == ("failed", "finalization_stale")
    assert tuple(confirmation) == ("failed", "finalization_stale", None)
    assert after_versions == before_versions
    assert len(llm.calls) == 1
    projection = service.detail(session_id)
    if kind == "digest":
        # Once the confirmed name digest changes, the old shortlist and its
        # failed finalization are no longer the active workflow.  The current
        # detail correctly returns to the confirmed-names/enrichment stage;
        # the stale attempt must not make this new input appear completed.
        assert projection["stage"] == "names_confirmed_waiting_enrichment"
        assert projection["shortlist"] is None
        assert projection["final_selection"] is None
        assert projection["pending"]["final_trip_version"] is True
    else:
        assert projection["stage"] == "finalization_failed"
        assert projection["final_selection"]["result_trip_version_id"] is None
        assert projection["pending"]["final_trip_version"] is True


def _add_alternate_shortlist_entry(database, token):
    import uuid

    candidate_id = "candidate-other"
    property_id = "property-other"
    with database.transaction() as connection:
        row = connection.execute(
            "SELECT batch_id,shortlist_version_id FROM hotel_list_candidates c JOIN hotel_shortlist_entries e ON e.candidate_id=c.id WHERE c.id=?",
            (token,),
        ).fetchone()
        connection.execute(
            "INSERT INTO hotel_properties(id,city,canonical_name,resolution_status,longitude,latitude,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
            (property_id, "重庆", "另一家酒店", "resolved", 106.56, 29.56, "now", "now"),
        )
        connection.execute(
            "INSERT INTO hotel_list_candidates(id,batch_id,logical_key,version,data_json,source_observation_ids_json,merge_reason_codes_json,property_id,resolution_status,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (candidate_id, row["batch_id"], "hotel-other", 1, json.dumps({"hotel_name": "另一家酒店"}), "[]", "[]", property_id, "resolved", "usable", "now"),
        )
        connection.execute(
            "INSERT INTO hotel_shortlist_entries(id,shortlist_version_id,candidate_id,property_id,slot,position,reason_codes_json,metrics_json,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (str(uuid.uuid4()), row["shortlist_version_id"], candidate_id, property_id, "core_2", 2, "[]", "{}", "now"),
        )


@pytest.mark.asyncio
async def test_failed_finalization_same_hotel_requeues_but_cannot_switch_hotel(tmp_path):
    database, service, session_id, shortlist_id, digest, token, selected = _flow_with_hard_gate(tmp_path)
    _add_alternate_shortlist_entry(database, token)
    llm = _FakeLLM(response="not-json")
    jobs, _handler, worker = _worker(database, service, llm)
    assert await worker.run_once() is True
    requeued = service.select_final_hotel(
        session_id,
        selection_token=token,
        expected_shortlist_id=shortlist_id,
        expected_digest=digest,
        idempotency_key="handler-final-1",
    )
    assert requeued["reused"] is True and requeued["requeued"] is True
    assert requeued["job_id"] != selected["job_id"]
    with pytest.raises(Exception) as switched:
        service.select_final_hotel(
            session_id,
            selection_token="candidate-other",
            expected_shortlist_id=shortlist_id,
            expected_digest=digest,
            idempotency_key="handler-final-switch",
        )
    assert getattr(switched.value, "code", None) == "hotel_final_selection_conflict"
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM hotel_shortlist_confirmations").fetchone()[0] == 1
        assert connection.execute(
            "SELECT finalization_job_id,finalization_status,selected_candidate_id FROM hotel_shortlist_confirmations"
        ).fetchone()[0:3] == (requeued["job_id"], "waiting", token)


@pytest.mark.asyncio
async def test_get_projection_exposes_completed_summary_and_pending_flags(tmp_path):
    database, service, session_id, _shortlist_id, _digest, _token, _selected = _flow_with_hard_gate(tmp_path)
    llm = _FakeLLM(response=json.dumps(_finalizer_output(_plan()), ensure_ascii=False))
    _jobs, _handler, worker = _worker(database, service, llm)
    assert await worker.run_once() is True
    projection = service.detail(session_id)
    assert projection["stage"] == "completed"
    assert projection["final_selection"]["status"] == "succeeded"
    assert projection["final_selection"]["result_trip_version_id"]
    assert projection["final_selection"]["change_summary"] == "保持景点顺序"
    assert projection["final_selection"]["hotel_return_explanation"] == "每天从同一酒店出发并返回"
    assert projection["finalization_job"]["status"] == "succeeded"
    assert projection["pending"] == {"enrichment": False, "final_hotel": False, "final_trip_version": False}


@pytest.mark.asyncio
async def test_detail_uses_committed_trip_when_historical_finalization_job_is_failed(tmp_path):
    database, service, session_id, _shortlist_id, _digest, _token, selected = _flow_with_hard_gate(tmp_path)
    llm = _FakeLLM(response=json.dumps(_finalizer_output(_plan()), ensure_ascii=False))
    _jobs, _handler, worker = _worker(database, service, llm)
    assert await worker.run_once() is True
    with database.transaction() as connection:
        connection.execute(
            "UPDATE jobs SET status='failed',error_code='unexpected_job_error' WHERE id=?",
            (selected["job_id"],),
        )

    projection = service.detail(session_id)
    assert projection["stage"] == "completed"
    assert projection["final_selection"]["status"] == "succeeded"
    assert projection["final_selection"]["result_trip_version_id"]
    assert projection["finalization_job"]["status"] == "failed"
    assert projection["pending"]["final_trip_version"] is False
    assert len(llm.calls) == 1


def test_detail_does_not_trust_result_pointer_to_an_unrelated_trip_version(tmp_path):
    database, service, session_id, _shortlist_id, _digest, _token, selected = _flow_with_hard_gate(tmp_path)
    with database.connect() as connection:
        original_version_id = connection.execute(
            "SELECT trip_version_id FROM hotel_search_sessions WHERE id=?", (session_id,),
        ).fetchone()[0]
    with database.transaction() as connection:
        connection.execute(
            "UPDATE hotel_shortlist_confirmations SET finalization_status='succeeded',"
            "result_trip_version_id=?,finalization_summary_json='[]' WHERE finalization_job_id=?",
            (original_version_id, selected["job_id"]),
        )
        connection.execute(
            "UPDATE jobs SET status='failed',error_code='unexpected_job_error' WHERE id=?",
            (selected["job_id"],),
        )

    projection = service.detail(session_id)
    assert projection["stage"] == "finalization_failed"
    assert projection["final_selection"]["status"] == "failed"
    assert projection["final_selection"]["result_trip_version_id"] is None
    assert projection["finalization_job"]["error_code"] == "unexpected_job_error"
    assert projection["pending"]["final_trip_version"] is True


@pytest.mark.parametrize(
    ("run_status", "expected_meal_status"),
    [
        ("queued", "pending"),
        ("running", "pending"),
        ("failed", "failed"),
        ("cancelled", "failed"),
        ("stale", "stale"),
    ],
)
def test_hotel_detail_api_prioritizes_meal_run_terminal_state_over_old_pending_summary(
    tmp_path, monkeypatch, run_status, expected_meal_status,
):
    monkeypatch.setattr("app.workers.job_worker.JobWorker.start", lambda self: None)
    case_dir = tmp_path / run_status
    database, service, session_id, shortlist_id, digest, token = _finalizable_flow(
        case_dir, suffix=f"meal-{run_status}",
    )
    selected = service.select_final_hotel(
        session_id, selection_token=token, expected_shortlist_id=shortlist_id,
        expected_digest=digest, idempotency_key=f"meal-status-{run_status}",
    )
    with database.connect() as connection:
        trip_id = connection.execute(
            "SELECT trip_id FROM hotel_search_sessions WHERE id=?", (session_id,),
        ).fetchone()[0]
    original = service.trips.get_current_snapshot(trip_id)
    hotel = Hotel(
        name="测试酒店", address="重庆", location=Location(longitude=106.55, latitude=29.55),
    )
    finalized_plan = original.plan.model_copy(update={
        "days": [
            day.model_copy(update={
                "hotel": hotel, "accommodation": hotel.name,
                "meals": ([Meal(type="breakfast", name="酒店附近早餐：豆花")] if index == 0 else []),
            })
            for index, day in enumerate(original.plan.days)
        ],
    })
    finalized = service.trips.create_finalized_child_version(
        trip_id, expected_version_id=original.version_id,
        expected_plan_hash=original.plan_hash, plan=finalized_plan,
        job_id=selected["job_id"],
    )
    restaurant_repository = RestaurantRepository(database)
    run = restaurant_repository.create_run_with_job(
        trip_id=trip_id, trip_version_id=finalized.version_id,
        trip_version_no=finalized.version_no, plan_hash=finalized.plan_hash,
        config={"mode": "meal_options_v1", "project_meals": True},
        idempotency_key=f"meal-projection-{run_status}",
    )
    with database.transaction() as connection:
        connection.execute(
            "UPDATE hotel_shortlist_confirmations SET finalization_status='succeeded',"
            "result_trip_version_id=?,finalization_summary_json='{}' WHERE finalization_job_id=?",
            (finalized.version_id, selected["job_id"]),
        )
        connection.execute("UPDATE jobs SET status='succeeded' WHERE id=?", (selected["job_id"],))
        connection.execute(
            "UPDATE restaurant_runs SET status=?,summary_json=? WHERE id=?",
            (run_status, json.dumps({
                "mode": "meal_options_v1", "meal_options": [],
                "breakfast_options": [{
                    "day_pointer": "/days/0", "display_name": "酒店附近早餐：豆花",
                }],
                "meal_projection": {
                    "status": "pending", "result_trip_version_id": None,
                    "error_code": None,
                },
            }, ensure_ascii=False), run["run_id"]),
        )

    app = create_app(_settings(case_dir, thin=True))
    with TestClient(app) as client:
        assert client.post(
            "/api/auth/login", json={"password": "password"},
            headers={"Origin": "http://testserver"},
        ).status_code == 200
        response = client.get(f"/api/hotel-flow/{session_id}")

    assert response.status_code == 200, response.text
    meal_completion = response.json()["meal_completion"]
    assert meal_completion["status"] == expected_meal_status
    assert meal_completion["run_id"] == run["run_id"]
    assert meal_completion["result_trip_version_id"] is None
    assert meal_completion.get("error_code") == (
        run_status if expected_meal_status == "failed" else None
    )


@pytest.mark.parametrize(
    ("job_status", "confirmation_status", "expected_stage"),
    [
        ("leased", "processing", "finalization_processing"),
        ("failed", "failed", "finalization_failed"),
    ],
)
def test_get_projection_exposes_processing_and_failed_states(tmp_path, job_status, confirmation_status, expected_stage):
    database, service, session_id, _shortlist_id, _digest, _token, selected = _flow_with_hard_gate(tmp_path / job_status)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE jobs SET status=?,error_code=? WHERE id=?",
            (job_status, "finalization_provider_unavailable" if job_status == "failed" else None, selected["job_id"]),
        )
        connection.execute(
            "UPDATE hotel_shortlist_confirmations SET finalization_status=?,finalization_error_code=? WHERE id=?",
            (confirmation_status, "finalization_provider_unavailable" if job_status == "failed" else None, selected["confirmation_id"]),
        )
    projection = service.detail(session_id)
    assert projection["stage"] == expected_stage
    assert projection["final_selection"]["status"] == confirmation_status
    assert projection["final_selection"]["result_trip_version_id"] is None
    assert projection["finalization_job"]["status"] == job_status
    assert projection["finalization_job"]["error_code"] == (
        "finalization_provider_unavailable" if job_status == "failed" else None
    )
    assert projection["pending"] == {"enrichment": False, "final_hotel": False, "final_trip_version": True}


@pytest.mark.parametrize("terminal_status", ["failed", "cancelled"])
def test_final_hotel_post_requeues_no_result_terminal_job_for_same_selection(tmp_path, terminal_status):
    database, service, session_id, shortlist_id, digest, token, selected = _flow_with_hard_gate(tmp_path / terminal_status)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE jobs SET status=?,error_code=? WHERE id=?",
            (terminal_status, "finalization_invalid_json", selected["job_id"]),
        )
        connection.execute(
            "UPDATE hotel_shortlist_confirmations SET finalization_status='failed',finalization_error_code=? WHERE id=?",
            ("finalization_invalid_json", selected["confirmation_id"]),
        )
    requeued = service.select_final_hotel(
        session_id,
        selection_token=token,
        expected_shortlist_id=shortlist_id,
        expected_digest=digest,
        idempotency_key="handler-final-1",
    )
    assert requeued["reused"] is True and requeued["requeued"] is True
    assert requeued["job_id"] != selected["job_id"]
    with database.connect() as connection:
        row = connection.execute(
            "SELECT finalization_job_id,finalization_status,result_trip_version_id FROM hotel_shortlist_confirmations WHERE id=?",
            (selected["confirmation_id"],),
        ).fetchone()
    assert tuple(row) == (requeued["job_id"], "waiting", None)
