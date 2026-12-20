from datetime import datetime, timedelta, timezone

import pytest

from app.db import Database
from app.models.jobs import JobStatus, JobTargetKind, JobType
from app.repositories.job_repository import JobRepository


def create_batch(database: Database) -> None:
    with database.transaction() as connection:
        connection.execute("INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) VALUES('trip',NULL,'now','now',1,'重庆','2026-09-01','2026-09-03','{}')")
        connection.execute("INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) VALUES('version','trip',1,1,'hash','重庆','2026-09-01','2026-09-03','{}','now')")
        connection.execute("UPDATE trips SET current_version_id='version' WHERE id='trip'")
        connection.execute("INSERT INTO hotel_search_sessions(id,trip_id,trip_version_id,trip_version_no,plan_hash,status,transportation,context_json,context_hash,config_snapshot,idempotency_key_hash,request_hash,created_at,updated_at) VALUES('session','trip','version',1,'hash','ready','public_transit','{}','ctx','{}','idem','req','now','now')")
        connection.execute("INSERT INTO hotel_list_batches(id,session_id,purpose,source_platform,status,query_context_json,query_context_hash,filter_claims_json,sort_label,content_hash,captured_at,created_at,updated_at) VALUES('batch','session','main','ctrip','received','{}','ctx','{}','智能排序','content','now','now','now')")


@pytest.mark.parametrize("job_type", [JobType.HOTEL_LIST_PROCESS, JobType.HOTEL_LIST_SHORTLIST])
def test_list_jobs_use_shared_queue_and_retry(tmp_path, job_type) -> None:
    database = Database(tmp_path); database.initialize(); create_batch(database)
    queue = JobRepository(database); now = datetime(2026, 8, 20, tzinfo=timezone.utc)
    job_id, created = queue.enqueue(JobTargetKind.HOTEL_LIST_BATCH, "batch", job_type, max_attempts=2, available_at=now)
    assert created
    leased = queue.lease_next("worker", lease_seconds=10, now=now)
    assert leased and leased.id == job_id
    assert queue.fail(job_id, "worker", code="timeout", message="retry", retryable=True, now=now, jitter_seconds=0) == JobStatus.RETRY_WAIT


def test_list_job_cancel_recovery_orphan_and_no_second_queue(tmp_path) -> None:
    database = Database(tmp_path); database.initialize(); create_batch(database)
    queue = JobRepository(database); now = datetime(2026, 8, 20, tzinfo=timezone.utc)
    job_id, _ = queue.enqueue(JobTargetKind.HOTEL_LIST_BATCH, "batch", JobType.HOTEL_LIST_PROCESS, max_attempts=2, available_at=now)
    leased = queue.lease_next("worker", lease_seconds=10, now=now)
    assert leased and leased.id == job_id
    assert queue.recover_expired(now=now + timedelta(seconds=11)) == 1
    assert queue.request_cancel(job_id, now=now + timedelta(seconds=12))
    with pytest.raises(ValueError, match="does not exist"):
        queue.enqueue(JobTargetKind.HOTEL_LIST_BATCH, "missing", JobType.HOTEL_LIST_PROCESS, max_attempts=2)
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='hotel_list_jobs'").fetchone()[0] == 0
