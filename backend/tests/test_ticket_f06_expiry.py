from contextlib import closing
from datetime import datetime, timezone
import json

from fastapi.testclient import TestClient

from app.adapters.readiness.ticket import TicketReadinessProducer
from app.api.main import create_app
from app.config import Settings
from app.db import Database
from app.models.schemas import TripPlan
from app.repositories.readiness_repository import ReadinessRepository
from app.repositories.trip_repository import TripRepository
from app.repositories.ticket_repository import TicketRepository


def _database(tmp_path):
    database = Database(tmp_path)
    database.initialize()
    plan = TripPlan.model_validate({
        "city": "北京",
        "start_date": "2026-11-01",
        "end_date": "2026-11-01",
        "overall_suggestions": "按官方信息确认预约规则。",
        "days": [{
            "date": "2026-11-01", "day_index": 0, "description": "游览北京",
            "transportation": "公共交通", "accommodation": "北京",
            "attractions": [
                {"name": name, "address": "北京", "location": {"longitude": 116.4, "latitude": 39.9}, "visit_duration": 60, "description": f"参观{name}"}
                for name in ("故宫", "颐和园", "天坛")
            ],
        }],
    })
    trips = TripRepository(database)
    trip_id = trips.save(plan)
    snapshot = trips.get_current_snapshot(trip_id)
    assert snapshot is not None
    return database, trip_id, snapshot.version_id, snapshot.plan_hash


def _ticket_run(connection, trip_id, version_id, plan_hash, run_id="tr"):
    connection.execute(
        "INSERT INTO ticket_runs(id,trip_id,trip_version_id,trip_version_no,plan_hash,config_snapshot,provider_budget_json,extractor_version,rules_version,status,idempotency_key_hash,request_hash,created_at,updated_at) VALUES(?,?,?,?,?,'{}','{}','x','x','ready',?,?, 'now','now')",
        (run_id, trip_id, version_id, 1, plan_hash, f"key:{run_id}", f"request:{run_id}"),
    )


def _ticket_item(connection, *, run_id="tr", item_id, target_pointer, target_label, status, valid_until, evidence_valid_until, official_open_at, official_deadline):
    release_rule = {"kind": "fixed_datetime", "fixed_datetime": "2026-10-25T10:00:00+08:00", "timezone": "Asia/Shanghai"}
    connection.execute(
        "INSERT INTO ticket_items(id,run_id,target_pointer,target_label,target_hash,visit_date,requirement,real_name_status,release_rule_json,official_open_at,official_deadline,suggested_check_at,official_url,materials_json,status,checked_at,valid_until,item_version) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)",
        (
            item_id, run_id, target_pointer, target_label, f"hash-{item_id}", "2026-11-01", "paid_ticket", "unknown",
            json.dumps(release_rule, ensure_ascii=False), official_open_at, official_deadline,
            "2026-10-25T00:00:00+00:00", "https://official.example/book", '["身份证件"]', status,
            "2026-10-01T00:00:00+00:00", valid_until,
        ),
    )
    connection.execute(
        "INSERT INTO ticket_evidence(id,item_id,source_kind,authority,source_ref,source_url,title,excerpt,fact_json,captured_at,valid_until,content_hash,is_stale) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,0)",
        (
            f"evidence-{item_id}", item_id, "official", "official", f"source-{item_id}",
            "https://official.example/book", "官方预约说明", "故宫预约", json.dumps({"requirement": "required"}, ensure_ascii=False),
            "2026-10-01T00:00:00+00:00", evidence_valid_until, f"content-{item_id}",
        ),
    )


