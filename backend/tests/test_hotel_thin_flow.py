from datetime import date, datetime, timezone

from fastapi.testclient import TestClient

from app.api.main import create_app
from app.config import Settings
from app.db import Database, LATEST_SCHEMA_VERSION
from app.models.hotel_lists import HotelListQueryContext
from app.models.schemas import Attraction, DayPlan, Location, TripPlan
from app.repositories.trip_repository import TripRepository
from app.repositories.hotel_session_repository import HotelSessionError, HotelSessionRepository
from app.repositories.planning_repository import PlanningRunRepository
from app.repositories.job_repository import JobRepository
from app.repositories.hotel_shortlist_repository import HotelShortlistRepository
from app.models.jobs import JobTargetKind, JobType
from app.models.hotel_lists import HotelShortlistReason, HotelShortlistSlot
from app.services.hotel_list_shortlist import ShortlistEntry
from app.services.hotel_thin_flow import HotelThinFlowService
import uuid
import json
import app.services.hotel_thin_flow as hotel_thin_flow
from app.services.hotel_thin_flow import compatibility_context, select_strategy_areas, strategy_projection
from io import BytesIO
from PIL import Image
import pytest
from hashlib import sha256
from app.repositories.hotel_list_repository import HotelListRepository
from app.services.hotel_image_tiler import HotelImageTiler
from app.storage.hotel_storage import HotelStorage
from app.storage.image_storage import ImageUpload


def _plan() -> TripPlan:
    return TripPlan(
        city="重庆", start_date="2026-09-01", end_date="2026-09-02",
        days=[
            DayPlan(date="2026-09-01", day_index=0, description="核心景点", transportation="公共交通", accommodation="酒店",
                    attractions=[Attraction(name="解放碑", address="重庆市渝中区", location=Location(longitude=106.58, latitude=29.56), visit_duration=120, description="核心景点")]),
            DayPlan(date="2026-09-02", day_index=1, description="博物馆", transportation="公共交通", accommodation="酒店",
                    attractions=[Attraction(name="三峡博物馆", address="重庆市渝中区", location=Location(longitude=106.54, latitude=29.56), visit_duration=120, description="博物馆")]),
        ], overall_suggestions="测试",
    )


def test_compatibility_context_reads_day_transportation():
    plan = _plan()
    plan.days[0].transportation = "打车"
    plan.days[1].transportation = "打车"
    assert compatibility_context(plan).transportation.value == "taxi"
    plan.days[1].transportation = "公共交通"
    assert compatibility_context(plan).transportation.value == "public_transit"
    plan.days[0].transportation = ""
    plan.days[1].transportation = ""
    assert compatibility_context(plan).transportation.value == "public_transit"


@pytest.mark.parametrize(
    ("request_transportation", "daily_transportation", "expected"),
    [
        ("自驾", "公共交通", "taxi"),
        ("驾车", "公共交通", "taxi"),
        ("drive", "公共交通", "taxi"),
        ("driving", "公共交通", "taxi"),
        ("self-drive", "公共交通", "taxi"),
        ("taxi", "公共交通", "taxi"),
        ("打车", "公共交通", "taxi"),
        ("出租", "公共交通", "taxi"),
        ("网约车", "公共交通", "taxi"),
        ("  SELF-DRIVE  ", "公共交通", "taxi"),
        ("公共交通", "自驾", "public_transit"),
        ("混合", "自驾", "public_transit"),
        ("步行", "自驾", "public_transit"),
        ("", "自驾", "public_transit"),
        ("unknown", "自驾", "public_transit"),
        ("driver", "自驾", "public_transit"),
        ("not driving", "自驾", "public_transit"),
    ],
)
def test_thin_create_prefers_same_trip_request_transportation_over_daily_text(
    tmp_path, request_transportation, daily_transportation, expected,
):
    plan = _plan()
    # The generated daily text is not authoritative for the original user choice.
    for day in plan.days:
        day.transportation = daily_transportation
    database = Database(tmp_path)
    database.initialize()
    trips = TripRepository(database)
    run = PlanningRunRepository(database).start(
        {"city": plan.city, "transportation": request_transportation},
        call_budget=0,
    )
    trip_id = trips.save(plan, planning_run_id=run.id)
    sessions = HotelSessionRepository(database, trips)

    created = HotelThinFlowService(database, trips, sessions).create(
        trip_id,
        idempotency_key=(
            f"request-transport-{expected}-{request_transportation or 'empty'}"
        ),
    )

    with database.connect() as connection:
        session_row = connection.execute(
            "SELECT transportation,context_json FROM hotel_search_sessions WHERE id=?",
            (created.session_id,),
        ).fetchone()
        run_trip_id = connection.execute(
            "SELECT trip_id FROM planning_runs WHERE id=?", (run.id,)
        ).fetchone()[0]
    assert session_row["transportation"] == expected
    assert json.loads(session_row["context_json"])["transportation"] == expected
    assert run_trip_id == trip_id


def test_thin_create_does_not_trust_a_planning_run_bound_to_another_trip(tmp_path):
    plan = _plan()
    for day in plan.days:
        day.transportation = "自驾"
    database = Database(tmp_path)
    database.initialize()
    trips = TripRepository(database)
    run = PlanningRunRepository(database).start(
        {"city": plan.city, "transportation": "自驾"}, call_budget=0,
    )
    owner_trip_id = trips.save(plan, planning_run_id=run.id)
    other_trip_id = trips.save(plan)
    other_snapshot = trips.get_current_snapshot(other_trip_id)
    with database.transaction() as connection:
        # Model a malformed/cross-trip pointer; the ownership check must reject it.
        connection.execute(
            "UPDATE trip_versions SET planning_run_id=? WHERE id=?",
            (run.id, other_snapshot.version_id),
        )

    sessions = HotelSessionRepository(database, trips)
    created = HotelThinFlowService(database, trips, sessions).create(
        other_trip_id, idempotency_key="cross-trip-planning-run"
    )

    with database.connect() as connection:
        session_transportation = connection.execute(
            "SELECT transportation FROM hotel_search_sessions WHERE id=?",
            (created.session_id,),
        ).fetchone()[0]
        run_trip_id = connection.execute(
            "SELECT trip_id FROM planning_runs WHERE id=?", (run.id,)
        ).fetchone()[0]
    assert run_trip_id == owner_trip_id
    assert session_transportation == "public_transit"


