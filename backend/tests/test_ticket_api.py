from pathlib import Path
import json

from fastapi.testclient import TestClient

from app.api.main import create_app
from app.config import Settings


ORIGIN = {"Origin": "http://testserver"}


def _app(tmp_path: Path):
    return create_app(Settings(_env_file=None, app_env="test", app_access_password="password", app_data_dir=tmp_path, ticket_enabled=True, job_worker_enabled=True))


def _seed(client: TestClient):
    plan = {"city": "X", "start_date": "2026-01-01", "end_date": "2026-01-01", "days": [{"date": "2026-01-01", "attractions": [{"name": "Museum", "address": "X"}]}]}
    with client.app.state.database.transaction() as c:
        raw = json.dumps(plan, ensure_ascii=False)
        c.execute("INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) VALUES('trip','v1','now','now',1,'X','2026-01-01','2026-01-01',?)", (raw,))
        c.execute("INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) VALUES('v1','trip',1,1,'hash','X','2026-01-01','2026-01-01',?,'now')", (raw,))


def _headers(key="ticket-key-01"):
    return {**ORIGIN, "Idempotency-Key": key}


def test_ticket_api_auth_origin_version_idempotency_and_current(tmp_path: Path):
    with TestClient(_app(tmp_path)) as client:
        _seed(client)
        assert client.get("/api/trips/trip/tickets/current").status_code == 401
        assert client.post("/api/auth/login", json={"password": "password"}).status_code == 200
        body = {"expected_trip_version_id": "v1"}
        assert client.post("/api/trips/trip/ticket-runs", json=body, headers={"Idempotency-Key": "ticket-key-01"}).status_code == 403
        first = client.post("/api/trips/trip/ticket-runs", json=body, headers=_headers())
        assert first.status_code == 202
        replay = client.post("/api/trips/trip/ticket-runs", json=body, headers=_headers())
        assert replay.status_code == 202 and replay.json()["reused"] is True
        conflict = client.post("/api/trips/trip/ticket-runs", json={"expected_trip_version_id": "v1", "audit_run_id": "different"}, headers=_headers())
        assert conflict.status_code == 409
        mismatch = client.post("/api/trips/trip/ticket-runs", json={"expected_trip_version_id": "old"}, headers=_headers("ticket-key-02"))
        assert mismatch.status_code == 409 and mismatch.json()["detail"]["error_code"] == "ticket_version_conflict"
        detail = client.get(f"/api/ticket-runs/{first.json()['run_id']}")
        assert detail.status_code == 200 and detail.json()["trip_version_id"] == "v1"
        cancel = client.post(f"/api/ticket-runs/{first.json()['run_id']}/cancel", headers=_headers("ticket-cancel-1"))
        assert cancel.status_code in {200, 409}


def test_ticket_api_sensitive_evidence_and_issue_errors_are_sanitized(tmp_path: Path):
    with TestClient(_app(tmp_path)) as client:
        _seed(client); client.post("/api/auth/login", json={"password": "password"})
        run = client.post("/api/trips/trip/ticket-runs", json={"expected_trip_version_id": "v1"}, headers=_headers("ticket-key-03")).json()["run_id"]
        with client.app.state.database.transaction() as c:
            c.execute("INSERT INTO ticket_items(id,run_id,target_pointer,target_label,target_hash,visit_date,requirement,real_name_status,release_rule_json,materials_json,status,checked_at,item_version) VALUES('item',?,'/days/0/attractions/0','Museum','hash','2026-01-01','unknown','unknown','{\"kind\":\"unknown\",\"timezone\":\"Asia/Shanghai\"}','[]','unknown','2026-01-01T00:00:00+08:00',1)", (run,))
        sensitive = client.post("/api/ticket-items/item/evidence", json={"text": "11010519491231002X", "selected_target": "Museum"}, headers=_headers("evidence-01"))
        assert sensitive.status_code == 400 and "110105" not in sensitive.text and "Traceback" not in sensitive.text
        unsafe = client.post("/api/ticket-items/item/evidence", json={"text": "Museum official", "source_url": "http://127.0.0.1/x", "selected_target": "Museum"}, headers=_headers("evidence-02"))
        assert unsafe.status_code == 400 and "sqlite" not in unsafe.text.lower()


def test_ticket_user_evidence_and_issue_resolution_idempotency_are_request_bound(tmp_path: Path):
    with TestClient(_app(tmp_path)) as client:
        _seed(client); client.post("/api/auth/login", json={"password": "password"})
        run = client.post("/api/trips/trip/ticket-runs", json={"expected_trip_version_id": "v1"}, headers=_headers("ticket-key-04")).json()["run_id"]
        with client.app.state.database.transaction() as c:
            c.execute("INSERT INTO ticket_items(id,run_id,target_pointer,target_label,target_hash,visit_date,requirement,real_name_status,release_rule_json,materials_json,status,checked_at,item_version) VALUES('item2',?,'/days/0/attractions/0','Museum','hash','2026-01-01','unknown','unknown','{\"kind\":\"unknown\",\"timezone\":\"Asia/Shanghai\"}','[]','unknown','2026-01-01T00:00:00+08:00',1)", (run,))
            c.execute("INSERT INTO ticket_review_issues(id,run_id,item_id,target_pointer,kind,status,details_json,created_at) VALUES('issue',?,'item2','/days/0/attractions/0','identity','open','{}','now')", (run,))
        h = _headers("evidence-replay")
        first = client.post("/api/ticket-items/item2/evidence", json={"text": "Museum official", "source_url": "https://official.example/a", "selected_target": "Museum"}, headers=h)
        replay = client.post("/api/ticket-items/item2/evidence", json={"text": "Museum official", "source_url": "https://official.example/a", "selected_target": "Museum"}, headers=h)
        changed = client.post("/api/ticket-items/item2/evidence", json={"text": "Museum official", "source_url": "https://official.example/b", "selected_target": "Museum"}, headers=h)
        assert first.status_code == replay.status_code == 200 and changed.status_code == 409
        issue_h = _headers("issue-replay")
        resolved = client.post("/api/ticket-review-issues/issue/resolve", json={"status": "resolved", "note": "ok"}, headers=issue_h)
        replay_issue = client.post("/api/ticket-review-issues/issue/resolve", json={"status": "resolved", "note": "ok"}, headers=issue_h)
        changed_issue = client.post("/api/ticket-review-issues/issue/resolve", json={"status": "resolved", "note": "different"}, headers=issue_h)
        assert resolved.status_code == replay_issue.status_code == 200 and changed_issue.status_code == 409
