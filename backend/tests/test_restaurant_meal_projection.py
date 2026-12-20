import json
from collections import Counter
from types import SimpleNamespace

from app.db import Database
from app.models.schemas import Hotel, Location, Meal
from app.repositories.restaurant_repository import RestaurantRepository
from app.repositories.trip_repository import TripRepository
from app.services.restaurant_meal_projection import RestaurantMealProjectionService
from app.services.restaurant_run_ensurer import RestaurantRunEnsurer
from app.services.hotel_thin_flow import HotelThinFlowService
from app.repositories.hotel_session_repository import HotelSessionRepository
from app.models.jobs import JobStatus, JobTargetKind, JobType
from app.repositories.job_repository import Job
from app.services.restaurant_research import RestaurantResearchPipeline

from test_hotel_thin_flow import _plan


def _hotel_plan():
    hotel = Hotel(
        name="最终酒店", address="重庆市渝中区",
        location=Location(longitude=106.55, latitude=29.56),
    )
    plan = _plan()
    return plan.model_copy(update={
        "days": [
            day.model_copy(update={"hotel": hotel, "accommodation": hotel.name, "meals": []})
            for day in plan.days
        ],
    })


def _strip_meals(plan):
    payload = plan.model_dump(mode="json")
    for day in payload["days"]:
        day["meals"] = []
    return payload


def test_ensurer_creates_and_reuses_one_run_for_current_version(tmp_path):
    database = Database(tmp_path); database.initialize()
    trips = TripRepository(database); trip_id = trips.save(_plan())
    ensurer = RestaurantRunEnsurer(
        RestaurantRepository(database), trips, enabled=True,
        max_recall=30, max_external_calls=24, max_attempts=2,
    )
    first = ensurer.ensure_current(trip_id)
    second = ensurer.ensure_current(trip_id)
    assert first.created and first.run_id and first.job_id
    assert second.reused and second.run_id == first.run_id
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM restaurant_runs").fetchone()[0] == 1
        assert connection.execute(
            "SELECT COUNT(*) FROM jobs WHERE target_kind='restaurant_run'"
        ).fetchone()[0] == 1


def test_opening_thin_flow_backfills_restaurant_for_existing_trip(tmp_path):
    database = Database(tmp_path); database.initialize()
    trips = TripRepository(database); trip_id = trips.save(_plan())
    ensurer = RestaurantRunEnsurer(RestaurantRepository(database), trips, enabled=True)
    service = HotelThinFlowService(
        database, trips, HotelSessionRepository(database, trips),
        restaurant_ensurer=ensurer,
    )
    created = service.create(trip_id, idempotency_key="existing-trip-hotel-flow")
    replay = service.create(trip_id, idempotency_key="existing-trip-hotel-flow")
    assert replay.session_id == created.session_id
    with database.connect() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM restaurant_runs WHERE trip_id=?", (trip_id,)
        ).fetchone()[0] == 1


def test_retry_meals_targets_current_final_hotel_version(tmp_path):
    database = Database(tmp_path); database.initialize()
    trips = TripRepository(database); trip_id = trips.save(_hotel_plan())

    class Ensurer:
        def __init__(self): self.calls = []
        def ensure_snapshot(self, snapshot, *, project_meals=False):
            self.calls.append((snapshot, project_meals))
            return SimpleNamespace(
                run_id="meal-run", job_id="meal-job", reused=False,
                reason=None,
            )

    ensurer = Ensurer()
    service = HotelThinFlowService(
        database, trips, HotelSessionRepository(database, trips),
        restaurant_ensurer=ensurer,
    )
    created = service.create(trip_id, idempotency_key="final-hotel-meal-recovery")
    ensurer.calls.clear()
    result = service.retry_meals(created.session_id)
    assert result == {
        "status": "processing", "run_id": "meal-run", "job_id": "meal-job",
        "trip_version_id": trips.get_current_snapshot(trip_id).version_id,
        "reused": False,
    }
    assert len(ensurer.calls) == 1 and ensurer.calls[0][1] is True