def test_thin_create_uses_legacy_inference_when_request_summary_has_no_transportation_key(
    tmp_path,
):
    plan = _plan()
    for day in plan.days:
        day.transportation = "出租车"
    database = Database(tmp_path)
    database.initialize()
    trips = TripRepository(database)
    run = PlanningRunRepository(database).start(
        {"city": plan.city, "accommodation": "经济型酒店"}, call_budget=0,
    )
    trip_id = trips.save(plan, planning_run_id=run.id)
    sessions = HotelSessionRepository(database, trips)

    created = HotelThinFlowService(database, trips, sessions).create(
        trip_id, idempotency_key="missing-request-transportation"
    )

    with database.connect() as connection:
        transportation = connection.execute(
            "SELECT transportation FROM hotel_search_sessions WHERE id=?",
            (created.session_id,),
        ).fetchone()[0]
    assert transportation == "taxi"


def test_thin_create_rejects_corrupt_request_summary_instead_of_inferring_daily_road(
    tmp_path,
):
    plan = _plan()
    for day in plan.days:
        day.transportation = "自驾"
    database = Database(tmp_path)
    database.initialize()
    trips = TripRepository(database)
    run = PlanningRunRepository(database).start(
        {"city": plan.city, "transportation": "自驾"}, call_budget=0,
    )
    trip_id = trips.save(plan, planning_run_id=run.id)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE planning_runs SET request_summary_json='not-json' WHERE id=?", (run.id,)
        )
    sessions = HotelSessionRepository(database, trips)

    created = HotelThinFlowService(database, trips, sessions).create(
        trip_id, idempotency_key="corrupt-request-summary"
    )

    with database.connect() as connection:
        transportation = connection.execute(
            "SELECT transportation FROM hotel_search_sessions WHERE id=?",
            (created.session_id,),
        ).fetchone()[0]
    assert transportation == "public_transit"


def test_thin_create_reuses_only_same_version_legacy_context_for_thin_idempotency(tmp_path):
    plan = _plan()
    for day in plan.days:
        day.transportation = "公共交通"
    database = Database(tmp_path)
    database.initialize()
    trips = TripRepository(database)
    run = PlanningRunRepository(database).start(
        {"city": plan.city, "transportation": "自驾"}, call_budget=0,
    )
    trip_id = trips.save(plan, planning_run_id=run.id)
    snapshot = trips.get_current_snapshot(trip_id)
    sessions = HotelSessionRepository(database, trips)
    idempotency_key = "pre-fix-public-context"
    old = sessions.create(
        trip_id,
        compatibility_context(plan),
        idempotency_key=idempotency_key,
        trip_version_id=snapshot.version_id,
        config_snapshot={"thin_flow_compat": True, "criteria_source": "trip"},
    )
    with database.connect() as connection:
        old_row = connection.execute(
            "SELECT context_json,context_hash,request_hash FROM hotel_search_sessions WHERE id=?",
            (old.session_id,),
        ).fetchone()
        jobs_before = connection.execute(
            "SELECT COUNT(*) FROM jobs WHERE job_type='hotel_discover'"
        ).fetchone()[0]

    service = HotelThinFlowService(database, trips, sessions)
    replay = service.create(trip_id, idempotency_key=idempotency_key)
    assert replay.session_id == old.session_id and replay.reused is True
    with database.connect() as connection:
        replay_row = connection.execute(
            "SELECT context_json,context_hash,request_hash,transportation FROM hotel_search_sessions WHERE id=?",
            (old.session_id,),
        ).fetchone()
        jobs_after_replay = connection.execute(
            "SELECT COUNT(*) FROM jobs WHERE job_type='hotel_discover'"
        ).fetchone()[0]
    assert tuple(replay_row[:3]) == tuple(old_row)
    assert replay_row["transportation"] == "public_transit"
    assert jobs_after_replay == jobs_before

    new = service.create(trip_id, idempotency_key="new-self-drive-session")
    with database.connect() as connection:
        new_row = connection.execute(
            "SELECT transportation,context_json FROM hotel_search_sessions WHERE id=?",
            (new.session_id,),
        ).fetchone()
        jobs_after_new = connection.execute(
            "SELECT COUNT(*) FROM jobs WHERE job_type='hotel_discover'"
        ).fetchone()[0]
    assert new_row["transportation"] == "taxi"
    assert json.loads(new_row["context_json"])["transportation"] == "taxi"
    assert jobs_after_new == jobs_before + 1

    with database.transaction() as connection:
        trips.create_finalized_child_version_in_connection(
            connection, trip_id, expected_version_id=snapshot.version_id,
            expected_plan_hash=snapshot.plan_hash, plan=plan, job_id=None,
        )
    with pytest.raises(HotelSessionError, match="幂等键已用于不同的酒店搜索条件"):
        service.create(trip_id, idempotency_key=idempotency_key)
    with database.connect() as connection:
        after_version_change = connection.execute(
            "SELECT context_json,context_hash,request_hash,transportation FROM hotel_search_sessions WHERE id=?",
            (old.session_id,),
        ).fetchone()
        jobs_after_conflict = connection.execute(
            "SELECT COUNT(*) FROM jobs WHERE job_type='hotel_discover'"
        ).fetchone()[0]
    assert tuple(after_version_change[:3]) == tuple(old_row)
    assert after_version_change["transportation"] == "public_transit"
    assert jobs_after_conflict == jobs_after_new


