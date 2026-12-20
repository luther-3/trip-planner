from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
import hashlib
import json
from pathlib import Path
import threading
from uuid import uuid4

from fastapi.testclient import TestClient

from app.api.main import create_app
from app.config import Settings
from app.models.schemas import DayPlan, Meal, TripPlan
from app.repositories.trip_repository import TripRepository
from app.services import mobile_snapshot_reader as mobile_snapshot_reader_module


def _make_client(
    data_dir: Path, *, mobile_enabled: bool = True, ticket_enabled: bool = False,
    readiness_enabled: bool = False, job_worker_enabled: bool = False,
) -> TestClient:
    settings = Settings(
        _env_file=None,
        app_env="test",
        app_access_password="shared-password",
        mobile_enabled=mobile_enabled,
        ticket_enabled=ticket_enabled,
        readiness_enabled=readiness_enabled,
        app_data_dir=data_dir,
        job_worker_enabled=job_worker_enabled,
        knowledge_worker_enabled=False,
    )
    return TestClient(create_app(settings))


def _plan(city: str, *, internal_meal_marker: bool = False) -> TripPlan:
    meal_description = "核对营业时间"
    days = []
    if internal_meal_marker:
        meal_description += "；跨餐次复用规则"
        days = [
            DayPlan(
                date="2026-11-01",
                day_index=0,
                description="走访市区",
                transportation="步行",
                accommodation="市中心",
                attractions=[],
                meals=[Meal(type="lunch", name="本地餐厅", description=meal_description)],
            )
        ]
    return TripPlan(
        city=city,
        start_date="2026-11-01",
        end_date="2026-11-01",
        days=days,
        overall_suggestions="保存的公共建议",
    )


def _connect(client: TestClient) -> tuple[str, str]:
    response = client.post("/api/mobile/connect", json={"password": "shared-password"})
    assert response.status_code == 200
    payload = response.json()
    return payload["server_id"], payload["access_token"]


def _insert_readiness_run(
    connection, trip_id: str, snapshot, suffix: str, *,
    evidence_valid_until: str = "2026-12-01T00:00:00+00:00",
    target_label: str | None = None,
) -> str:
    run_id = f"readiness-{suffix}"
    action_id = f"action-{suffix}"
    now = "2026-10-20T10:00:00+00:00"
    connection.execute(
        """INSERT INTO readiness_runs(
               id,trip_id,trip_version_id,trip_version_no,plan_hash,
               producer_versions_json,config_snapshot,status,idempotency_key_hash,
               request_hash,created_at,updated_at,started_at,finished_at,error_message
           ) VALUES(?,?,?,?,?,? ,?,'ready',?,?,?,?,?,?,?)""",
        (
            run_id,
            trip_id,
            snapshot.version_id,
            snapshot.version_no,
            snapshot.plan_hash,
            json.dumps({"internal_version": "DO_NOT_EXPORT_READINESS_VERSION"}),
            json.dumps({"private_config": "DO_NOT_EXPORT_READINESS_CONFIG"}),
            f"idempotency-{suffix}",
            f"request-hash-{suffix}",
            now,
            now,
            now,
            now,
            "DO_NOT_EXPORT_READINESS_ERROR",
        ),
    )
    connection.execute(
        """INSERT INTO readiness_actions(
               id,readiness_run_id,action_key,origin,domain,action_type,target_kind,
               target_pointer,target_label,target_hash,title,description,severity,
               official_open_at,official_deadline,suggested_check_at,deadline_kind,
               trusted_url,materials_json,source_rule,source_rule_version,created_at
           ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            action_id,
            run_id,
            f"action-key-{suffix}",
            "system",
            "ticket",
            "ticket_purchase",
            "attraction",
            "/days/0/attractions/0",
            target_label or f"景点 {suffix}",
            f"DO_NOT_EXPORT_TARGET_HASH_{suffix}",
            f"准备事项 {suffix}",
            "提前准备有效证件",
            "important",
            None,
            "2026-11-01T00:00:00+08:00",
            None,
            "official",
            "https://official.example/prepare?token=DO_NOT_EXPORT_READINESS_QUERY",
            json.dumps(["身份证件"]),
            f"DO_NOT_EXPORT_RULE_{suffix}",
            "internal-rule-version",
            now,
        ),
    )
    connection.execute(
        """INSERT INTO readiness_action_evidence(
               id,action_id,source_kind,source_ref,authority,title,excerpt,
               fact_snapshot_json,captured_at,valid_until,content_hash,created_at
           ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            f"readiness-evidence-{suffix}",
            action_id,
            "official_page",
            f"DO_NOT_EXPORT_READINESS_SOURCE_{suffix}",
            "official",
            f"官方指南 {suffix}",
            f"Evidence excerpt {suffix}",
            json.dumps({"private_fact": "DO_NOT_EXPORT_READINESS_FACT"}),
            now,
            evidence_valid_until,
            "DO_NOT_EXPORT_READINESS_CONTENT_HASH",
            now,
        ),
    )
    connection.execute(
        """INSERT INTO readiness_action_events(
               id,action_id,event_type,note,idempotency_key_hash,request_hash,created_at
           ) VALUES(?,?, 'complete', ?,?,?,?)""",
        (
            f"readiness-event-{suffix}",
            action_id,
            "DO_NOT_EXPORT_EVENT_NOTE",
            "DO_NOT_EXPORT_EVENT_IDEMPOTENCY",
            "DO_NOT_EXPORT_EVENT_REQUEST_HASH",
            now,
        ),
    )
    connection.execute(
        """INSERT INTO readiness_action_overrides(
               id,action_id,patch_json,idempotency_key_hash,request_hash,created_at
           ) VALUES(?,?,?,?,?,?)""",
        (
            f"readiness-override-{suffix}",
            action_id,
            json.dumps(
                {
                    "display_title": f"调整后的事项 {suffix}",
                    "user_note": "带好身份证",
                    "user_due_at": "2026-10-30T09:00:00+08:00",
                    "extra_materials": ["订单号"],
                    "private_internal_field": "DO_NOT_EXPORT_OVERRIDE_FIELD",
                },
                ensure_ascii=False,
            ),
            "DO_NOT_EXPORT_OVERRIDE_IDEMPOTENCY",
            "DO_NOT_EXPORT_OVERRIDE_REQUEST_HASH",
            now,
        ),
    )
    connection.execute(
        """INSERT INTO readiness_producer_issues(
               id,readiness_run_id,producer,target_pointer,code,details_json,created_at
           ) VALUES(?,?,?,?,?,?,?)""",
        (
            f"readiness-issue-{suffix}",
            run_id,
            "ticket",
            "/days/0/attractions/0",
            "provider_error",
            json.dumps({"provider_response": "DO_NOT_EXPORT_PROVIDER_ISSUE"}),
            now,
        ),
    )
    return run_id