def test_ticket_detail_downgrades_expired_item_and_keeps_missing_ttl_compatible(tmp_path):
    database, trip_id, version_id, plan_hash = _database(tmp_path)
    with database.transaction() as connection:
        _ticket_run(connection, trip_id, version_id, plan_hash)
        _ticket_item(
            connection, item_id="expired", target_pointer="/days/0/attractions/0", target_label="故宫", status="confirmed",
            valid_until="2026-10-20T00:00:00+00:00", evidence_valid_until="2026-10-20T00:00:00+00:00",
            official_open_at="2026-10-25T02:00:00+00:00", official_deadline="2026-10-30T02:00:00+00:00",
        )
        _ticket_item(
            connection, item_id="legacy", target_pointer="/days/0/attractions/1", target_label="颐和园", status="confirmed",
            valid_until=None, evidence_valid_until=None,
            official_open_at="2026-10-25T02:00:00+00:00", official_deadline="2026-10-30T02:00:00+00:00",
        )
        _ticket_item(
            connection, item_id="fresh", target_pointer="/days/0/attractions/2", target_label="天坛", status="confirmed",
            valid_until="2026-11-10T00:00:00+00:00", evidence_valid_until="2026-11-10T00:00:00+00:00",
            official_open_at="2026-10-25T02:00:00+00:00", official_deadline="2026-10-30T02:00:00+00:00",
        )

    after_ttl = datetime(2026, 10, 28, tzinfo=timezone.utc)
    detail = TicketRepository(database).get_detail("tr", now=after_ttl)
    items = {item["id"]: item for item in detail["items"]}

    expired = items["expired"]
    assert expired["status"] == "unknown" and expired["stored_status"] == "confirmed"
    assert expired["is_expired"] is True and expired["valid_until"] == "2026-10-20T00:00:00+00:00"
    assert expired["official_open_at"] is None and expired["official_deadline"] is None and expired["official_url"] is None
    assert expired["ticket_price_text"] is None and expired["rule_text"] is None
    assert "official_open_at" in expired and "official_deadline" in expired
    assert expired["release_rule"]["kind"] == "unknown" and "daily_time" not in expired["release_rule"]
    assert expired["history"]["official_open_at"] == "2026-10-25T02:00:00+00:00"
    assert expired["history"]["official_deadline"] == "2026-10-30T02:00:00+00:00"
    assert expired["evidence"][0]["is_expired"] is True

    legacy = items["legacy"]
    assert legacy["status"] == "confirmed" and legacy.get("stored_status") is None
    assert legacy["is_expired"] is False and legacy["official_deadline"] == "2026-10-30T02:00:00+00:00"
    assert legacy.get("history") is None and legacy["evidence"][0]["is_expired"] is False

    fresh = items["fresh"]
    assert fresh["status"] == "confirmed" and fresh["is_expired"] is False
    assert fresh["official_deadline"] == "2026-10-30T02:00:00+00:00"
    current = TicketRepository(database).get_current(trip_id, now=after_ttl)
    assert next(item for item in current["items"] if item["id"] == "expired")["status"] == "unknown"
    with closing(database.connect()) as connection:
        raw = connection.execute("SELECT status,official_open_at,official_deadline FROM ticket_items WHERE id='expired'").fetchone()
    assert tuple(raw) == ("confirmed", "2026-10-25T02:00:00+00:00", "2026-10-30T02:00:00+00:00")


def test_ticket_detail_api_projects_expiry_with_a_fixed_clock(tmp_path, monkeypatch):
    database, trip_id, version_id, plan_hash = _database(tmp_path)
    with database.transaction() as connection:
        _ticket_run(connection, trip_id, version_id, plan_hash)
        _ticket_item(
            connection, item_id="expired", target_pointer="/days/0/attractions/0", target_label="故宫",
            status="confirmed", valid_until="2026-10-20T00:00:00+00:00",
            evidence_valid_until="2026-10-20T00:00:00+00:00",
            official_open_at="2026-10-25T02:00:00+00:00", official_deadline="2026-10-30T02:00:00+00:00",
        )
    settings = Settings(
        _env_file=None, app_env="test", app_access_password="password",
        app_data_dir=tmp_path, ticket_enabled=True, readiness_enabled=True,
        job_worker_enabled=True,
    )
    monkeypatch.setattr("app.workers.job_worker.JobWorker.start", lambda self: None)
    after_ttl = datetime(2026, 10, 28, tzinfo=timezone.utc)
    with TestClient(create_app(settings)) as client:
        login = client.post("/api/auth/login", json={"password": "password"}, headers={"Origin": "http://testserver"})
        assert login.status_code == 200
        repository = client.app.state.ticket_repository
        original_get_detail = repository.get_detail
        repository.get_detail = lambda run_id: original_get_detail(run_id, now=after_ttl)
        response = client.get("/api/ticket-runs/tr", headers={"Origin": "http://testserver"})
    assert response.status_code == 200
    item = response.json()["items"][0]
    assert item["status"] == "unknown" and item["stored_status"] == "confirmed"
    assert item["is_expired"] is True and item["official_deadline"] is None
    assert item["history"]["official_deadline"] == "2026-10-30T02:00:00+00:00"