def test_thin_create_does_not_reuse_legacy_full_session_context(tmp_path):
    plan = _plan()
    for day in plan.days:
        day.transportation = "公共交通"
    database = Database(tmp_path)
    database.initialize()
    trips = TripRepository(database)
    run = PlanningRunRepository(database).start(
        {"city": plan.city, "transportation": "自驾"}, call_budget=0,
    )
    trip_id = trips.save(plan, planning_run_id=run.id)
    snapshot = trips.get_current_snapshot(trip_id)
    sessions = HotelSessionRepository(database, trips)
    legacy = sessions.create(
        trip_id, compatibility_context(plan),
        idempotency_key="legacy-full-hotel-context",
        trip_version_id=snapshot.version_id,
        config_snapshot={"thin_flow_compat": False},
    )
    with database.connect() as connection:
        prior = connection.execute(
            "SELECT context_json,context_hash,request_hash FROM hotel_search_sessions WHERE id=?",
            (legacy.session_id,),
        ).fetchone()
        jobs_before = connection.execute(
            "SELECT COUNT(*) FROM jobs WHERE job_type='hotel_discover'"
        ).fetchone()[0]

    with pytest.raises(HotelSessionError, match="幂等键已用于不同的酒店搜索条件"):
        HotelThinFlowService(database, trips, sessions).create(
            trip_id, idempotency_key="legacy-full-hotel-context"
        )

    with database.connect() as connection:
        current = connection.execute(
            "SELECT context_json,context_hash,request_hash,transportation FROM hotel_search_sessions WHERE id=?",
            (legacy.session_id,),
        ).fetchone()
        jobs_after = connection.execute(
            "SELECT COUNT(*) FROM jobs WHERE job_type='hotel_discover'"
        ).fetchone()[0]
    assert tuple(current[:3]) == tuple(prior)
    assert current["transportation"] == "public_transit"
    assert jobs_after == jobs_before


@pytest.mark.parametrize(
    ("daily_transportation", "expected"),
    [
        (["taxi", "出租车"], "taxi"),
        (["自驾", "驾车"], "taxi"),
        (["公共交通", "taxi"], "public_transit"),
        (["自驾+地铁", "自驾+地铁"], "public_transit"),
        (["步行", "步行"], "public_transit"),
        (["not driving", "not driving"], "public_transit"),
        (["出租车", ""], "public_transit"),
        (["未知", "未知"], "public_transit"),
        (["", ""], "public_transit"),
    ],
)
def test_legacy_daily_transportation_requires_every_day_to_be_explicitly_road(
    daily_transportation, expected,
):
    plan = _plan()
    for day, transportation in zip(plan.days, daily_transportation, strict=True):
        day.transportation = transportation

    assert compatibility_context(plan).transportation.value == expected


def test_thin_create_uses_public_transit_for_mixed_real_plan(tmp_path):
    plan = _plan()
    plan.days[0].transportation = "轨道交通"
    plan.days[1].transportation = "打车"
    database = Database(tmp_path)
    database.initialize()
    trips = TripRepository(database)
    trip_id = trips.save(plan)
    sessions = HotelSessionRepository(database, trips)
    created = HotelThinFlowService(database, trips, sessions).create(
        trip_id, idempotency_key="mixed-transportation"
    )
    with database.connect() as connection:
        transportation = connection.execute(
            "SELECT transportation FROM hotel_search_sessions WHERE id=?",
            (created.session_id,),
        ).fetchone()[0]
    assert transportation == "public_transit"


def test_detail_uses_existing_context_without_eager_transportation_fallback(tmp_path, monkeypatch):
    database = Database(tmp_path)
    database.initialize()
    trips = TripRepository(database)
    trip_id = trips.save(_plan())
    snapshot = trips.get_current_snapshot(trip_id)
    sessions = HotelSessionRepository(database, trips)
    session = sessions.create(
        trip_id,
        compatibility_context(_plan()),
        idempotency_key="detail-existing-context",
        trip_version_id=snapshot.version_id,
        config_snapshot={"thin_flow_compat": True},
    )

    def fail_if_evaluated(_plan):
        raise AssertionError("detail must not evaluate the fallback when context exists")

    monkeypatch.setattr(hotel_thin_flow, "_transportation", fail_if_evaluated)
    detail = HotelThinFlowService(database, trips, sessions).detail(session.session_id)
    assert detail["transportation"] == "public_transit"


def test_detail_reports_persisted_list_processing_progress_and_job_failures(tmp_path):
    database = Database(tmp_path)
    database.initialize()
    trips = TripRepository(database)
    trip_id = trips.save(_plan())
    snapshot = trips.get_current_snapshot(trip_id)
    sessions = HotelSessionRepository(database, trips)
    session = sessions.create(
        trip_id, compatibility_context(_plan()), idempotency_key="progress-contract",
        trip_version_id=snapshot.version_id, config_snapshot={"thin_flow_compat": True},
    )
    base_context = compatibility_context(_plan())
    list_context = HotelListQueryContext(
        **base_context.model_dump(exclude={"center_preference", "departure"}),
        accepted_area_ids=[], sort_label="用户在 OTA 中自行筛选后的原始顺序",
    )
    storage = HotelStorage(
        tmp_path / "list-assets", max_bytes=20_000_000, max_count=3,
        max_pixels=20_000_000, quota_bytes=100_000_000,
    )
    repository = HotelListRepository(database, storage, HotelImageTiler())
    stream = BytesIO()
    Image.new("RGB", (1080, 300), "white").save(stream, format="PNG")
    batch_id = repository.create_images(
        session.session_id, [ImageUpload(stream.getvalue(), "image/png")], context=list_context,
        source_platform="meituan", captured_at=datetime.now(timezone.utc),
    )
    service = HotelThinFlowService(database, trips, sessions)

    progress = service.detail(session.session_id)["batch"]["processing_progress"]
    assert progress == {
        "total": 1, "completed": 0, "failed": 0, "pending": 1, "active": 0,
        "status": "pending", "job_id": progress["job_id"],
        "job_status": "queued", "error_code": None,
    }
    assert service.detail(session.session_id)["stage"] == "list_processing"

    with database.transaction() as connection:
        connection.execute("UPDATE jobs SET status='leased' WHERE id=?", (progress["job_id"],))
        connection.execute("UPDATE hotel_list_slices SET status='processing' WHERE batch_id=?", (batch_id,))
    started = service.detail(session.session_id)["batch"]["processing_progress"]
    assert started["status"] == "started"
    assert started["job_status"] == "leased"
    assert (started["completed"], started["failed"], started["pending"], started["active"]) == (0, 0, 0, 1)

    with database.transaction() as connection:
        connection.execute("UPDATE jobs SET status='failed',error_code='provider_timeout' WHERE id=?", (progress["job_id"],))
    failed_job = service.detail(session.session_id)["batch"]["processing_progress"]
    assert failed_job["status"] == "error"
    assert failed_job["job_status"] == "failed"
    assert failed_job["error_code"] == "provider_timeout"
    assert failed_job["active"] == 0 and failed_job["pending"] == 1

    with database.transaction() as connection:
        connection.execute("UPDATE jobs SET status='succeeded' WHERE id=?", (progress["job_id"],))
        connection.execute("UPDATE hotel_list_slices SET status='failed',failure_code='ocr_timeout' WHERE batch_id=?", (batch_id,))
    partial = service.detail(session.session_id)["batch"]["processing_progress"]
    assert partial["status"] == "partial"
    assert partial["job_status"] == "succeeded"
    assert (partial["completed"], partial["failed"], partial["pending"], partial["active"]) == (0, 1, 0, 0)


