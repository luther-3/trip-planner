from datetime import datetime, timedelta, timezone

import pytest

import app.db as db_module
from app.db import Database
from app.models.jobs import JobStatus, JobTargetKind, JobType
from app.repositories.job_repository import JobRepository
from app.services.job_dispatcher import JobDispatcher


def create_hotel_targets(database: Database, target_id: str = "hotel-target") -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) "
            "VALUES ('trip',NULL,'now','now',1,'杭州','2026-09-01','2026-09-03','{}')"
        )
        connection.execute(
            "INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) "
            "VALUES ('version','trip',1,1,'plan-hash','杭州','2026-09-01','2026-09-03','{}','now')"
        )
        connection.execute("UPDATE trips SET current_version_id='version' WHERE id='trip'")
        connection.execute(
            "INSERT INTO hotel_search_sessions(id,trip_id,trip_version_id,trip_version_no,plan_hash,status,transportation,context_json,context_hash,config_snapshot,idempotency_key_hash,request_hash,created_at,updated_at) "
            "VALUES (?,'trip','version',1,'plan-hash','ready','public_transit','{}','context','{}','session-idem','request','now','now')",
            (target_id,),
        )
        connection.execute(
            "INSERT INTO hotel_imports(id,session_id,purpose,input_type,source_platform,status,original_text,content_hash,captured_at,created_at,updated_at) "
            "VALUES (?,?, 'main','text','manual','received','酒店 500 元','content','now','now','now')",
            (target_id, target_id),
        )
        connection.execute(
            "INSERT INTO hotel_properties(id,city,canonical_name,resolution_status,created_at,updated_at) "
            "VALUES (?,'杭州','某酒店','resolved','now','now')",
            (target_id,),
        )
        connection.execute(
            "INSERT INTO hotel_decision_runs(id,trip_id,trip_version_id,trip_version_no,plan_hash,session_id,input_hash,accepted_area_ids_json,transportation,max_total_price_minor,brand_allowlist_json,config_snapshot,provider_budget_json,status,idempotency_key_hash,request_hash,created_at,updated_at) "
            "VALUES (?,'trip','version',1,'plan-hash',?,'input','[]','public_transit',100000,'[]','{}','{}','queued','run-idem','request','now','now')",
            (target_id, target_id),
        )


@pytest.mark.parametrize(
    ("target_kind", "job_type"),
    [
        (JobTargetKind.HOTEL_IMPORT, JobType.HOTEL_OCR),
        (JobTargetKind.HOTEL_IMPORT, JobType.HOTEL_EXTRACT),
        (JobTargetKind.HOTEL_SEARCH_SESSION, JobType.HOTEL_DISCOVER),
        (JobTargetKind.HOTEL_PROPERTY, JobType.HOTEL_EVIDENCE),
        (JobTargetKind.HOTEL_DECISION_RUN, JobType.HOTEL_DECIDE),
    ],
)
def test_hotel_jobs_use_the_shared_lease_queue(tmp_path, target_kind, job_type) -> None:
    database = Database(tmp_path)
    database.initialize()
    create_hotel_targets(database)
    queue = JobRepository(database)
    now = datetime(2026, 8, 17, tzinfo=timezone.utc)
    job_id, created = queue.enqueue(
        target_kind, "hotel-target", job_type, max_attempts=2, available_at=now
    )
    assert created is True
    leased = queue.lease_next("hotel-worker", lease_seconds=60, now=now)
    assert leased is not None
    assert (leased.id, leased.target_kind, leased.job_type) == (
        job_id,
        target_kind,
        job_type,
    )
    assert queue.fail(
        job_id,
        "hotel-worker",
        code="timeout",
        message="retry",
        retryable=True,
        now=now,
        jitter_seconds=0,
    ) == JobStatus.RETRY_WAIT