def test_terminal_restaurant_worker_replays_pending_projection(tmp_path):
    database = Database(tmp_path); database.initialize()
    trips = TripRepository(database); trip_id = trips.save(_hotel_plan())
    snapshot = trips.get_current_snapshot(trip_id)
    ensured = RestaurantRunEnsurer(
        RestaurantRepository(database), trips, enabled=True,
    ).ensure_snapshot(snapshot, project_meals=True)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE restaurant_runs SET status='ready',summary_json=? WHERE id=?",
            (json.dumps({"mode": "meal_options_v1"}), ensured.run_id),
        )

    class Projector:
        def __init__(self): self.calls = []
        def project_ready_run(self, run_id, *, job_id, lease_guard=None): self.calls.append((run_id, job_id))

    projector = Projector()
    pipeline = RestaurantResearchPipeline(
        RestaurantRepository(database), trips, SimpleNamespace(), meal_projector=projector,
    )
    pipeline.run(Job(
        ensured.job_id, JobTargetKind.RESTAURANT_RUN, ensured.run_id,
        JobType.RESTAURANT_RESEARCH, JobStatus.LEASED, 1, 2, "worker", None, False,
    ))
    assert projector.calls == [(ensured.run_id, ensured.job_id)]


def test_ready_project_run_creates_one_meals_only_child_version(tmp_path):
    database = Database(tmp_path); database.initialize()
    trips = TripRepository(database); trip_id = trips.save(_hotel_plan())
    snapshot = trips.get_current_snapshot(trip_id)
    ensurer = RestaurantRunEnsurer(
        RestaurantRepository(database), trips, enabled=True,
    )
    ensured = ensurer.ensure_snapshot(snapshot, project_meals=True)
    summary = {
        "mode": "meal_options_v1",
        "meal_options": [
            {
                "day_pointer": f"/days/{day}", "meal_segment": segment,
                "display_name": f"第{day + 1}天{segment}{ordinal}",
                "cuisine_type": "重庆菜", "area_label": "当天景点附近",
                "source_kind": "llm", "source_ref": f"llm:{day}:{segment}:{ordinal}",
                "verification_status": "exact_poi", "risks": [],
            }
            for day in range(2)
            for segment in ("lunch", "dinner")
            for ordinal in range(2)
        ],
        "breakfast_options": [
            {
                "day_pointer": f"/days/{day}", "meal_segment": "breakfast",
                "display_name": "酒店附近早餐：豆花、面食或包点",
                "cuisine_type": "早餐", "area_label": "最终酒店附近",
                "source_kind": "system_rule", "source_ref": "rule:hotel-breakfast",
            }
            for day in range(2)
        ],
    }
    with database.transaction() as connection:
        connection.execute(
            "UPDATE restaurant_runs SET status='ready',summary_json=? WHERE id=?",
            (json.dumps(summary, ensure_ascii=False), ensured.run_id),
        )
    projector = RestaurantMealProjectionService(database, trips)
    result_id = projector.project_ready_run(ensured.run_id, job_id=ensured.job_id)
    replay_id = projector.project_ready_run(ensured.run_id, job_id=ensured.job_id)
    assert replay_id == result_id
    current = trips.get_current_snapshot(trip_id)
    assert current.version_id == result_id and current.version_no == 2
    assert _strip_meals(current.plan) == _strip_meals(snapshot.plan)
    assert [Counter(meal.type for meal in day.meals) for day in current.plan.days] == [
        Counter({"breakfast": 1, "lunch": 2, "dinner": 2}),
        Counter({"breakfast": 1, "lunch": 2, "dinner": 2}),
    ]
    with database.connect() as connection:
        run_summary = json.loads(connection.execute(
            "SELECT summary_json FROM restaurant_runs WHERE id=?", (ensured.run_id,)
        ).fetchone()[0])
        assert run_summary["meal_projection"] == {
            "status": "ready", "result_trip_version_id": result_id, "error_code": None,
        }
        assert connection.execute(
            "SELECT COUNT(*) FROM trip_versions WHERE trip_id=?", (trip_id,)
        ).fetchone()[0] == 2


