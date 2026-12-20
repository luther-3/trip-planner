from datetime import datetime, timezone

from app.db import Database
from app.models.jobs import JobTargetKind, JobType
from app.repositories.job_repository import JobRepository


def test_ticket_jobs_use_shared_queue(tmp_path):
    db = Database(tmp_path)
    db.initialize()
    with db.transaction() as c:
        c.execute("INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) VALUES('t','v','now','now',1,'X','2026-08-01','2026-08-01','{}')")
        c.execute("INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) VALUES('v','t',1,1,'h','X','2026-08-01','2026-08-01','{}','now')")
        c.execute("INSERT INTO ticket_runs(id,trip_id,trip_version_id,trip_version_no,plan_hash,config_snapshot,provider_budget_json,extractor_version,rules_version,status,idempotency_key_hash,request_hash,created_at,updated_at) VALUES('r','t','v',1,'h','{}','{}','x','x','queued','i','q','now','now')")
    repository = JobRepository(db)
    first = repository.enqueue(JobTargetKind.TICKET_RUN, "r", JobType.TICKET_RESEARCH, max_attempts=2)
    second = repository.enqueue(JobTargetKind.TICKET_RUN, "r", JobType.TICKET_RESEARCH, max_attempts=2)
    assert first[1] is True and second == (first[0], False)
    with db.connect() as c:
        row = c.execute("SELECT target_kind,job_type FROM jobs WHERE id=?", (first[0],)).fetchone()
        assert tuple(row) == ("ticket_run", "ticket_research")