def test_hotel_jobs_cancel_and_recover_without_a_second_queue(tmp_path) -> None:
    database = Database(tmp_path)
    database.initialize()
    create_hotel_targets(database)
    queue = JobRepository(database)
    now = datetime(2026, 8, 17, tzinfo=timezone.utc)
    cancelled_id, _ = queue.enqueue(
        JobTargetKind.HOTEL_PROPERTY,
        "hotel-target",
        JobType.HOTEL_EVIDENCE,
        max_attempts=2,
        available_at=now,
    )
    assert queue.request_cancel(cancelled_id, now=now) is True

    leased_id, _ = queue.enqueue(
        JobTargetKind.HOTEL_DECISION_RUN,
        "hotel-target",
        JobType.HOTEL_DECIDE,
        max_attempts=2,
        available_at=now,
    )
    leased = queue.lease_next("worker", lease_seconds=10, now=now)
    assert leased is not None and leased.id == leased_id
    assert queue.recover_expired(now=now + timedelta(seconds=11)) == 1
    recovered = queue.lease_next(
        "replacement", lease_seconds=10, now=now + timedelta(seconds=11)
    )
    assert recovered is not None and recovered.id == leased_id
    with database.connect() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='hotel_jobs'"
        ).fetchone()[0] == 0


def test_enqueue_rejects_orphans_and_cross_domain_type_mismatches(tmp_path) -> None:
    database = Database(tmp_path)
    database.initialize()
    create_hotel_targets(database)
    queue = JobRepository(database)
    with pytest.raises(ValueError, match="does not exist"):
        queue.enqueue(
            JobTargetKind.HOTEL_IMPORT,
            "missing",
            JobType.HOTEL_EXTRACT,
            max_attempts=2,
        )
    with pytest.raises(ValueError, match="invalid"):
        queue.enqueue(
            JobTargetKind.HOTEL_PROPERTY,
            "hotel-target",
            JobType.TRIP_AUDIT,
            max_attempts=2,
        )
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0


def test_migration_six_preserves_every_legacy_job_column(tmp_path, monkeypatch) -> None:
    database = Database(tmp_path)
    all_migrations = db_module.MIGRATIONS
    monkeypatch.setattr(db_module, "MIGRATIONS", all_migrations[:5])
    monkeypatch.setattr(db_module, "LATEST_SCHEMA_VERSION", 5)
    database.initialize()
    rows = [
        ("j1", "knowledge_item", "k1", "knowledge_ocr", "queued"),
        ("j2", "knowledge_item", "k2", "knowledge_extract", "leased"),
        ("j3", "knowledge_item", "k3", "knowledge_purge", "retry_wait"),
        ("j4", "audit_run", "a1", "trip_audit", "failed"),
    ]
    with database.transaction() as connection:
        for job_id, kind, target_id, job_type, status in rows:
            connection.execute(
                "INSERT INTO jobs(id,target_kind,target_id,job_type,status,attempt_count,max_attempts,available_at,lease_owner,lease_expires_at,cancel_requested,error_code,error_message,created_at,updated_at) "
                "VALUES (?,?,?,?,?,1,3,'available','owner','expiry',0,'code','message','created','updated')",
                (job_id, kind, target_id, job_type, status),
            )
    with database.connect() as connection:
        before = [tuple(row) for row in connection.execute("SELECT * FROM jobs ORDER BY id")]
    monkeypatch.setattr(db_module, "MIGRATIONS", all_migrations[:6])
    monkeypatch.setattr(db_module, "LATEST_SCHEMA_VERSION", 6)
    database.initialize()
    with database.connect() as connection:
        after = [tuple(row) for row in connection.execute("SELECT * FROM jobs ORDER BY id")]
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 6
    assert after == before


@pytest.mark.asyncio
async def test_single_dispatcher_accepts_hotel_job_types() -> None:
    seen: list[str] = []

    async def handler(job) -> None:
        seen.append(job.id)

    dispatcher = JobDispatcher({JobType.HOTEL_DECIDE: handler})
    job = type(
        "HotelJob",
        (),
        {"id": "job", "job_type": JobType.HOTEL_DECIDE},
    )()
    await dispatcher.dispatch(job)
    assert seen == ["job"]