def _set_run_summary(database, run_id, summary, *, status="partial"):
    with database.transaction() as connection:
        connection.execute(
            "UPDATE restaurant_runs SET status=?,summary_json=? WHERE id=?",
            (status, json.dumps(summary, ensure_ascii=False), run_id),
        )


def _projection_summary(meal_options, days=2):
    return {
        "mode": "meal_options_v1",
        "meal_options": meal_options,
        "breakfast_options": [
            {
                "day_pointer": f"/days/{day}",
                "display_name": "酒店附近早餐提示",
                "cuisine_type": "早餐",
            }
            for day in range(days)
        ],
    }


def _option(day, segment, name):
    return {
        "day_pointer": f"/days/{day}", "meal_segment": segment,
        "display_name": name, "cuisine_type": "重庆菜",
        "source_kind": "local_knowledge", "source_ref": f"knowledge:{name}",
        "verification_status": "exact_poi", "risks": [],
    }


def test_breakfast_only_update_cannot_replace_existing_meals(tmp_path):
    database = Database(tmp_path); database.initialize()
    plan = _hotel_plan().model_copy(update={
        "days": [
            day.model_copy(update={
                "meals": [
                    Meal(type="lunch", name=f"旧午餐{index}"),
                    Meal(type="dinner", name=f"旧晚餐{index}"),
                ],
            })
            for index, day in enumerate(_hotel_plan().days)
        ],
    })
    trips = TripRepository(database); trip_id = trips.save(plan)
    original = trips.get_current_snapshot(trip_id)
    ensured = RestaurantRunEnsurer(
        RestaurantRepository(database), trips, enabled=True,
    ).ensure_snapshot(original, project_meals=True)
    _set_run_summary(database, ensured.run_id, _projection_summary([]))

    result = RestaurantMealProjectionService(database, trips).project_ready_run(
        ensured.run_id, job_id=ensured.job_id,
    )

    assert result is None
    current = trips.get_current_snapshot(trip_id)
    assert current.version_id == original.version_id
    assert [
        [meal.name for meal in day.meals]
        for day in current.plan.days
    ] == [["旧午餐0", "旧晚餐0"], ["旧午餐1", "旧晚餐1"]]
    with database.connect() as connection:
        summary = json.loads(connection.execute(
            "SELECT summary_json FROM restaurant_runs WHERE id=?", (ensured.run_id,)
        ).fetchone()[0])
        assert summary["meal_projection"] == {
            "status": "failed", "result_trip_version_id": None,
            "error_code": "meal_options_empty",
        }
        assert connection.execute(
            "SELECT COUNT(*) FROM trip_versions WHERE trip_id=?", (trip_id,)
        ).fetchone()[0] == 1


def test_projection_cannot_empty_one_previously_filled_meal_slot(tmp_path):
    database = Database(tmp_path); database.initialize()
    base = _hotel_plan()
    plan = base.model_copy(update={
        "days": [
            base.days[0].model_copy(update={
                "meals": [Meal(type="lunch", name="旧午餐"), Meal(type="dinner", name="旧晚餐")],
            }),
            base.days[1].model_copy(update={"meals": [Meal(type="lunch", name="第二天旧午餐")]}),
        ],
    })
    trips = TripRepository(database); trip_id = trips.save(plan)
    original = trips.get_current_snapshot(trip_id)
    ensured = RestaurantRunEnsurer(
        RestaurantRepository(database), trips, enabled=True,
    ).ensure_snapshot(original, project_meals=True)
    summary = _projection_summary([
        _option(0, "lunch", "新午餐"),
        _option(1, "lunch", "第二天新午餐"),
    ])
    _set_run_summary(database, ensured.run_id, summary)

    result = RestaurantMealProjectionService(database, trips).project_ready_run(
        ensured.run_id, job_id=ensured.job_id,
    )

    assert result is None
    assert trips.get_current_snapshot(trip_id).version_id == original.version_id
    with database.connect() as connection:
        summary = json.loads(connection.execute(
            "SELECT summary_json FROM restaurant_runs WHERE id=?", (ensured.run_id,)
        ).fetchone()[0])
    assert summary["meal_projection"]["status"] == "failed"
    assert summary["meal_projection"]["error_code"] == "meal_projection_would_remove_existing_slot"