def test_list_context_carries_strategy_from_accepted_area(tmp_path):
    database = Database(tmp_path)
    database.initialize()
    trips = TripRepository(database)
    trip_id = trips.save(_plan())
    snapshot = trips.get_current_snapshot(trip_id)
    sessions = HotelSessionRepository(database, trips)
    created = sessions.create(
        trip_id,
        compatibility_context(_plan()),
        idempotency_key="strategy-context",
        trip_version_id=snapshot.version_id,
        config_snapshot={"thin_flow_compat": True},
    )
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO hotel_recommended_areas(id,session_id,purpose,name,center_longitude,center_latitude,radius_meters,source_kind,selection_status,metrics_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,'derived','accepted',?,?,?)",
            ("strategy-area", created.session_id, "main", "均衡区域", 106.58, 29.56, 1500,
             json.dumps({"strategy_kind": "balanced"}), "now", "now"),
        )
    context = HotelThinFlowService(database, trips, sessions).list_context(created.session_id)
    assert context.strategy_kind == "balanced"
    assert context.strategy_area_id == "strategy-area"
    assert context.accepted_area_ids == ["strategy-area"]


def test_strategy_roles_use_their_own_deterministic_objectives():
    plan = _plan()
    def area(name, lon, total, worst, transfers):
        return {"id": f"id-{name}", "name": name, "center_longitude": lon, "center_latitude": 29.56,
                "radius_meters": 1500, "selection_status": "suggested",
                "metrics": {"total_transit_seconds": total, "worst_leg_seconds": worst, "transfer_count": transfers}}
    areas = [area("外围", 106.70, 400, 300, 3), area("均衡", 106.60, 200, 80, 1), area("中心", 106.58, 50, 100, 1), area("次中心", 106.55, 60, 500, 2)]
    roles = select_strategy_areas(list(reversed(areas)), plan)
    assert [(kind, item["name"]) for kind, item in roles] == [("central_convenience", "中心"), ("balanced", "均衡"), ("value_potential", "外围")]
    shuffled = select_strategy_areas([areas[1], areas[3], areas[0], areas[2]], plan)
    assert [(kind, item["name"]) for kind, item in shuffled] == [(kind, item["name"]) for kind, item in roles]
    card = strategy_projection(areas[2], plan, 1, "balanced")
    assert "pending" not in card["explanation"] and "换乘 1 次" in card["explanation"]


def test_thin_migration_adds_compatible_name_and_upload_columns(tmp_path):
    database = Database(tmp_path)
    database.initialize()
    with database.connect() as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == LATEST_SCHEMA_VERSION
        columns = {row[1] for row in connection.execute("PRAGMA table_info(hotel_list_batches)")}
    assert "name_confirmation_hash" in columns
    assert "enrichment_digest" in columns
    assert "enrichment_job_id" in columns


def _settings(tmp_path, *, thin: bool) -> Settings:
    return Settings(_env_file=None, app_env="test", app_access_password="password", app_data_dir=tmp_path,
                    hotel_enabled=True, hotel_enable_image_upload=True, hotel_list_enabled=True, hotel_thin_flow_enabled=thin,
                    amap_api_key="amap", ocr_base_url="http://ocr", ocr_api_key="ocr", ocr_model_id="vision",
                    extraction_base_url="http://extract", extraction_api_key="extract", extraction_model_id="text")


def test_thin_flag_requires_existing_list_pipeline_configuration(tmp_path):
    settings = _settings(tmp_path, thin=True)
    settings.hotel_list_enabled = False
    with pytest.raises(ValueError, match="HOTEL_LIST_ENABLED"):
        settings.validate_runtime()


def _login(client: TestClient):
    response = client.post("/api/auth/login", json={"password": "password"}, headers={"Origin": "http://testserver"})
    assert response.status_code == 200


def test_thin_flag_closed_does_not_expose_facade(tmp_path):
    app = create_app(_settings(tmp_path, thin=False))
    with TestClient(app) as client:
        assert client.get("/api/hotel-flow/nope").status_code == 401
        _login(client)
        assert client.get("/api/hotel-flow/nope").status_code == 404


