from pathlib import Path

from fastapi.testclient import TestClient

from app.api.main import create_app
from app.config import Settings


def _seed(client):
    with client.app.state.database.transaction() as c:
        c.execute("INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) VALUES('trip','v1','now','now',1,'X','2026-01-01','2026-01-02','{}')")
        c.execute("INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) VALUES('v1','trip',1,1,'h','X','2026-01-01','2026-01-02','{}','now')")
        c.execute("INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) VALUES('v2','trip',2,1,'h2','X','2026-01-02','2026-01-03','{}','now')")
        c.execute("INSERT INTO audit_runs(id,trip_id,trip_version_id,trip_version_no,plan_hash,status,idempotency_key_hash,request_hash,config_snapshot,created_at,updated_at) VALUES('audit','trip','v1',1,'h','completed','k','q','{}','now','now')")


def _headers(key="key-0001"):
    return {"Origin": "http://testserver", "Idempotency-Key": key}


def _app(tmp_path):
    return create_app(Settings(_env_file=None, app_env="test", app_access_password="password", app_data_dir=tmp_path, readiness_enabled=True, job_worker_enabled=True))


def test_readiness_api_feature_flag_and_idempotence(tmp_path: Path):
    disabled = Settings(_env_file=None, app_env="test", app_access_password="password", app_data_dir=tmp_path / "off", readiness_enabled=False, job_worker_enabled=False)
    with TestClient(create_app(disabled)) as client:
        assert client.post("/api/auth/login", json={"password": "password"}).status_code == 200
        assert client.get("/api/trips/no/readiness/current").status_code == 503


def test_readiness_api_real_client_auth_origin_idempotency_and_writes(tmp_path: Path):
    with TestClient(_app(tmp_path)) as client:
        _seed(client)
        assert client.post("/api/trips/trip/readiness-runs", json={"expected_trip_version_id": "v1"}, headers=_headers()).status_code == 401
        assert client.post("/api/auth/login", json={"password": "password"}).status_code == 200
        no_origin = client.post("/api/trips/trip/readiness-runs", json={"expected_trip_version_id": "v1"}, headers={"Idempotency-Key": "key-0001"})
        assert no_origin.status_code == 403
        first = client.post("/api/trips/trip/readiness-runs", json={"expected_trip_version_id": "v1", "audit_run_id": "audit"}, headers=_headers())
        assert first.status_code == 202
        run_id = first.json()["run_id"]
        replay = client.post("/api/trips/trip/readiness-runs", json={"expected_trip_version_id": "v1", "audit_run_id": "audit"}, headers=_headers())
        assert replay.status_code == 202 and replay.json()["reused"] is True
        conflict = client.post("/api/trips/trip/readiness-runs", json={"expected_trip_version_id": "v1"}, headers=_headers())
        assert conflict.status_code == 409 and conflict.json()["detail"]["error_code"] == "idempotency_conflict"
        mismatch = client.post("/api/trips/trip/readiness-runs", json={"expected_trip_version_id": "v2"}, headers=_headers("key-0003"))
        assert mismatch.status_code == 409 and mismatch.json()["detail"]["error_code"] == "readiness_version_conflict"
        bad_key = client.post("/api/trips/trip/readiness-runs", json={"expected_trip_version_id": "v1"}, headers=_headers("short"))
        assert bad_key.status_code == 400 and bad_key.json()["detail"]["error_code"] == "invalid_idempotency_key"
        detail = client.get(f"/api/readiness-runs/{run_id}")
        assert detail.status_code == 200 and detail.json()["trip_version_id"] == "v1"
        manual = client.post(f"/api/readiness-runs/{run_id}/actions/manual", json={"title": "Passport", "materials": ["ID"]}, headers=_headers("manual-0001"))
        assert manual.status_code == 201
        action_id = manual.json()["id"]
        assert client.post(f"/api/readiness-actions/{action_id}/events", json={"event_type": "unknown"}, headers=_headers("event-0001")).status_code == 422
        event = client.post(f"/api/readiness-actions/{action_id}/events", json={"event_type": "complete"}, headers=_headers("event-0001"))
        assert event.status_code == 200
        assert client.post(f"/api/readiness-actions/{action_id}/events", json={"event_type": "complete"}, headers=_headers("event-0001")).status_code == 200
        override = client.post(f"/api/readiness-actions/{action_id}/override", json={"user_note": "ready", "user_due_at": "2026-01-01T12:00:00+08:00", "severity": "blocking"}, headers=_headers("override-01"))
        assert override.status_code == 422
        override = client.post(f"/api/readiness-actions/{action_id}/override", json={"user_note": "ready", "user_due_at": "2026-01-01T12:00:00+08:00"}, headers=_headers("override-01"))
        assert override.status_code == 200
        assert client.post(f"/api/readiness-runs/{run_id}/cancel", headers=_headers("cancel-01")).status_code == 200
        assert client.post(f"/api/readiness-runs/{run_id}/actions/manual", json={"title": "later"}, headers=_headers("manual-0002")).status_code == 409


def test_readiness_api_audit_conflict_stale_and_error_sanitization(tmp_path: Path):
    with TestClient(_app(tmp_path)) as client:
        _seed(client)
        client.post("/api/auth/login", json={"password": "password"})
        incompatible = client.post("/api/trips/trip/readiness-runs", json={"expected_trip_version_id": "v1", "audit_run_id": "missing"}, headers=_headers("audit-0001"))
        assert incompatible.status_code == 409 and incompatible.json()["detail"]["error_code"] == "readiness_audit_incompatible"
        run = client.post("/api/trips/trip/readiness-runs", json={"expected_trip_version_id": "v1"}, headers=_headers("stale-0001")).json()["run_id"]
        with client.app.state.database.transaction() as c:
            c.execute("UPDATE trips SET current_version_id='v2' WHERE id='trip'")
        response = client.post(f"/api/readiness-runs/{run}/actions/manual", json={"title": "stale"}, headers=_headers("stale-manu"))
        assert response.status_code == 409 and response.json()["detail"]["error_code"] == "readiness_run_not_ready"
        missing = client.get("/api/readiness-runs/does-not-exist")
        assert missing.status_code == 404 and missing.json()["detail"]["error_code"] == "readiness_run_not_found"