def test_partial_first_meal_projection_is_useful_when_old_version_was_empty(tmp_path):
    database = Database(tmp_path); database.initialize()
    trips = TripRepository(database); trip_id = trips.save(_hotel_plan())
    original = trips.get_current_snapshot(trip_id)
    ensured = RestaurantRunEnsurer(
        RestaurantRepository(database), trips, enabled=True,
    ).ensure_snapshot(original, project_meals=True)
    summary = _projection_summary([_option(0, "lunch", "首次可用午餐")])
    _set_run_summary(database, ensured.run_id, summary, status="partial")

    result = RestaurantMealProjectionService(database, trips).project_ready_run(
        ensured.run_id, job_id=ensured.job_id,
    )

    current = trips.get_current_snapshot(trip_id)
    assert result == current.version_id and current.version_no == 2
    assert [meal.name for day in current.plan.days for meal in day.meals if meal.type == "lunch"] == ["首次可用午餐"]
    assert sum(meal.type == "dinner" for day in current.plan.days for meal in day.meals) == 0


def test_compaction_replaces_accumulated_meals_and_is_idempotent(tmp_path):
    database = Database(tmp_path); database.initialize()
    plan = _hotel_plan()
    noisy = plan.model_copy(update={
        "days": [
            day.model_copy(update={
                "meals": [
                    Meal(type="lunch", name=f"旧候选{index}", description="内部策略")
                    for index in range(5)
                ],
            })
            for day in plan.days
        ],
    })
    trips = TripRepository(database); trip_id = trips.save(noisy)
    snapshot = trips.get_current_snapshot(trip_id)
    ensured = RestaurantRunEnsurer(
        RestaurantRepository(database), trips, enabled=True,
    ).ensure_snapshot(snapshot, project_meals=True)
    summary = {
        "mode": "meal_options_v1",
        "meal_options": [
            {
                "day_pointer": f"/days/{day}", "meal_segment": segment,
                "display_name": f"新{day}{segment}{index}", "cuisine_type": "重庆菜",
                "area_label": "景点附近", "source_kind": "llm", "source_ref": "llm:test",
                "verification_status": "exact_poi", "risks": [],
            }
            for day in range(2) for segment in ("lunch", "dinner") for index in range(2)
        ],
        "breakfast_options": [
            {
                "day_pointer": f"/days/{day}", "meal_segment": "breakfast",
                "display_name": "酒店附近早餐", "cuisine_type": "早餐",
                "area_label": "最终酒店附近", "source_kind": "system_rule",
                "source_ref": "rule:breakfast",
            }
            for day in range(2)
        ],
    }
    with database.transaction() as connection:
        connection.execute(
            "UPDATE restaurant_runs SET status='ready',summary_json=? WHERE id=?",
            (json.dumps(summary, ensure_ascii=False), ensured.run_id),
        )
    projector = RestaurantMealProjectionService(database, trips)
    first = projector.compact_current_from_run(ensured.run_id)
    second = projector.compact_current_from_run(ensured.run_id)
    assert second == first
    current = trips.get_current_snapshot(trip_id)
    assert current.version_no == 2
    assert _strip_meals(current.plan) == _strip_meals(snapshot.plan)
    assert all(Counter(meal.type for meal in day.meals) == Counter({"breakfast": 1, "lunch": 2, "dinner": 2}) for day in current.plan.days)
    assert all(not meal.name.startswith("旧候选") for day in current.plan.days for meal in day.meals)
