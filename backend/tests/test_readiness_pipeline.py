import asyncio
import json

from app.db import Database
from app.repositories.readiness_repository import ReadinessRepository
from app.services.readiness_pipeline import ReadinessPipeline


def test_pipeline_saves_ready_actions_and_evidence(tmp_path):
    db = Database(tmp_path); db.initialize()
    plan = {"days": [{"date": "2026-08-01", "attractions": [{"name": "M"}]}]}
    with db.transaction() as c:
        c.execute("INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) VALUES('t','v','now','now',1,'X','2026-08-01','2026-08-01',?)", (json.dumps(plan),))
        c.execute("INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) VALUES('v','t',1,1,'h','X','2026-08-01','2026-08-01',?,'now')", (json.dumps(plan),))
        c.execute("INSERT INTO audit_runs(id,trip_id,trip_version_id,trip_version_no,plan_hash,status,idempotency_key_hash,request_hash,config_snapshot,created_at,updated_at) VALUES('a','t','v',1,'h','partial','k','q','{}','now','now')")
        c.execute("INSERT INTO audit_booking_readiness(id,audit_run_id,target_pointer,requirement_status,reservation_type,checked_at) VALUES('b','a','/days/0/attractions/0','unknown','unknown','now')")
    repo = ReadinessRepository(db)
    run, _ = repo.create_run("t", expected_trip_version_id="v", idempotency_key="r")
    job = repo.jobs.lease_next("readiness-test-worker", lease_seconds=60)
    assert job is not None
    asyncio.run(ReadinessPipeline(repo).process(job))
    detail = repo.get_detail(run["id"])
    assert detail["status"] == "ready" and detail["actions"][0]["action_type"] == "requirement_check"
    assert detail["actions"][0]["evidence"]
    assert repo.jobs.succeed(job.id, job.lease_owner, attempt_count=job.attempt_count)
