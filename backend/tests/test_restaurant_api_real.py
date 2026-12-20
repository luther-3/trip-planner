import json
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from app.api.main import create_app
from app.config import Settings


ORIGIN = {"Origin": "http://testserver"}


def _client(tmp_path: Path):
    app = create_app(Settings(app_env="test", app_access_password="pw", app_data_dir=tmp_path,
                              restaurant_enabled=True, app_enable_docs=False, amap_api_key="test",
                              _env_file=None))
    return TestClient(app)


def _seed_trip(client: TestClient) -> tuple[str, str]:
    # Keep this API-level: login is real and the trip/version rows are the same
    # rows consumed by the restaurant route.
    assert client.post("/api/auth/login", json={"password": "pw"}).status_code == 200
    with client.app.state.database.transaction() as c:
        c.execute("INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) VALUES ('trip-r','ver-r','now','now',1,'杭州','2026-09-01','2026-09-01','{}')")
        c.execute("INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) VALUES ('ver-r','trip-r',1,1,'hash-r','杭州','2026-09-01','2026-09-01','{}','now')")
    return "trip-r", "ver-r"


def test_restaurant_real_api_auth_origin_atomic_idempotency_and_version_conflicts(
    tmp_path: Path, monkeypatch,
):
    monkeypatch.setattr("app.workers.job_worker.JobWorker.start", lambda self: None)
    with _client(tmp_path) as client:
        assert client.get("/api/trips/trip-r/restaurants/current").status_code == 401
        trip, version = _seed_trip(client)
        body = {"expected_trip_version_id": version, "budget_per_person_minor": 12500,
                "dietary_restrictions": ["vegetarian"], "preferred_tags": ["local"],
                "avoid_tags": ["chain"], "party_size": 2}
        no_origin = client.post(f"/api/trips/{trip}/restaurant-runs", json=body,
                                headers={"Idempotency-Key": "rest-key-1"})
        assert no_origin.status_code == 403
        first = client.post(f"/api/trips/{trip}/restaurant-runs", json=body,
                            headers={**ORIGIN, "Idempotency-Key": "rest-key-1"})
        assert first.status_code == 202 and first.json()["job_created"] is True
        replay = client.post(f"/api/trips/{trip}/restaurant-runs", json=body,
                             headers={**ORIGIN, "Idempotency-Key": "rest-key-1"})
        assert replay.status_code == 202 and replay.json()["reused"] is True
        assert replay.json()["run_id"] == first.json()["run_id"]
        with client.app.state.database.connect() as c:
            assert c.execute("SELECT COUNT(*) FROM jobs WHERE target_id=?", (first.json()["run_id"],)).fetchone()[0] == 1
        conflict = client.post(f"/api/trips/{trip}/restaurant-runs", json={**body, "party_size": 3},
                               headers={**ORIGIN, "Idempotency-Key": "rest-key-1"})
        assert conflict.status_code == 409 and conflict.json()["detail"]["error_code"] == "idempotency_conflict"
        wrong = client.post(f"/api/trips/{trip}/restaurant-runs", json={**body, "expected_trip_version_id": "old"},
                            headers={**ORIGIN, "Idempotency-Key": "rest-key-2"})
        assert wrong.status_code == 409 and wrong.json()["detail"]["error_code"] == "restaurant_version_conflict"
        current = client.get(f"/api/trips/{trip}/restaurants/current")
        detail = client.get(f"/api/restaurant-runs/{first.json()['run_id']}")
        assert current.status_code == detail.status_code == 200
        assert current.json()["preferences"]["budget_per_person_minor"] == 12500
        cancelled = client.post(f"/api/restaurant-runs/{first.json()['run_id']}/cancel", headers=ORIGIN)
        assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"
        assert "Traceback" not in cancelled.text and "sqlite" not in cancelled.text.lower()


def test_restaurant_choice_validation_idempotency_and_stale_write_protection(
    tmp_path: Path, monkeypatch,
):
    monkeypatch.setattr("app.workers.job_worker.JobWorker.start", lambda self: None)
    with _client(tmp_path) as client:
        trip, version = _seed_trip(client)
        response = client.post(f"/api/trips/{trip}/restaurant-runs",
                               json={"expected_trip_version_id": version},
                               headers={**ORIGIN, "Idempotency-Key": "rest-key-3"})
        run_id = response.json()["run_id"]
        with client.app.state.database.transaction() as c:
            c.execute("INSERT INTO restaurant_candidates(id,run_id,logical_key,display_name,normalized_name,city,source_kind,source_ref,resolution_status,knowledge_signals_json,dynamic_status,reservation_status,eligibility,reasons_json,created_at) VALUES ('cand-r',?,'k','Test 餐厅','test','杭州','planner_meal','/meals/0','unresolved','{}','unknown','unknown','eligible','[]','now')", (run_id,))
            c.execute("INSERT INTO restaurant_anchors(id,run_id,candidate_id,day_pointer,meal_segment,slot,detour_seconds,reason,risk_json,created_at) VALUES ('anchor-r',?,'cand-r','day-1','dinner','anchor_1',0,'test','[]','now')", (run_id,))
        invalid = client.post("/api/restaurant-anchors/anchor-r/events", json={"event_type": "bogus"}, headers={**ORIGIN, "Idempotency-Key": "choice-1"})
        assert invalid.status_code == 422
        accepted = client.post("/api/restaurant-anchors/anchor-r/events", json={"event_type": "accept"}, headers={**ORIGIN, "Idempotency-Key": "choice-1"})
        replay = client.post("/api/restaurant-anchors/anchor-r/events", json={"event_type": "accept"}, headers={**ORIGIN, "Idempotency-Key": "choice-1"})
        assert accepted.status_code == 200 and replay.json()["reused"] is True
        changed = client.post("/api/restaurant-anchors/anchor-r/events", json={"event_type": "dismiss"}, headers={**ORIGIN, "Idempotency-Key": "choice-1"})
        assert changed.status_code == 409
        with client.app.state.database.transaction() as c:
            c.execute("UPDATE restaurant_runs SET status='stale' WHERE id=?", (run_id,))
        stale = client.post("/api/restaurant-anchors/anchor-r/events", json={"event_type": "reopen"}, headers={**ORIGIN, "Idempotency-Key": "choice-2"})
        assert stale.status_code == 409 and stale.json()["detail"]["error_code"] == "restaurant_run_not_writable"
        assert client.get("/api/restaurant-anchors/anchor-r").json()["candidate"]["source_ref"] == "/meals/0"