def test_thin_facade_pins_current_version_and_projects_skeleton(tmp_path):
    settings = _settings(tmp_path, thin=True)
    database = Database(tmp_path)
    database.initialize()
    trip_id = TripRepository(database).save(_plan())
    app = create_app(settings)
    with TestClient(app) as client:
        _login(client)
        invalid = client.post(f"/api/trips/{trip_id}/hotel-flow", json={}, headers={"Origin": "http://testserver"})
        assert invalid.status_code == 400 and invalid.json()["detail"]["error_code"] == "invalid_idempotency_key"
        response = client.post(f"/api/trips/{trip_id}/hotel-flow", json={}, headers={"Origin": "http://testserver", "Idempotency-Key": "thin-flow-test-1"})
        assert response.status_code == 201, response.text
        created = response.json()
        assert created["trip_version_id"]
        repeated = client.post(f"/api/trips/{trip_id}/hotel-flow", json={}, headers={"Origin": "http://testserver", "Idempotency-Key": "thin-flow-test-1"})
        assert repeated.status_code == 201
        assert repeated.json()["session_id"] == created["session_id"]
        detail = client.get(f"/api/hotel-flow/{created['session_id']}")
        assert detail.status_code == 200, detail.text
        body = detail.json()
        assert body["skeleton"]["attraction_count"] == 2
        assert body["transportation"] == "public_transit"
        assert body["pending"]["enrichment"] is True
        with client.app.state.database.connect() as connection:
            row = connection.execute("SELECT config_snapshot,context_json,trip_version_id FROM hotel_search_sessions WHERE id=?", (created["session_id"],)).fetchone()
        assert '"thin_flow_compat": true' in row["config_snapshot"]
        assert row["trip_version_id"] == created["trip_version_id"]

        with client.app.state.database.transaction() as connection:
            for index, name in enumerate(("中心", "均衡", "外围")):
                connection.execute(
                    "INSERT INTO hotel_recommended_areas(id,session_id,purpose,name,center_longitude,center_latitude,radius_meters,source_kind,selection_status,metrics_json,created_at,updated_at) VALUES(?,?,?,?,?, ?,?,'derived','suggested',?,?,?)",
                    (str(uuid.uuid4()), created["session_id"], "main", name, 106.5 + index * .01, 29.5, 1500, json.dumps({"total_transit_seconds": 100 + index}), "now", "now"),
                )
            area_ids = [r[0] for r in connection.execute("SELECT id FROM hotel_recommended_areas WHERE session_id=? ORDER BY name", (created["session_id"],)).fetchall()]
        detail = client.get(f"/api/hotel-flow/{created['session_id']}").json()
        assert [a["strategy_kind"] for a in detail["recommended_areas"]][:2] == ["central_convenience", "balanced"]
        assert len(detail["recommended_areas"]) <= 3
        selected = client.post(f"/api/hotel-flow/{created['session_id']}/area-selection", json={"area_id": area_ids[0], "expected_area_id": None}, headers={"Origin": "http://testserver", "Idempotency-Key": "area-selection-1"})
        assert selected.status_code == 200
        replay = client.post(f"/api/hotel-flow/{created['session_id']}/area-selection", json={"area_id": area_ids[0], "expected_area_id": None}, headers={"Origin": "http://testserver", "Idempotency-Key": "area-selection-1"})
        assert replay.status_code == 200 and replay.json()["reused"] is True
        stale_choice = client.post(f"/api/hotel-flow/{created['session_id']}/area-selection", json={"area_id": area_ids[1], "expected_area_id": None}, headers={"Origin": "http://testserver", "Idempotency-Key": "area-selection-2"})
        assert stale_choice.status_code == 409
        changed = client.post(f"/api/hotel-flow/{created['session_id']}/area-selection", json={"area_id": area_ids[1], "expected_area_id": area_ids[0]}, headers={"Origin": "http://testserver", "Idempotency-Key": "area-selection-3"})
        assert changed.status_code == 200


def test_thin_upload_rejects_client_query_context_and_names_are_cas_editable(tmp_path, monkeypatch):
    monkeypatch.setattr("app.workers.job_worker.JobWorker.start", lambda self: None)
    settings = _settings(tmp_path, thin=False)
    database = Database(tmp_path)
    database.initialize()
    trip_id = TripRepository(database).save(_plan())
    app = create_app(settings)
    with TestClient(app) as client:
        app.state.settings.hotel_thin_flow_enabled = True
        _login(client)
        created = client.post(f"/api/trips/{trip_id}/hotel-flow", json={}, headers={"Origin": "http://testserver", "Idempotency-Key": "thin-upload-1"}).json()
        with app.state.database.transaction() as connection:
            area_id = str(uuid.uuid4())
            connection.execute("INSERT INTO hotel_recommended_areas(id,session_id,purpose,name,center_longitude,center_latitude,radius_meters,source_kind,selection_status,metrics_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,'derived','suggested',?,'now','now')", (area_id, created["session_id"], "main", "较场口", 106.58, 29.56, 1500, json.dumps({"strategy_kind": "value_potential"})))
        assert client.post(f"/api/hotel-flow/{created['session_id']}/area-selection", json={"area_id": area_id, "expected_area_id": None}, headers={"Origin": "http://testserver", "Idempotency-Key": "thin-area-1"}).status_code == 200
        stream = BytesIO()
        Image.new("RGB", (20, 20), "white").save(stream, format="PNG")
        rejected = client.post(f"/api/hotel-flow/{created['session_id']}/list-images", files={"files": ("list.png", stream.getvalue(), "image/png")}, data={"source_platform": "ctrip", "captured_at": "2026-09-01T10:00:00+08:00", "query_context_json": "{}"}, headers={"Origin": "http://testserver", "Idempotency-Key": "thin-upload-image-x"})
        assert rejected.status_code == 422
        response = client.post(f"/api/hotel-flow/{created['session_id']}/list-images", files={"files": ("list.png", stream.getvalue(), "image/png")}, data={"source_platform": "ctrip", "captured_at": "2026-09-01T10:00:00+08:00"}, headers={"Origin": "http://testserver", "Idempotency-Key": "thin-upload-image-1"})
        assert response.status_code == 202, response.text
        batch_id = response.json()["batch_id"]
        with app.state.database.connect() as connection:
            batch = connection.execute("SELECT strategy_kind,strategy_area_id,query_context_json,query_context_hash,source_platform,captured_at,content_hash FROM hotel_list_batches WHERE id=?", (batch_id,)).fetchone()
        saved_context = json.loads(batch["query_context_json"])
        assert saved_context["ranking_preference"] == "balanced"
        assert saved_context["strategy_kind"] == batch["strategy_kind"] == "value_potential"
        assert saved_context["strategy_area_id"] == batch["strategy_area_id"] == area_id
        assert sha256(batch["query_context_json"].encode("utf-8")).hexdigest() == batch["query_context_hash"]
        # Simulate a batch written by the previous release, where the ranking
        # preference did not exist in either the stored context or upload hash.
        legacy_context_json = HotelListQueryContext.model_validate(saved_context).model_dump_json(
            exclude={"ranking_preference"},
        )
        legacy_context_hash = sha256(legacy_context_json.encode("utf-8")).hexdigest()
        legacy_request_hash = sha256(json.dumps({
            "context": legacy_context_hash,
            "source_platform": batch["source_platform"],
            "captured_at": batch["captured_at"],
            "content_hash": batch["content_hash"],
        }, sort_keys=True).encode("utf-8")).hexdigest()
        with app.state.database.transaction() as connection:
            connection.execute(
                "UPDATE hotel_list_batches SET query_context_json=?,query_context_hash=?,upload_request_hash=? WHERE id=?",
                (legacy_context_json, legacy_context_hash, legacy_request_hash, batch_id),
            )
        replay_upload = client.post(f"/api/hotel-flow/{created['session_id']}/list-images", files={"files": ("list.png", stream.getvalue(), "image/png")}, data={"source_platform": "ctrip", "captured_at": "2026-09-01T10:00:00+08:00"}, headers={"Origin": "http://testserver", "Idempotency-Key": "thin-upload-image-1"})
        assert replay_upload.status_code == 202 and replay_upload.json()["reused"] is True
        legacy_detail = client.get(f"/api/hotel-flow/{created['session_id']}").json()
        assert legacy_detail["batch"]["strategy_kind"] == "value_potential"
        assert legacy_detail["batch"]["ranking_preference"] == "value_potential"
        changed_preference = client.post(f"/api/hotel-flow/{created['session_id']}/list-images", files={"files": ("list.png", stream.getvalue(), "image/png")}, data={"source_platform": "ctrip", "captured_at": "2026-09-01T10:00:00+08:00", "ranking_preference": "value_potential"}, headers={"Origin": "http://testserver", "Idempotency-Key": "thin-upload-image-1"})
        assert changed_preference.status_code == 409
        invalid_preference = client.post(f"/api/hotel-flow/{created['session_id']}/list-images", files={"files": ("list.png", stream.getvalue(), "image/png")}, data={"source_platform": "ctrip", "captured_at": "2026-09-01T10:00:00+08:00", "ranking_preference": "cheap"}, headers={"Origin": "http://testserver", "Idempotency-Key": "thin-upload-image-invalid"})
        assert invalid_preference.status_code == 422
        with app.state.database.connect() as connection:
            assert connection.execute("SELECT COUNT(*) FROM hotel_list_batches WHERE session_id=?", (created["session_id"],)).fetchone()[0] == 1
            assert connection.execute("SELECT COUNT(*) FROM jobs WHERE target_id=?", (batch_id,)).fetchone()[0] == 1
        conflict_upload = client.post(f"/api/hotel-flow/{created['session_id']}/list-images", files={"files": ("list.png", stream.getvalue(), "image/png")}, data={"source_platform": "meituan", "captured_at": "2026-09-01T10:00:00+08:00"}, headers={"Origin": "http://testserver", "Idempotency-Key": "thin-upload-image-1"})
        assert conflict_upload.status_code == 409
        with app.state.database.transaction() as connection:
            connection.execute("INSERT INTO hotel_list_candidates(id,batch_id,logical_key,version,data_json,source_observation_ids_json,merge_reason_codes_json,resolution_status,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)", (str(uuid.uuid4()), batch_id, "hotel-a:0", 1, json.dumps({"hotel_name": "酒店甲", "first_seen_order": 0}), "[]", "[]", "unresolved", "usable", "now"))
        flow = client.get(f"/api/hotel-flow/{created['session_id']}").json()
        digest = flow["name_confirmation"]["digest"] or app.state.hotel_list_repository.thin_names(batch_id)[1]
        edited = client.patch(f"/api/hotel-flow/{created['session_id']}/names", json={"names": ["酒店乙", "酒店丙"], "expected_digest": digest}, headers={"Origin": "http://testserver", "Idempotency-Key": "thin-edit-names-1"})
        assert edited.status_code == 200, edited.text
        edited_replay = client.patch(f"/api/hotel-flow/{created['session_id']}/names", json={"names": ["酒店乙", "酒店丙"], "expected_digest": edited.json()["digest"]}, headers={"Origin": "http://testserver", "Idempotency-Key": "thin-edit-names-2"})
        assert edited_replay.status_code == 200 and edited_replay.json()["digest"] == edited.json()["digest"]
        after_edit = client.get(f"/api/hotel-flow/{created['session_id']}").json()
        assert [item["name"] for item in after_edit["names"]] == ["酒店乙", "酒店丙"]
        assert after_edit["current_names_digest"] == edited.json()["digest"]
        confirmed = client.post(f"/api/hotel-flow/{created['session_id']}/confirm-names", json={"expected_digest": edited.json()["digest"]}, headers={"Origin": "http://testserver", "Idempotency-Key": "thin-confirm-1"})
        assert confirmed.status_code == 200
        assert confirmed.json()["stage"] == "names_confirmed_waiting_enrichment"