def test_ticket_readiness_producer_rechecks_expired_item_only(tmp_path):
    database, trip_id, version_id, plan_hash = _database(tmp_path)
    with database.transaction() as connection:
        _ticket_run(connection, trip_id, version_id, plan_hash)
        _ticket_item(
            connection, item_id="expired", target_pointer="/days/0/attractions/0", target_label="故宫", status="confirmed",
            valid_until="2026-10-20T00:00:00+00:00", evidence_valid_until="2026-10-20T00:00:00+00:00",
            official_open_at="2026-10-25T02:00:00+00:00", official_deadline="2026-10-30T02:00:00+00:00",
        )
        _ticket_item(
            connection, item_id="legacy", target_pointer="/days/0/attractions/1", target_label="颐和园", status="confirmed",
            valid_until=None, evidence_valid_until=None,
            official_open_at="2026-10-25T02:00:00+00:00", official_deadline="2026-10-30T02:00:00+00:00",
        )
        _ticket_item(
            connection, item_id="fresh", target_pointer="/days/0/attractions/2", target_label="天坛", status="confirmed",
            valid_until="2026-11-10T00:00:00+00:00", evidence_valid_until="2026-11-10T00:00:00+00:00",
            official_open_at="2026-10-25T02:00:00+00:00", official_deadline="2026-10-30T02:00:00+00:00",
        )
    run = {"trip_id": trip_id, "trip_version_id": version_id, "plan_hash": plan_hash}
    after_ttl = datetime(2026, 10, 28, tzinfo=timezone.utc)
    with closing(database.connect()) as connection:
        proposals, issues = TicketReadinessProducer().produce(connection, run, now=after_ttl)

    assert not issues
    expired = [item for item in proposals if item["target_pointer"] == "/days/0/attractions/0"]
    assert len(expired) == 1 and expired[0]["action_type"] == "requirement_check"
    assert "已过期" in expired[0]["description"]
    assert expired[0]["official_open_at"] is None and expired[0]["official_deadline"] is None
    assert expired[0]["trusted_url"] is None and expired[0]["suggested_check_at"] == after_ttl.isoformat()
    active = [item for item in proposals if item["target_pointer"] in {"/days/0/attractions/1", "/days/0/attractions/2"}]
    assert {item["target_pointer"] for item in active} == {"/days/0/attractions/1", "/days/0/attractions/2"}
    assert all(item["action_type"] == "ticket_purchase" for item in active)
    assert all(item["official_deadline"] == "2026-10-30T02:00:00+00:00" for item in active)