def test_meal_refresh_reuses_hotel_sights_preferences_and_projects_a_new_version(tmp_path, monkeypatch):
    from test_restaurant_meal_projection import _hotel_plan, _strip_meals
    from app.services.restaurant_meal_projection import RestaurantMealProjectionService

    monkeypatch.setattr("app.workers.job_worker.JobWorker.start", lambda self: None)
    with _client(tmp_path) as client:
        assert client.post("/api/auth/login", json={"password": "pw"}).status_code == 200
        trips = client.app.state.trip_repository
        repo = client.app.state.restaurant_repository
        original = _hotel_plan()
        trip_id = trips.save(original)
        snapshot = trips.get_current_snapshot(trip_id)
        repo.create_run(
            trip_id=trip_id, trip_version_id=snapshot.version_id,
            trip_version_no=snapshot.version_no, plan_hash=snapshot.plan_hash,
            preferences={"avoid_tags": ["排队"]}, idempotency_key="previous-preferences",
        )
        path = f"/api/trips/{trip_id}/meal-refresh"
        body = {"expected_trip_version_id": snapshot.version_id}
        headers = {**ORIGIN, "Idempotency-Key": "refresh-key-1"}
        assert client.post(path, json=body, headers={"Idempotency-Key": "refresh-key-1"}).status_code == 403
        assert client.post(path, json={"expected_trip_version_id": "old"}, headers=headers).status_code == 409
        first = client.post(path, json=body, headers=headers)
        replay = client.post(path, json=body, headers=headers)
        assert first.status_code == replay.status_code == 202
        assert first.json()["run_id"] == replay.json()["run_id"] and replay.json()["reused"]
        run = repo.get_run(first.json()["run_id"])
        assert run["config"]["project_meals"] is True
        assert run["preferences"]["avoid_tags"] == ["排队"]
        summary = {"meal_options": [{
            "day_pointer": "/days/0", "meal_segment": "lunch", "display_name": "新餐食候选",
            "source_kind": "local_knowledge", "verification_status": "unverified",
            "cuisine_type": "小面", "area_label": "区域待确认", "risks": [],
        }]}
        with client.app.state.database.transaction() as connection:
            connection.execute("UPDATE restaurant_runs SET status='partial',summary_json=? WHERE id=?",
                               (json.dumps(summary, ensure_ascii=False), run["id"]))
        projected = RestaurantMealProjectionService(client.app.state.database, trips).project_ready_run(
            run["id"], job_id=first.json()["job_id"],
        )
        updated = trips.get_current_snapshot(trip_id)
        assert updated.version_id == projected and updated.version_no == snapshot.version_no + 1
        assert _strip_meals(updated.plan) == _strip_meals(original)
        assert updated.plan.days[0].meals[0].name == "新餐食候选"
        # A later explicit request refreshes an already-generated result.
        next_request = client.post(path, json={"expected_trip_version_id": updated.version_id},
                                   headers={**ORIGIN, "Idempotency-Key": "refresh-key-2"})
        assert next_request.status_code == 202
        assert next_request.json()["run_id"] != run["id"]


def test_meal_refresh_requires_a_saved_hotel(tmp_path, monkeypatch):
    from test_restaurant_light import _plan

    monkeypatch.setattr("app.workers.job_worker.JobWorker.start", lambda self: None)
    with _client(tmp_path) as client:
        client.post("/api/auth/login", json={"password": "pw"})
        trips = client.app.state.trip_repository
        trip_id = trips.save(_plan())
        snapshot = trips.get_current_snapshot(trip_id)
        response = client.post(f"/api/trips/{trip_id}/meal-refresh",
                               json={"expected_trip_version_id": snapshot.version_id},
                               headers={**ORIGIN, "Idempotency-Key": "refresh-no-hotel"})
        assert response.status_code == 409
        assert response.json()["detail"]["error_code"] == "restaurant_final_hotel_missing"