def _finalizable_flow(tmp_path, suffix="", *, legacy_strategy_kind=None):
    database = Database(tmp_path)
    database.initialize()
    trips = TripRepository(database)
    trip_id = trips.save(_plan())
    snapshot = trips.get_current_snapshot(trip_id)
    sessions = HotelSessionRepository(database, trips)
    session = sessions.create(
        trip_id, compatibility_context(_plan()), idempotency_key=f"flow-{suffix or 'a'}",
        trip_version_id=snapshot.version_id, config_snapshot={"thin_flow_compat": True},
    )
    session_id = session.session_id
    area_id, batch_id, candidate_id, property_id = [f"{item}-{suffix or 'a'}" for item in ("area", "batch", "candidate", "property")]
    names_digest = sha256(f"names-{suffix}".encode()).hexdigest()
    shortlist_digest = sha256(f"shortlist-{suffix}".encode()).hexdigest()
    query_context = {"accepted_area_ids": [area_id]}
    if legacy_strategy_kind is not None:
        query_context.update({"strategy_kind": legacy_strategy_kind, "strategy_area_id": area_id})
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO hotel_recommended_areas(id,session_id,purpose,name,center_longitude,center_latitude,radius_meters,source_kind,selection_status,metrics_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,'derived','accepted',?,'now','now')",
            (area_id, session_id, "main", "中心", 106.58, 29.56, 1500,
             json.dumps({"strategy_kind": legacy_strategy_kind}) if legacy_strategy_kind else "{}"),
        )
        connection.execute(
            "INSERT INTO hotel_list_batches(id,session_id,purpose,source_platform,status,query_context_json,query_context_hash,filter_claims_json,sort_label,content_hash,captured_at,name_confirmation_hash,enrichment_digest,enrichment_job_id,strategy_kind,strategy_area_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (batch_id, session_id, "main", "ctrip", "processing", json.dumps(query_context), "ctx", "{}", "原始顺序", "content", "now", names_digest, names_digest, None,
             legacy_strategy_kind, area_id if legacy_strategy_kind else None, "now", "now"),
        )
        connection.execute(
            "INSERT INTO hotel_properties(id,city,canonical_name,resolution_status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
            (property_id, "重庆", "测试酒店", "resolved", "now", "now"),
        )
        connection.execute(
            "INSERT INTO hotel_list_candidates(id,batch_id,logical_key,version,data_json,source_observation_ids_json,merge_reason_codes_json,property_id,resolution_status,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (candidate_id, batch_id, "hotel-a", 1, json.dumps({"hotel_name": "测试酒店"}), "[]", "[]", property_id, "resolved", "usable", "now"),
        )
    enrichment_job, _ = JobRepository(database).enqueue(JobTargetKind.HOTEL_LIST_BATCH, batch_id, JobType.HOTEL_LIST_SHORTLIST, max_attempts=2)
    with database.transaction() as connection:
        connection.execute("UPDATE hotel_list_batches SET enrichment_job_id=? WHERE id=?", (enrichment_job, batch_id))
    entry = ShortlistEntry(candidate_id, property_id, HotelShortlistSlot.CORE_1, HotelShortlistReason.CORE_BACKFILL, {})
    if legacy_strategy_kind is None:
        shortlist_id = HotelShortlistRepository(database).create_thin_version(
            batch_id, (entry,), expected_digest=names_digest, expected_job_id=enrichment_job,
            expected_trip_version_id=snapshot.version_id, config={"thin_flow": True},
        )
    else:
        shortlist_id = str(uuid.uuid4())
        candidate_digest = sha256(json.dumps(
            [(entry.candidate_id, entry.property_id, entry.slot.value, entry.reason.value)],
            sort_keys=True,
        ).encode("utf-8")).hexdigest()
        legacy_config = {
            "thin_flow": True, "input_names_digest": names_digest,
            "strategy_kind": legacy_strategy_kind, "strategy_area_id": area_id,
        }
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO hotel_shortlist_versions(id,batch_id,version,kind,supersedes_id,candidate_digest,config_snapshot,partial_acknowledged,strategy_kind,created_at) VALUES(?,?,1,'auto_draft',NULL,?,?,0,?,?)",
                (shortlist_id, batch_id, candidate_digest,
                 json.dumps(legacy_config, ensure_ascii=False, sort_keys=True),
                 legacy_strategy_kind, "now"),
            )
            connection.execute(
                "INSERT INTO hotel_shortlist_entries(id,shortlist_version_id,candidate_id,property_id,slot,position,reason_codes_json,metrics_json,replaced_entry_id,created_at) VALUES(?,?,?,?,?,1,?,?,NULL,'now')",
                (str(uuid.uuid4()), shortlist_id, candidate_id, property_id, entry.slot.value,
                 json.dumps([entry.reason.value]), json.dumps(entry.metrics, sort_keys=True)),
            )
    shortlist_digest = HotelShortlistRepository(database).version_detail(shortlist_id)["candidate_digest"]
    with database.transaction() as connection:
        connection.execute("UPDATE jobs SET status='succeeded' WHERE id=?", (enrichment_job,))
        connection.execute("UPDATE hotel_list_batches SET status='shortlist_ready',enrichment_job_id=? WHERE id=?", (enrichment_job, batch_id))
    return database, HotelThinFlowService(database, trips, sessions), session_id, shortlist_id, shortlist_digest, candidate_id