def test_saved_readiness_ticket_action_is_projected_expired_without_mutating_history(tmp_path):
    database, trip_id, version_id, _plan_hash = _database(tmp_path)
    readiness = ReadinessRepository(database)
    run, _ = readiness.create_run(trip_id, expected_trip_version_id=version_id, idempotency_key="f06-readiness")
    job = readiness.jobs.lease_next("f06-worker", lease_seconds=60)
    assert job is not None
    assert readiness.mark_running(run["id"], lease_guard=(job.id, job.lease_owner, job.attempt_count))
    actions = [
        {
            "id": "expired-action", "action_key": "ticket-expired", "domain": "ticket",
            "action_type": "ticket_purchase", "target_kind": "attraction",
            "target_pointer": "/days/0/attractions/0", "target_label": "故宫", "target_hash": "hash",
            "title": "购买 故宫 门票", "description": "请在官方页面购票。", "severity": "blocking",
            "official_open_at": "2026-10-25T02:00:00+00:00", "official_deadline": "2026-10-30T02:00:00+00:00",
            "deadline_kind": "official", "trusted_url": "https://official.example/book", "materials": [],
            "source_rule": "ticket_item", "source_rule_version": "1",
            "evidence": [{"id": "expired-action-evidence", "source_kind": "official_page", "source_ref": "ticket:source", "authority": "official", "fact_snapshot": {}, "captured_at": "2026-10-01T00:00:00+00:00", "valid_until": "2026-10-20T00:00:00+00:00", "content_hash": "expired-hash"}],
        },
        {
            "id": "legacy-action", "action_key": "ticket-legacy", "domain": "ticket",
            "action_type": "reservation", "target_kind": "attraction",
            "target_pointer": "/days/0/attractions/1", "target_label": "颐和园", "target_hash": "legacy-hash",
            "title": "预约 颐和园", "description": "请通过官方入口确认。", "severity": "important",
            "official_deadline": "2026-10-30T02:00:00+00:00", "deadline_kind": "official",
            "trusted_url": "https://official.example/legacy", "materials": [],
            "source_rule": "ticket_item", "source_rule_version": "1",
            "evidence": [{"id": "legacy-action-evidence", "source_kind": "official_page", "source_ref": "ticket:legacy", "authority": "official", "fact_snapshot": {}, "captured_at": "2026-10-01T00:00:00+00:00", "valid_until": None, "content_hash": "legacy-hash"}],
        },
        {
            "id": "dismissed-action", "action_key": "ticket-dismissed", "domain": "ticket",
            "action_type": "reservation", "target_kind": "attraction",
            "target_pointer": "/days/0/attractions/2", "target_label": "天坛", "target_hash": "dismissed-hash",
            "title": "预约天坛", "description": "旧证据确认需要预约。", "severity": "important",
            "official_deadline": "2026-10-30T02:00:00+00:00", "deadline_kind": "official",
            "trusted_url": "https://official.example/dismissed", "materials": [],
            "source_rule": "ticket_item", "source_rule_version": "1",
            "evidence": [{"id": "dismissed-action-evidence", "source_kind": "official_page", "source_ref": "ticket:dismissed", "authority": "official", "fact_snapshot": {}, "captured_at": "2026-10-01T00:00:00+00:00", "valid_until": "2026-10-20T00:00:00+00:00", "content_hash": "dismissed-hash"}],
        },
        {
            "id": "pending-system-action", "action_key": "ticket-pending-system", "domain": "ticket",
            "action_type": "ticket_purchase", "target_kind": "attraction",
            "target_pointer": "/days/0/attractions/0", "target_label": "故宫", "target_hash": "pending-system-hash",
            "title": "购买 故宫 门票", "description": "请在官方页面购票。", "severity": "blocking",
            "official_deadline": "2026-10-30T02:00:00+00:00", "deadline_kind": "official",
            "trusted_url": "https://official.example/pending", "materials": [],
            "source_rule": "ticket_item", "source_rule_version": "1",
            "evidence": [{"id": "pending-system-evidence", "source_kind": "official_page", "source_ref": "ticket:pending-system", "authority": "official", "fact_snapshot": {}, "captured_at": "2026-10-01T00:00:00+00:00", "valid_until": "2026-10-20T00:00:00+00:00", "content_hash": "pending-system-hash"}],
        },
        {
            "id": "pending-user-action", "action_key": "ticket-pending-user", "origin": "user", "domain": "ticket",
            "action_type": "ticket_purchase", "target_kind": "attraction",
            "target_pointer": "/days/0/attractions/1", "target_label": "颐和园", "target_hash": "pending-user-hash",
            "title": "用户自建购票提示", "description": "用户事项。", "severity": "info",
            "official_deadline": "2026-10-30T02:00:00+00:00", "deadline_kind": "official",
            "trusted_url": "https://official.example/user", "materials": [],
            "source_rule": "ticket_item", "source_rule_version": "1",
            "evidence": [{"id": "pending-user-evidence", "source_kind": "official_page", "source_ref": "ticket:pending-user", "authority": "official", "fact_snapshot": {}, "captured_at": "2026-10-01T00:00:00+00:00", "valid_until": "2026-10-20T00:00:00+00:00", "content_hash": "pending-user-hash"}],
        },
    ]
    assert readiness.publish_result(
        run["id"], lease_guard=(job.id, job.lease_owner, job.attempt_count), status="ready",
        actions=actions, issues=[], summary={"actions": 5, "issues": 0},
    )
    assert readiness.jobs.succeed(job.id, job.lease_owner, attempt_count=job.attempt_count)
    assert readiness.append_event("expired-action", event_type="complete", idempotency_key="completed-before-expiry")
    assert readiness.append_event("dismissed-action", event_type="dismiss", idempotency_key="dismissed-before-expiry")
    assert readiness.append_override(
        "expired-action", patch={"display_title": "我的购票事项", "user_note": "已购票", "extra_materials": ["订单"]},
        idempotency_key="override-before-expiry",
    )
    assert readiness.append_override(
        "pending-system-action", patch={"display_title": "我的购票待办", "user_note": "留意官方通知"},
        idempotency_key="pending-system-override",
    )

    after_ttl = datetime(2026, 10, 28, tzinfo=timezone.utc)
    detail = readiness.get_detail(run["id"], now=after_ttl)
    expired = next(item for item in detail["actions"] if item["id"] == "expired-action")
    assert expired["is_expired"] is True and expired["requires_recheck"] is True
    assert expired.get("official_open_at") is None and expired.get("official_deadline") is None
    assert expired.get("trusted_domain") is None and expired.get("trusted_url") is None
    assert expired["progress"] == "completed"
    assert expired["action_type"] == "ticket_purchase" and expired["severity"] == "blocking"
    assert expired["title"] == "我的购票事项" and expired["user_note"] == "已购票"
    assert expired["materials"] == ["订单"]
    assert expired["history"]["official_open_at"] == "2026-10-25T02:00:00+00:00"
    assert expired["history"]["official_deadline"] == "2026-10-30T02:00:00+00:00"
    assert expired["history"]["progress"] == "completed"
    dismissed = next(item for item in detail["actions"] if item["id"] == "dismissed-action")
    assert dismissed["is_expired"] is True and dismissed["progress"] == "dismissed"
    assert dismissed["action_type"] == "reservation"
    assert dismissed["history"]["progress"] == "dismissed"
    assert dismissed["history"]["action_type"] == "reservation"
    pending_system = next(item for item in detail["actions"] if item["id"] == "pending-system-action")
    assert pending_system["is_expired"] is True and pending_system["requires_recheck"] is True
    assert pending_system["action_type"] == "requirement_check" and pending_system["severity"] == "important"
    assert pending_system["title"] == "我的购票待办" and pending_system["user_note"] == "留意官方通知"
    assert pending_system["history"]["action_type"] == "ticket_purchase"
    assert pending_system["history"]["title"] == "购买 故宫 门票"
    assert pending_system["history"]["severity"] == "blocking"
    pending_user = next(item for item in detail["actions"] if item["id"] == "pending-user-action")
    assert pending_user["is_expired"] is True and pending_user["action_type"] == "ticket_purchase"
    assert pending_user["title"] == "用户自建购票提示" and pending_user["severity"] == "info"
    legacy = next(item for item in detail["actions"] if item["id"] == "legacy-action")
    assert legacy.get("is_expired") is None and legacy["official_deadline"] == "2026-10-30T02:00:00+00:00"

    with closing(database.connect()) as connection:
        raw = connection.execute("SELECT official_open_at,official_deadline,trusted_url FROM readiness_actions WHERE id='expired-action'").fetchone()
        event = connection.execute("SELECT event_type FROM readiness_action_events WHERE action_id='expired-action'").fetchone()
        override = connection.execute("SELECT patch_json FROM readiness_action_overrides WHERE action_id='expired-action'").fetchone()
    assert tuple(raw) == ("2026-10-25T02:00:00+00:00", "2026-10-30T02:00:00+00:00", "https://official.example/book")
    assert event["event_type"] == "complete"
    assert json.loads(override["patch_json"])["user_note"] == "已购票"