def _insert_readiness_action_variant(
    connection,
    run_id: str,
    suffix: str,
    *,
    target_index: int,
    action_type: str,
    valid_until: str,
    event_type: str | None,
    display_title: str,
    user_note: str,
) -> str:
    action_id = f"action-{suffix}"
    created_at = "2026-10-20T10:00:00+00:00"
    connection.execute(
        """INSERT INTO readiness_actions(
               id,readiness_run_id,action_key,origin,domain,action_type,target_kind,
               target_pointer,target_label,target_hash,title,description,severity,
               official_open_at,official_deadline,suggested_check_at,deadline_kind,
               trusted_url,materials_json,source_rule,source_rule_version,created_at
           ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            action_id, run_id, f"action-key-{suffix}", "system", "ticket", action_type,
            "attraction", f"/days/0/attractions/{target_index}", f"景点 {suffix}",
            f"hash-{suffix}", f"原始标题 {suffix}", "请根据当前官方信息处理。",
            "blocking", "2026-10-25T02:00:00+00:00", "2026-11-01T00:00:00+08:00",
            None, "official", f"https://official.example/prepare?scenicId={target_index}&date=2026-11-01",
            json.dumps(["身份证件"], ensure_ascii=False), "ticket_item", "1", created_at,
        ),
    )
    connection.execute(
        """INSERT INTO readiness_action_evidence(
               id,action_id,source_kind,source_ref,authority,title,excerpt,
               fact_snapshot_json,captured_at,valid_until,content_hash,created_at
           ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            f"evidence-{suffix}", action_id, "official_page", f"source-{suffix}",
            "official", f"官方说明 {suffix}", "过期的官方票务说明。", "{}",
            created_at, valid_until, f"content-{suffix}", created_at,
        ),
    )
    if event_type:
        connection.execute(
            """INSERT INTO readiness_action_events(
                   id,action_id,event_type,note,idempotency_key_hash,request_hash,created_at
               ) VALUES(?,?,?,?,?,?,?)""",
            (
                f"event-{suffix}", action_id, event_type, "用户保留的历史操作。",
                f"idem-{suffix}", f"request-{suffix}", created_at,
            ),
        )
    connection.execute(
        """INSERT INTO readiness_action_overrides(
               id,action_id,patch_json,idempotency_key_hash,request_hash,created_at
           ) VALUES(?,?,?,?,?,?)""",
        (
            f"override-{suffix}", action_id,
            json.dumps(
                {
                    "display_title": display_title,
                    "user_note": user_note,
                    "user_due_at": "2026-10-31T12:00:00+08:00",
                    "extra_materials": ["用户补充材料"],
                },
                ensure_ascii=False,
            ),
            f"override-idem-{suffix}", f"override-request-{suffix}", created_at,
        ),
    )
    return action_id