def test_final_hotel_selection_is_atomic_and_strictly_idempotent(tmp_path):
    database, service, session_id, shortlist_id, digest, token = _finalizable_flow(tmp_path)
    first = service.select_final_hotel(session_id, selection_token=token, expected_shortlist_id=shortlist_id, expected_digest=digest, idempotency_key="final-key-1")
    replay = service.select_final_hotel(session_id, selection_token=token, expected_shortlist_id=shortlist_id, expected_digest=digest, idempotency_key="final-key-1")
    assert first["reused"] is False and replay["reused"] is True and replay["job_id"] == first["job_id"]
    with database.connect() as connection:
        assert connection.execute("SELECT selected_candidate_id,finalization_status FROM hotel_shortlist_confirmations").fetchone()[0:2] == (token, "waiting")
        assert connection.execute("SELECT COUNT(*) FROM jobs WHERE job_type='hotel_itinerary_finalize'").fetchone()[0] == 1
    with pytest.raises(Exception) as conflict:
        service.select_final_hotel(session_id, selection_token="other", expected_shortlist_id=shortlist_id, expected_digest=digest, idempotency_key="final-key-1")
    assert getattr(conflict.value, "code", None) in {"idempotency_conflict", "hotel_final_selection_conflict"}


def test_legacy_area_ranking_remains_readable_and_finalizable_without_new_preference(tmp_path):
    database, service, session_id, shortlist_id, digest, token = _finalizable_flow(
        tmp_path, "legacy-ranking", legacy_strategy_kind="value_potential",
    )
    with database.connect() as connection:
        batch = connection.execute(
            "SELECT strategy_kind,strategy_area_id,query_context_json FROM hotel_list_batches WHERE session_id=?",
            (session_id,),
        ).fetchone()
        context = json.loads(batch["query_context_json"])
        config = json.loads(connection.execute(
            "SELECT config_snapshot FROM hotel_shortlist_versions WHERE id=?", (shortlist_id,),
        ).fetchone()["config_snapshot"])
        assert batch["strategy_kind"] == config["strategy_kind"] == "value_potential"
        assert batch["strategy_area_id"] == config["strategy_area_id"]
        assert "ranking_preference" not in context
        assert "ranking_preference" not in config

    detail = service.detail(session_id)
    assert detail["batch"]["strategy_kind"] == "value_potential"
    assert detail["batch"]["ranking_preference"] == "value_potential"
    assert detail["shortlist"]["strategy_kind"] == "value_potential"
    assert detail["shortlist"]["ranking_preference"] == "value_potential"
    selected = service.select_final_hotel(
        session_id, selection_token=token, expected_shortlist_id=shortlist_id,
        expected_digest=digest, idempotency_key="legacy-ranking-finalize",
    )
    assert selected["stage"] == "finalization_waiting"


def test_final_hotel_selection_rejects_invalid_token_and_stale_shortlist(tmp_path):
    database, service, session_id, shortlist_id, digest, token = _finalizable_flow(tmp_path)
    with pytest.raises(Exception) as invalid:
        service.select_final_hotel(session_id, selection_token="not-in-shortlist", expected_shortlist_id=shortlist_id, expected_digest=digest, idempotency_key="final-key-2")
    assert getattr(invalid.value, "code", None) == "hotel_selection_token_invalid"
    with pytest.raises(Exception) as stale:
        service.select_final_hotel(session_id, selection_token=token, expected_shortlist_id=shortlist_id, expected_digest="0" * 64, idempotency_key="final-key-3")
    assert getattr(stale.value, "code", None) == "hotel_shortlist_conflict"


def test_final_hotel_selection_rejects_new_enrichment_and_locks_area(tmp_path):
    database, service, session_id, shortlist_id, digest, token = _finalizable_flow(tmp_path)
    with database.transaction() as connection:
        connection.execute("UPDATE hotel_list_batches SET status='processing',name_confirmation_hash=?,enrichment_digest=?", ("1" * 64, "1" * 64))
    with pytest.raises(Exception) as stale:
        service.select_final_hotel(session_id, selection_token=token, expected_shortlist_id=shortlist_id, expected_digest=digest, idempotency_key="final-key-4")
    assert getattr(stale.value, "code", None) == "hotel_final_selection_stale"
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO hotel_recommended_areas(id,session_id,purpose,name,center_longitude,center_latitude,radius_meters,source_kind,selection_status,metrics_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,'derived','suggested','{}','now','now')",
            ("different-area", session_id, "main", "另一区域", 106.60, 29.56, 1500),
        )
    with pytest.raises(Exception) as locked:
        service.select_area(session_id, "different-area", expected_area_id="area-a")
    assert getattr(locked.value, "code", None) == "hotel_area_locked"


def test_final_hotel_selection_rejects_stale_trip_version(tmp_path):
    database, service, session_id, shortlist_id, digest, token = _finalizable_flow(tmp_path)
    with database.transaction() as connection:
        connection.execute("INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) SELECT 'new-version',trip_id,version_no+1,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,'now' FROM trip_versions WHERE id=(SELECT trip_version_id FROM hotel_search_sessions WHERE id=?)", (session_id,))
        connection.execute("UPDATE trips SET current_version_id='new-version' WHERE id=(SELECT trip_id FROM hotel_search_sessions WHERE id=?)", (session_id,))
    with pytest.raises(Exception) as stale:
        service.select_final_hotel(session_id, selection_token=token, expected_shortlist_id=shortlist_id, expected_digest=digest, idempotency_key="final-key-stale")
    assert getattr(stale.value, "code", None) == "hotel_session_stale"


def test_thin_retry_endpoint_forces_same_digest_job_once(tmp_path, monkeypatch):
    monkeypatch.setattr("app.workers.job_worker.JobWorker.start", lambda self: None)
    database, _service, session_id, shortlist_id, _shortlist_digest, _token = _finalizable_flow(tmp_path, "retry-api")
    with database.connect() as connection:
        batch_id = connection.execute(
            "SELECT id FROM hotel_list_batches WHERE session_id=?", (session_id,)
        ).fetchone()[0]
    settings = _settings(tmp_path, thin=False)
    app = create_app(settings)
    with TestClient(app) as client:
        digest = app.state.hotel_list_repository.thin_names(batch_id)[1]
        with database.transaction() as connection:
            connection.execute(
                "UPDATE hotel_list_batches SET name_confirmation_hash=?,enrichment_digest=? WHERE id=?",
                (digest, digest, batch_id),
            )
        app.state.settings.hotel_thin_flow_enabled = True
        _login(client)
        response = client.post(
            f"/api/hotel-flow/{session_id}/retry-enrichment",
            json={"expected_digest": digest},
            headers={"Origin": "http://testserver", "Idempotency-Key": "thin-retry-api-1"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["reused"] is False
        replay = client.post(
            f"/api/hotel-flow/{session_id}/retry-enrichment",
            json={"expected_digest": digest},
            headers={"Origin": "http://testserver", "Idempotency-Key": "thin-retry-api-1"},
        )
        assert replay.status_code == 200
        assert replay.json()["reused"] is True
        assert replay.json()["job_id"] == response.json()["job_id"]
    with database.connect() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM jobs WHERE target_id=(SELECT id FROM hotel_list_batches WHERE session_id=?) AND job_type='hotel_list_shortlist'",
            (session_id,),
        ).fetchone()[0] == 2
        assert connection.execute(
            "SELECT COUNT(*) FROM hotel_shortlist_versions WHERE batch_id=(SELECT id FROM hotel_list_batches WHERE session_id=?)",
            (session_id,),
        ).fetchone()[0] == 1


def test_final_hotel_idempotency_key_is_scoped_to_shortlist(tmp_path):
    first = _finalizable_flow(tmp_path, "one")
    second = _finalizable_flow(tmp_path, "two")
    a = first[1].select_final_hotel(first[2], selection_token=first[5], expected_shortlist_id=first[3], expected_digest=first[4], idempotency_key="same-final-key")
    b = second[1].select_final_hotel(second[2], selection_token=second[5], expected_shortlist_id=second[3], expected_digest=second[4], idempotency_key="same-final-key")
    assert a["job_id"] != b["job_id"]


def test_final_hotel_http_post_and_aggregate_projection(tmp_path, monkeypatch):
    monkeypatch.setattr("app.workers.job_worker.JobWorker.start", lambda self: None)
    database, _, session_id, shortlist_id, digest, token = _finalizable_flow(tmp_path, "http")
    settings = _settings(tmp_path, thin=False)
    app = create_app(settings)
    with TestClient(app) as client:
        app.state.settings.hotel_thin_flow_enabled = True
        _login(client)
        response = client.post(
            f"/api/hotel-flow/{session_id}/final-hotel",
            json={"selection_token": token, "expected_shortlist_id": shortlist_id, "expected_digest": digest},
            headers={"Origin": "http://testserver", "Idempotency-Key": "http-final-key"},
        )
        assert response.status_code == 202, response.text
        body = client.get(f"/api/hotel-flow/{session_id}").json()
        assert body["stage"] == "finalization_waiting"
        assert body["final_selection"]["selection_token"] == token
        assert body["finalization_job"]["status"] == "queued"
        invalid = client.post(
            f"/api/hotel-flow/{session_id}/final-hotel",
            json={"selection_token": "invalid", "expected_shortlist_id": shortlist_id, "expected_digest": digest},
            headers={"Origin": "http://testserver", "Idempotency-Key": "http-invalid-key"},
        )
        assert invalid.status_code == 409 and invalid.json()["detail"]["error_code"] == "hotel_selection_token_invalid"