def _insert_ticket_run(
    connection, trip_id: str, snapshot, suffix: str, *,
    valid_until: str = "2026-12-01T00:00:00+00:00",
) -> str:
    run_id = f"ticket-{suffix}"
    now = "2026-10-20T10:00:00+00:00"
    connection.execute(
        """INSERT INTO ticket_runs(
               id,trip_id,trip_version_id,trip_version_no,plan_hash,audit_run_id,
               config_snapshot,provider_budget_json,extractor_version,rules_version,
               status,idempotency_key_hash,request_hash,created_at,updated_at,
               started_at,finished_at,error_message
           ) VALUES(?,?,?,?,?,NULL,?,?,?,?,'ready',?,?,?,?,?,?,?)""",
        (
            run_id,
            trip_id,
            snapshot.version_id,
            snapshot.version_no,
            snapshot.plan_hash,
            json.dumps({"private_config": "DO_NOT_EXPORT_TICKET_CONFIG"}),
            json.dumps({"provider_budget": "DO_NOT_EXPORT_TICKET_BUDGET"}),
            "internal-extractor-version",
            "internal-rules-version",
            f"ticket-idempotency-{suffix}",
            f"ticket-request-hash-{suffix}",
            now,
            now,
            now,
            now,
            "DO_NOT_EXPORT_TICKET_ERROR",
        ),
    )
    for item_version, label, price in ((1, "旧票务版本", "旧价格"), (2, f"票务事项 {suffix}", "120元")):
        item_id = f"ticket-item-{suffix}-{item_version}"
        connection.execute(
            """INSERT INTO ticket_items(
                   id,run_id,target_pointer,target_label,target_hash,visit_date,
                   requirement,real_name_status,release_rule_json,official_open_at,
                   official_deadline,suggested_check_at,official_url,materials_json,
                   ticket_price_text,rule_text,status,checked_at,valid_until,item_version
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                item_id,
                run_id,
                "/days/0/attractions/0",
                label,
                "DO_NOT_EXPORT_TICKET_TARGET_HASH",
                "2026-11-01",
                "paid_ticket",
                "required",
                json.dumps(
                    {
                        "kind": "rolling_advance_days",
                        "fixed_datetime": None,
                        "advance_days": 30,
                        "daily_time": "10:00",
                        "timezone": "Asia/Shanghai",
                    }
                ),
                "2026-10-02T10:00:00+08:00",
                "2026-11-01T10:00:00+08:00",
                "2026-10-25T00:00:00+08:00",
                "https://official.example/ticket?token=DO_NOT_EXPORT_TICKET_QUERY",
                json.dumps(["身份证件"]),
                price,
                "提前预约",
                "confirmed",
                now,
                valid_until,
                item_version,
            ),
        )
        connection.execute(
            """INSERT INTO ticket_evidence(
                   id,item_id,source_kind,authority,source_ref,source_url,title,excerpt,
                   fact_json,captured_at,valid_until,content_hash,is_stale
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                f"ticket-evidence-{suffix}-{item_version}",
                item_id,
                "official",
                "official",
                f"DO_NOT_EXPORT_TICKET_SOURCE_{item_version}",
                "https://official.example/source?key=DO_NOT_EXPORT_EVIDENCE_QUERY",
                f"票务官方说明 {item_version}",
                f"Ticket excerpt {item_version}",
                json.dumps({"provider_response": "DO_NOT_EXPORT_TICKET_FACT"}),
                now,
                valid_until,
                "DO_NOT_EXPORT_TICKET_CONTENT_HASH",
                0,
            ),
        )
    connection.execute(
        """INSERT INTO ticket_source_attempts(
               id,run_id,provider,purpose,target_pointer,status,attempt_no,
               error_code,error_message,started_at,finished_at
           ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (
            f"ticket-attempt-{suffix}",
            run_id,
            "DO_NOT_EXPORT_PROVIDER_NAME",
            "DO_NOT_EXPORT_PROVIDER_PURPOSE",
            "/days/0/attractions/0",
            "failed",
            1,
            "provider_error",
            "DO_NOT_EXPORT_PROVIDER_ATTEMPT_ERROR",
            now,
            now,
        ),
    )
    connection.execute(
        """INSERT INTO ticket_rule_candidates(
               id,item_id,source_kind,candidate_json,evidence_spans_json,status,created_at
           ) VALUES(?,?,?,?,?,'accepted',?)""",
        (
            f"ticket-candidate-{suffix}",
            f"ticket-item-{suffix}-2",
            "official",
            json.dumps({"private_candidate": "DO_NOT_EXPORT_TICKET_CANDIDATE"}),
            json.dumps({"private_span": "DO_NOT_EXPORT_TICKET_SPAN"}),
            now,
        ),
    )
    connection.execute(
        """INSERT INTO ticket_review_issues(
               id,run_id,item_id,target_pointer,kind,status,details_json,created_at
           ) VALUES(?,?,?,?,'identity','open',?,?)""",
        (
            f"ticket-issue-{suffix}",
            run_id,
            f"ticket-item-{suffix}-2",
            "/days/0/attractions/0",
            json.dumps({"provider_detail": "DO_NOT_EXPORT_TICKET_ISSUE"}),
            now,
        ),
    )
    return run_id


def _create_trip(client: TestClient, plan: TripPlan):
    database = client.app.state.database
    trip_id = TripRepository(database).save(plan)
    return trip_id, TripRepository(database).get_current_snapshot(trip_id)


def test_mobile_trip_listing_is_bearer_only_paginated_and_no_store(tmp_path: Path) -> None:
    with _make_client(tmp_path) as client:
        server_id, token = _connect(client)
        database = client.app.state.database
        trips = [
            TripRepository(database).save(_plan(f"城市{i}"))
            for i in range(3)
        ]
        unauthenticated = client.get("/api/mobile/trips?offset=0&limit=2")
        assert unauthenticated.status_code == 401
        assert unauthenticated.headers["cache-control"] == "no-store"

        first = client.get(
            "/api/mobile/trips?offset=0&limit=2",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert first.status_code == 200
        assert first.headers["cache-control"] == "no-store"
        body = first.json()
        assert set(body) == {"server_id", "items", "total", "offset", "limit"}
        assert body["server_id"] == server_id
        assert body["total"] == 3 and body["offset"] == 0 and body["limit"] == 2
        assert len(body["items"]) == 2
        assert set(body["items"][0]) == {
            "trip_id", "trip_version_id", "version_no", "plan_hash",
            "city", "start_date", "end_date", "updated_at",
        }
        for first, second in zip(body["items"], body["items"][1:]):
            assert first["updated_at"] >= second["updated_at"]
            if first["updated_at"] == second["updated_at"]:
                assert first["trip_id"] < second["trip_id"]
        second = client.get(
            "/api/mobile/trips?offset=2&limit=2",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert second.status_code == 200
        assert len(second.json()["items"]) == 1
        assert not ({item["trip_id"] for item in body["items"]} & {
            item["trip_id"] for item in second.json()["items"]
        })
        invalid = client.get(
            "/api/mobile/trips?offset=-1&limit=2",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert invalid.status_code == 422
        assert invalid.headers["cache-control"] == "no-store"


def _freeze_snapshot_clock(monkeypatch):
    # The fixture's unexpired ticket price is only public before its December 2026 expiry.
    class FrozenDateTime(datetime):
        current = datetime.fromisoformat("2026-10-21T00:00:00+00:00")

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz) if tz is not None else cls.current.replace(tzinfo=None)

    monkeypatch.setattr(mobile_snapshot_reader_module, "datetime", FrozenDateTime)
    return FrozenDateTime


def test_snapshot_exports_exact_version_whitelist_and_separate_hashes(tmp_path: Path, monkeypatch) -> None:
    _freeze_snapshot_clock(monkeypatch)
    with _make_client(tmp_path) as client:
        server_id, token = _connect(client)
        database = client.app.state.database
        client.app.state.settings.readiness_enabled = True
        client.app.state.settings.ticket_enabled = True
        trip_id, first = _create_trip(client, _plan("旧版本城市", internal_meal_marker=True))
        second_plan = _plan("新版本城市")
        second = TripRepository(database).create_finalized_child_version(
            trip_id,
            expected_version_id=first.version_id,
            expected_plan_hash=first.plan_hash,
            plan=second_plan,
            job_id=None,
        )
        with database.transaction() as connection:
            _insert_readiness_run(connection, trip_id, first, "old")
            _insert_readiness_run(connection, trip_id, second, "new")
            _insert_ticket_run(connection, trip_id, first, "old")
            _insert_ticket_run(connection, trip_id, second, "new")
            # A result tied to the right version but wrong raw plan hash must never attach.
            bad_hash = "f" * 64
            connection.execute(
                """INSERT INTO readiness_runs(
                       id,trip_id,trip_version_id,trip_version_no,plan_hash,
                       producer_versions_json,config_snapshot,status,idempotency_key_hash,
                       request_hash,created_at,updated_at
                   ) VALUES(?,?,?,?,?,? ,?,'ready',?,?,?,?)""",
                (
                    "mismatched-readiness",
                    trip_id,
                    first.version_id,
                    first.version_no,
                    bad_hash,
                    "{}",
                    "{}",
                    "mismatched-idem",
                    "mismatched-request",
                    "2026-10-21T10:00:00+00:00",
                    "2026-10-21T10:00:00+00:00",
                ),
            )

        with closing(database.connect()) as connection:
            before_jobs = connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        wrong_trip = str(uuid4())
        not_found = client.get(
            f"/api/mobile/trips/{wrong_trip}/versions/{first.version_id}/snapshot",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert not_found.status_code == 404
        assert not_found.json()["detail"]["error_code"] == "mobile_snapshot_not_found"
        assert not_found.headers["cache-control"] == "no-store"

        response = client.get(
            f"/api/mobile/trips/{trip_id}/versions/{first.version_id}/snapshot",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        wire = response.json()
        assert set(wire) == {"schema_version", "payload_json", "payload_sha256"}
        assert wire["schema_version"] == 1
        assert wire["payload_sha256"] == hashlib.sha256(
            wire["payload_json"].encode("utf-8")
        ).hexdigest()
        payload = json.loads(wire["payload_json"])
        assert set(payload) == {
            "schema_version", "server_id", "trip_id", "trip_version_id",
            "version_no", "plan_hash", "trip_created_at", "exported_at",
            "plan", "hotel_selection", "readiness", "tickets",
        }
        assert payload["schema_version"] == 1
        assert payload["server_id"] == server_id
        assert payload["trip_id"] == trip_id
        assert payload["trip_version_id"] == first.version_id
        assert payload["plan"]["city"] == "旧版本城市"
        assert payload["plan_hash"] == first.plan_hash
        assert payload["plan_hash"] != wire["payload_sha256"]
        assert "跨餐次复用" not in wire["payload_json"]
        assert payload["readiness"]["state"] == "stale"
        assert payload["readiness"]["items"][0]["id"] == "action-old"
        assert payload["readiness"]["items"][0]["progress"] == "stale"
        assert payload["readiness"]["items"][0]["title"] == "调整后的事项 old"
        assert payload["readiness"]["items"][0]["user_note"] == "带好身份证"
        assert set(payload["readiness"]) == {
            "state", "run_id", "trip_version_id", "plan_hash", "captured_at", "items"
        }
        assert set(payload["readiness"]["items"][0]) == {
            "id", "title", "description", "target_label", "domain", "action_type",
            "severity", "progress", "official_open_at", "official_deadline",
            "suggested_check_at", "deadline_kind", "trusted_url", "materials",
            "user_note", "user_due_at", "evidence",
        }
        assert set(payload["readiness"]["items"][0]["evidence"][0]) == {
            "title", "excerpt", "authority", "captured_at", "valid_until"
        }
        assert payload["tickets"]["state"] == "stale"
        assert [item["target_label"] for item in payload["tickets"]["items"]] == ["票务事项 old"]
        assert payload["tickets"]["items"][0]["ticket_price_text"] == "120元"
        assert set(payload["tickets"]["items"][0]) == {
            "id", "target_label", "visit_date", "requirement", "real_name_status",
            "release_rule", "official_open_at", "official_deadline", "suggested_check_at",
            "official_url", "materials", "ticket_price_text", "rule_text", "status",
            "checked_at", "valid_until", "evidence",
        }
        assert set(payload["tickets"]["items"][0]["evidence"][0]) == {
            "title", "excerpt", "authority", "source_url", "captured_at", "valid_until", "is_stale"
        }
        assert payload["tickets"]["items"][0]["official_url"] == "https://official.example/ticket"
        assert payload["tickets"]["items"][0]["evidence"][0]["source_url"] == "https://official.example/source"

        for forbidden in (
            "DO_NOT_EXPORT", "DO_NOT_EXPORT_PROVIDER", "DO_NOT_EXPORT_TICKET",
            "DO_NOT_EXPORT_READINESS", "DO_NOT_EXPORT_EVENT", "DO_NOT_EXPORT_OVERRIDE",
            "private_internal_field", "provider_budget", "idempotency_key_hash",
            "ticket_source_attempts", "producer_issues", "request_hash",
        ):
            assert forbidden not in wire["payload_json"]
        assert "票务事项 new" not in wire["payload_json"]
        assert "准备事项 new" not in wire["payload_json"]

        current_response = client.get(
            f"/api/mobile/trips/{trip_id}/versions/{second.version_id}/snapshot",
            headers={"Authorization": f"Bearer {token}"},
        )
        current_payload = json.loads(current_response.json()["payload_json"])
        assert current_payload["readiness"]["state"] == "ready"
        assert current_payload["readiness"]["items"][0]["progress"] == "completed"
        assert current_payload["tickets"]["state"] == "ready"
        assert current_payload["plan"]["city"] == "新版本城市"

        with closing(database.connect()) as connection:
            after_jobs = connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        assert after_jobs == before_jobs


def test_mobile_snapshot_api_reprojects_expired_ticket_and_readiness_across_ttl(
    tmp_path: Path, monkeypatch,
) -> None:
    monkeypatch.setattr("app.workers.job_worker.JobWorker.start", lambda self: None)
    with _make_client(
        tmp_path, ticket_enabled=True, readiness_enabled=True, job_worker_enabled=True,
    ) as client:
        _server_id, token = _connect(client)
        plan = TripPlan.model_validate({
            "city": "北京",
            "start_date": "2026-11-01",
            "end_date": "2026-11-01",
            "overall_suggestions": "按官方信息确认预约规则。",
            "days": [{
                "date": "2026-11-01", "day_index": 0, "description": "游览北京",
                "transportation": "公共交通", "accommodation": "北京",
                "attractions": [
                    {
                        "name": name, "address": "北京",
                        "location": {"longitude": 116.4, "latitude": 39.9},
                        "visit_duration": 90, "description": f"参观{name}",
                    }
                    for name in ("故宫", "颐和园", "天坛")
                ],
            }],
        })
        database = client.app.state.database
        trips = TripRepository(database)
        trip_id = trips.save(plan)
        snapshot = trips.get_current_snapshot(trip_id)
        assert snapshot is not None
        expiry = "2026-10-24T00:00:00+00:00"
        with database.transaction() as connection:
            _insert_readiness_run(
                connection, trip_id, snapshot, "expired-ticket",
                evidence_valid_until=expiry, target_label="故宫",
            )
            _insert_readiness_action_variant(
                connection, "readiness-expired-ticket", "dismissed-expired",
                target_index=1, action_type="reservation", valid_until=expiry,
                event_type="dismiss", display_title="已调整的已取消事项",
                user_note="保留已取消状态",
            )
            _insert_readiness_action_variant(
                connection, "readiness-expired-ticket", "pending-expired",
                target_index=2, action_type="ticket_purchase", valid_until=expiry,
                event_type=None, display_title="我的待核查事项",
                user_note="继续留意官方通知",
            )
            _insert_ticket_run(connection, trip_id, snapshot, "expiry", valid_until=expiry)

        FrozenDateTime = _freeze_snapshot_clock(monkeypatch)
        snapshot_url = f"/api/mobile/trips/{trip_id}/versions/{snapshot.version_id}/snapshot"
        auth_headers = {"Authorization": f"Bearer {token}"}

        def export_payload():
            response = client.get(snapshot_url, headers=auth_headers)
            assert response.status_code == 200, response.text
            assert response.headers["cache-control"] == "no-store"
            wire = response.json()
            assert set(wire) == {"schema_version", "payload_json", "payload_sha256"}
            assert wire["payload_sha256"] == hashlib.sha256(
                wire["payload_json"].encode("utf-8")
            ).hexdigest()
            return wire, json.loads(wire["payload_json"])

        def assert_same_instant(actual: str, expected: str) -> None:
            assert datetime.fromisoformat(actual.replace("Z", "+00:00")) == datetime.fromisoformat(expected)

        watched_tables = (
            "ticket_runs", "ticket_items", "ticket_evidence", "ticket_source_attempts",
            "ticket_rule_candidates", "ticket_review_issues", "readiness_runs",
            "readiness_actions", "readiness_action_evidence", "readiness_producer_issues",
            "readiness_action_events", "readiness_action_overrides", "jobs",
        )

        def persisted_rows():
            with closing(database.connect()) as connection:
                return {
                    table: [tuple(row) for row in connection.execute(f"SELECT * FROM {table} ORDER BY rowid")]
                    for table in watched_tables
                }

        before_db = persisted_rows()
        before_wire, before_payload = export_payload()
        FrozenDateTime.current = datetime.fromisoformat("2026-10-28T00:00:00+00:00")
        after_wire, after_payload = export_payload()
        after_db = persisted_rows()

        assert before_payload["trip_version_id"] == after_payload["trip_version_id"] == snapshot.version_id
        assert before_payload["exported_at"] != after_payload["exported_at"]
        assert before_payload["schema_version"] == after_payload["schema_version"] == 1
        assert set(before_payload) == set(after_payload) == {
            "schema_version", "server_id", "trip_id", "trip_version_id", "version_no",
            "plan_hash", "trip_created_at", "exported_at", "plan", "hotel_selection",
            "readiness", "tickets",
        }

        before_actions = {item["id"]: item for item in before_payload["readiness"]["items"]}
        after_actions = {item["id"]: item for item in after_payload["readiness"]["items"]}
        completed = after_actions["action-expired-ticket"]
        assert before_actions["action-expired-ticket"]["progress"] == completed["progress"] == "completed"
        assert before_actions["action-expired-ticket"]["title"] == completed["title"] == "调整后的事项 expired-ticket"
        assert before_actions["action-expired-ticket"]["official_deadline"] == "2026-11-01T00:00:00+08:00"
        assert before_actions["action-expired-ticket"]["trusted_url"] == "https://official.example/prepare"
        assert completed["official_open_at"] is None and completed["official_deadline"] is None
        assert completed["trusted_url"] is None and "已过期" in completed["description"]
        assert completed["user_note"] == "带好身份证"
        assert_same_instant(completed["evidence"][0]["valid_until"], expiry)

        dismissed = after_actions["action-dismissed-expired"]
        assert dismissed["progress"] == "dismissed" and dismissed["action_type"] == "reservation"
        assert dismissed["title"] == "已调整的已取消事项"
        assert dismissed["user_note"] == "保留已取消状态"
        assert dismissed["official_deadline"] is None and dismissed["trusted_url"] is None

        pending = after_actions["action-pending-expired"]
        assert pending["progress"] == "pending" and pending["action_type"] == "requirement_check"
        assert pending["severity"] == "important" and pending["title"] == "我的待核查事项"
        assert pending["user_note"] == "继续留意官方通知"
        assert pending["user_due_at"] == "2026-10-31T12:00:00+08:00"
        assert pending["official_deadline"] is None and pending["trusted_url"] is None

        before_ticket = before_payload["tickets"]["items"][0]
        after_ticket = after_payload["tickets"]["items"][0]
        assert before_ticket["status"] == "confirmed" and before_ticket["requirement"] == "paid_ticket"
        assert before_ticket["official_deadline"] == "2026-11-01T10:00:00+08:00"
        assert before_ticket["official_url"] == "https://official.example/ticket"
        assert after_ticket["status"] == "unknown" and after_ticket["requirement"] == "unknown"
        assert after_ticket["real_name_status"] == "unknown"
        assert after_ticket["release_rule"]["kind"] == "unknown"
        assert after_ticket["release_rule"]["fixed_datetime"] is None
        assert after_ticket["official_open_at"] is None and after_ticket["official_deadline"] is None
        assert_same_instant(after_ticket["suggested_check_at"], "2026-10-28T00:00:00+00:00")
        assert after_ticket["official_url"] is None
        assert after_ticket["materials"] == []
        assert after_ticket["ticket_price_text"] is None and after_ticket["rule_text"] is None
        assert_same_instant(after_ticket["valid_until"], expiry)
        assert_same_instant(after_ticket["evidence"][0]["valid_until"], expiry)

        readiness_item_keys = {
            "id", "title", "description", "target_label", "domain", "action_type",
            "severity", "progress", "official_open_at", "official_deadline",
            "suggested_check_at", "deadline_kind", "trusted_url", "materials",
            "user_note", "user_due_at", "evidence",
        }
        ticket_item_keys = {
            "id", "target_label", "visit_date", "requirement", "real_name_status",
            "release_rule", "official_open_at", "official_deadline", "suggested_check_at",
            "official_url", "materials", "ticket_price_text", "rule_text", "status",
            "checked_at", "valid_until", "evidence",
        }
        assert all(set(item) == readiness_item_keys for item in before_actions.values())
        assert all(set(item) == readiness_item_keys for item in after_actions.values())
        assert all(set(item) == ticket_item_keys for item in before_payload["tickets"]["items"])
        assert all(set(item) == ticket_item_keys for item in after_payload["tickets"]["items"])

        with closing(database.connect()) as connection:
            raw = connection.execute(
                "SELECT official_deadline,trusted_url FROM readiness_actions WHERE id='action-expired-ticket'",
            ).fetchone()
            token_query = connection.execute(
                "SELECT trusted_url FROM readiness_actions WHERE id='action-expired-ticket'",
            ).fetchone()["trusted_url"]
            events = connection.execute(
                "SELECT event_type FROM readiness_action_events WHERE action_id='action-expired-ticket'",
            ).fetchall()
            overrides = connection.execute(
                "SELECT patch_json FROM readiness_action_overrides WHERE action_id='action-expired-ticket'",
            ).fetchall()
        assert tuple(raw) == (
            "2026-11-01T00:00:00+08:00",
            "https://official.example/prepare?token=DO_NOT_EXPORT_READINESS_QUERY",
        )
        assert token_query.endswith("?token=DO_NOT_EXPORT_READINESS_QUERY")
        assert [event["event_type"] for event in events] == ["complete"]
        assert json.loads(overrides[0]["patch_json"])["user_note"] == "带好身份证"
        assert before_db == after_db


def test_snapshot_disabled_and_absent_sections_are_explicit(tmp_path: Path) -> None:
    with _make_client(tmp_path) as client:
        _, token = _connect(client)
        trip_id, snapshot = _create_trip(client, _plan("清单为空"))
        response = client.get(
            f"/api/mobile/trips/{trip_id}/versions/{snapshot.version_id}/snapshot",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 200
        payload = json.loads(response.json()["payload_json"])
        assert payload["readiness"] == {
            "state": "disabled", "run_id": None, "trip_version_id": None,
            "plan_hash": None, "captured_at": None, "items": [],
        }
        assert payload["tickets"]["state"] == "disabled"

        client.app.state.settings.readiness_enabled = True
        client.app.state.settings.ticket_enabled = True
        absent = client.get(
            f"/api/mobile/trips/{trip_id}/versions/{snapshot.version_id}/snapshot",
            headers={"Authorization": f"Bearer {token}"},
        )
        absent_payload = json.loads(absent.json()["payload_json"])
        assert absent_payload["readiness"]["state"] == "absent"
        assert absent_payload["readiness"]["items"] == []
        assert absent_payload["tickets"]["state"] == "absent"


def test_m1_endpoints_reject_disabled_web_cookie_expired_and_revoked_sessions(
    tmp_path: Path,
) -> None:
    with _make_client(tmp_path / "disabled", mobile_enabled=False) as disabled_client:
        mobile_error = disabled_client.get("/api/mobile/trips")
        assert mobile_error.status_code == 503
        assert mobile_error.json()["detail"]["error_code"] == "mobile_disabled"
        assert mobile_error.headers["cache-control"] == "no-store"
        disabled_snapshot = disabled_client.get(
            f"/api/mobile/trips/{uuid4()}/versions/{uuid4()}/snapshot"
        )
        assert disabled_snapshot.status_code == 503
        assert disabled_snapshot.json()["detail"]["error_code"] == "mobile_disabled"

    with _make_client(tmp_path / "enabled") as client:
        database = client.app.state.database
        trip_id, snapshot = _create_trip(client, _plan("认证矩阵"))
        snapshot_url = (
            f"/api/mobile/trips/{trip_id}/versions/{snapshot.version_id}/snapshot"
        )
        assert client.post("/api/auth/login", json={"password": "shared-password"}).status_code == 200
        web_cookie_only = client.get("/api/mobile/trips")
        assert web_cookie_only.status_code == 401
        assert web_cookie_only.json()["detail"]["error_code"] == "mobile_session_invalid"
        web_cookie_snapshot = client.get(snapshot_url)
        assert web_cookie_snapshot.status_code == 401
        assert web_cookie_snapshot.json()["detail"]["error_code"] == "mobile_session_invalid"

        from app.api.routes.mobile import hash_mobile_token

        expired_token = _connect(client)[1]
        with database.transaction() as connection:
            connection.execute(
                "UPDATE sessions SET expires_at=? WHERE token_hash=?",
                (
                    "2000-01-01T00:00:00+00:00",
                    client.app.state.session_repository.storage_hash(hash_mobile_token(expired_token)),
                ),
            )
        for response in (
            client.get("/api/mobile/trips", headers={"Authorization": f"Bearer {expired_token}"}),
            client.get(snapshot_url, headers={"Authorization": f"Bearer {expired_token}"}),
        ):
            assert response.status_code == 401
            assert response.json()["detail"]["error_code"] == "mobile_session_invalid"

        revoked_token = _connect(client)[1]
        disconnected = client.post(
            "/api/mobile/disconnect", headers={"Authorization": f"Bearer {revoked_token}"}
        )
        assert disconnected.status_code == 200
        for response in (
            client.get("/api/mobile/trips", headers={"Authorization": f"Bearer {revoked_token}"}),
            client.get(snapshot_url, headers={"Authorization": f"Bearer {revoked_token}"}),
        ):
            assert response.status_code == 401
            assert response.json()["detail"]["error_code"] == "mobile_session_invalid"


def test_snapshot_uses_the_selected_hotel_provenance_projection(tmp_path: Path) -> None:
    from test_hotel_thin_flow import _finalizable_flow
    from app.models.schemas import Hotel, Location, Meal

    with _make_client(tmp_path) as client:
        _, bearer = _connect(client)
        database, service, session_id, shortlist_id, digest, selection_token = _finalizable_flow(
            tmp_path, suffix="mobile"
        )
        with closing(database.connect()) as connection:
            trip_id = connection.execute(
                "SELECT trip_id FROM hotel_search_sessions WHERE id=?", (session_id,)
            ).fetchone()[0]
        original = service.trips.get_current_snapshot(trip_id)
        selected = service.select_final_hotel(
            session_id,
            selection_token=selection_token,
            expected_shortlist_id=shortlist_id,
            expected_digest=digest,
            idempotency_key="mobile-selected-hotel",
        )
        with database.transaction() as connection:
            connection.execute(
                "UPDATE hotel_properties SET longitude=106.55,latitude=29.55 WHERE id=(SELECT property_id FROM hotel_list_candidates WHERE id=?)",
                (selection_token,),
            )
            property_row = connection.execute(
                "SELECT p.* FROM hotel_properties p JOIN hotel_list_candidates c ON c.property_id=p.id WHERE c.id=?",
                (selection_token,),
            ).fetchone()
            hotel = Hotel(
                name=property_row["canonical_name"],
                location=Location(longitude=106.55, latitude=29.55),
            )
            final_plan = original.plan.model_copy(
                update={
                    "days": [day.model_copy(update={"hotel": hotel}) for day in original.plan.days]
                }
            )
            final = service.trips.create_finalized_child_version_in_connection(
                connection,
                trip_id,
                expected_version_id=original.version_id,
                expected_plan_hash=original.plan_hash,
                plan=final_plan,
                job_id=None,
            )
            connection.execute(
                "UPDATE hotel_shortlist_confirmations SET result_trip_version_id=?,finalization_status='succeeded' WHERE id=?",
                (final.version_id, selected["confirmation_id"]),
            )
            connection.execute(
                "UPDATE jobs SET status='succeeded' WHERE target_kind='hotel_itinerary_finalize' AND target_id=?",
                (selected["job_id"],),
            )

        response = client.get(
            f"/api/mobile/trips/{trip_id}/versions/{final.version_id}/snapshot",
            headers={"Authorization": f"Bearer {bearer}"},
        )
        assert response.status_code == 200, response.text
        payload = json.loads(response.json()["payload_json"])
        assert payload["hotel_selection"] == {
            "status": "user_selected",
            "name": "测试酒店",
            "property_id": property_row["id"],
            "source_version_id": final.version_id,
        }


def test_snapshot_rejects_wrong_raw_plan_hash_and_payload_over_limit(tmp_path: Path) -> None:
    with _make_client(tmp_path) as client:
        _, token = _connect(client)
        database = client.app.state.database
        trip_id, snapshot = _create_trip(client, _plan("哈希校验"))
        with database.transaction() as connection:
            connection.execute(
                "UPDATE trip_versions SET plan_hash=? WHERE id=?",
                ("0" * 64, snapshot.version_id),
            )
        invalid = client.get(
            f"/api/mobile/trips/{trip_id}/versions/{snapshot.version_id}/snapshot",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert invalid.status_code == 500
        assert invalid.json()["detail"]["error_code"] == "mobile_snapshot_invalid"
        assert invalid.headers["cache-control"] == "no-store"

        with database.transaction() as connection:
            malformed = "{"
            connection.execute(
                "UPDATE trip_versions SET plan_json=?,plan_hash=? WHERE id=?",
                (malformed, hashlib.sha256(malformed.encode("utf-8")).hexdigest(), snapshot.version_id),
            )
        malformed_response = client.get(
            f"/api/mobile/trips/{trip_id}/versions/{snapshot.version_id}/snapshot",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert malformed_response.status_code == 500
        assert malformed_response.json()["detail"]["error_code"] == "mobile_snapshot_invalid"

    oversized_dir = tmp_path / "oversized"
    oversized_dir.mkdir()
    with _make_client(oversized_dir) as client:
        _, token = _connect(client)
        trip_id, snapshot = _create_trip(
            client,
            TripPlan(
                city="超长计划",
                start_date="2026-11-01",
                end_date="2026-11-01",
                days=[],
                overall_suggestions="x" * (2 * 1024 * 1024),
            ),
        )
        too_large = client.get(
            f"/api/mobile/trips/{trip_id}/versions/{snapshot.version_id}/snapshot",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert too_large.status_code == 413
        assert too_large.json()["detail"]["error_code"] == "mobile_snapshot_too_large"
        assert too_large.headers["cache-control"] == "no-store"


class _PausingCursor:
    def __init__(self, cursor, sql: str, entered: threading.Event, resume: threading.Event):
        self._cursor = cursor
        self._sql = sql.lower()
        self._entered = entered
        self._resume = resume

    def fetchall(self):
        rows = self._cursor.fetchall()
        if "from readiness_actions" in self._sql:
            self._entered.set()
            if not self._resume.wait(5):
                raise TimeoutError("test reader was not resumed")
        return rows

    def fetchone(self):
        return self._cursor.fetchone()

    def __iter__(self):
        rows = list(self._cursor)
        if "from readiness_actions" in self._sql:
            self._entered.set()
            if not self._resume.wait(5):
                raise TimeoutError("test reader was not resumed")
        return iter(rows)

    def __getattr__(self, name):
        return getattr(self._cursor, name)


class _PausingConnection:
    def __init__(self, connection, entered: threading.Event, resume: threading.Event):
        self._connection = connection
        self._entered = entered
        self._resume = resume

    def execute(self, sql, parameters=()):
        cursor = self._connection.execute(sql, parameters)
        return _PausingCursor(cursor, sql, self._entered, self._resume)

    def rollback(self):
        return self._connection.rollback()

    def close(self):
        return self._connection.close()


class _PausingDatabase:
    def __init__(self, database, entered: threading.Event, resume: threading.Event):
        self._database = database
        self._entered = entered
        self._resume = resume

    def connect(self):
        return _PausingConnection(
            self._database.connect(), self._entered, self._resume
        )


def test_snapshot_uses_one_deferred_read_snapshot_for_actions_and_evidence(
    tmp_path: Path, monkeypatch
) -> None:
    with _make_client(tmp_path) as client:
        _, token = _connect(client)
        client.app.state.settings.readiness_enabled = True
        database = client.app.state.database
        trip_id, snapshot = _create_trip(client, _plan("并发一致性"))
        with database.transaction() as connection:
            _insert_readiness_run(connection, trip_id, snapshot, "concurrent")

        entered = threading.Event()
        resume = threading.Event()
        from app.api.routes import mobile as mobile_routes
        from app.services.mobile_snapshot_reader import MobileSnapshotReader

        monkeypatch.setattr(
            mobile_routes,
            "MobileSnapshotReader",
            lambda _database: MobileSnapshotReader(
                _PausingDatabase(database, entered, resume)
            ),
        )
        executor = ThreadPoolExecutor(max_workers=1)
        future = executor.submit(
            client.get,
            f"/api/mobile/trips/{trip_id}/versions/{snapshot.version_id}/snapshot",
            headers={"Authorization": f"Bearer {token}"},
        )
        try:
            if not entered.wait(5):
                if future.done():
                    early = future.result()
                    raise AssertionError(
                        f"snapshot returned before the gated query: {early.status_code} {early.text}"
                    )
                raise AssertionError("snapshot reader did not reach the action query")
            with database.transaction() as connection:
                connection.execute(
                    """INSERT INTO readiness_action_evidence(
                           id,action_id,source_kind,source_ref,authority,title,excerpt,
                           fact_snapshot_json,captured_at,valid_until,content_hash,created_at
                       ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        "late-evidence",
                        "action-concurrent",
                        "official_page",
                        "late-source",
                        "official",
                        "Late evidence after snapshot started",
                        "must not appear in the in-flight read",
                        "{}",
                        "2026-10-20T10:01:00+00:00",
                        None,
                        "late-hash",
                        "2026-10-20T10:01:00+00:00",
                    ),
                )
            resume.set()
            response = future.result(timeout=5)
        finally:
            resume.set()
            executor.shutdown(wait=True)

        assert response.status_code == 200
        payload = json.loads(response.json()["payload_json"])
        evidence = payload["readiness"]["items"][0]["evidence"]
        assert [item["title"] for item in evidence] == ["官方指南 concurrent"]
        assert "Late evidence after snapshot started" not in response.text
