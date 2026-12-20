from datetime import datetime, timedelta, timezone
from contextlib import closing

import pytest

from app.db import Database
from app.models.jobs import JobTargetKind, JobType
from app.repositories.job_repository import JobRepository
from app.repositories.readiness_repository import ReadinessConflictError, ReadinessRepository
from app.services.job_dispatcher import JobDispatcher
from app.services.readiness_pipeline import ReadinessPipeline
from app.services.readiness_policy import ReadinessPolicy
from app.workers.job_worker import JobWorker


def _readiness_fixture(tmp_path, *, max_attempts=2):
    database = Database(tmp_path)
    database.initialize()
    with database.transaction() as connection:
        connection.execute("INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) VALUES('t','v','now','now',3,'x','2026-01-01','2026-01-02','{}')")
        connection.execute("INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) VALUES('v','t',1,1,'h','x','2026-01-01','2026-01-02','{}','now')")
    repository = ReadinessRepository(database, job_max_attempts=max_attempts)
    run, _ = repository.create_run("t", expected_trip_version_id="v", idempotency_key="readiness-worker")
    return database, repository, run


def _action():
    return {
        # ReadinessPolicy assigns the persisted system action id on publication.
        "id": "proposal-action",
        "action_key": "audit:/days/0/attractions/0",
        "domain": "audit",
        "action_type": "requirement_check",
        "target_kind": "attraction",
        "target_pointer": "/days/0/attractions/0",
        "target_label": "M",
        "target_hash": "target-hash",
        "title": "确认预约要求",
        "description": "检查预约要求",
        "severity": "important",
        "materials": [],
        "source_rule": "test",
        "source_rule_version": "1",
        "evidence": [{
            "id": "system-evidence",
            "source_kind": "audit_booking",
            "source_ref": "booking-row",
            "authority": "official",
            "fact_snapshot": {"requirement_status": "unknown"},
            "captured_at": "2026-10-28T00:00:00+00:00",
            "valid_until": None,
            "content_hash": "evidence-hash",
        }],
    }


def _issue():
    return {"producer": "fake", "code": "needs_review", "details": {"reason": "unknown"}}


def _worker(repository, handler):
    dispatcher = JobDispatcher({JobType.READINESS_GENERATE: handler})
    return JobWorker(repository.jobs, dispatcher, poll_seconds=0.01, lease_seconds=60)


@pytest.mark.asyncio
async def test_worker_reclaims_readiness_run_and_fences_old_attempt_without_duplicate_evidence(tmp_path):
    database, repository, run = _readiness_fixture(tmp_path)
    jobs = repository.jobs
    old = jobs.lease_next("old-owner", lease_seconds=60)
    assert old is not None
    old_guard = (old.id, old.lease_owner, old.attempt_count)
    assert repository.mark_running(run["id"], lease_guard=old_guard)

    manual = repository.create_manual_action(run["id"], title="用户已确认携带证件", idempotency_key="manual")
    assert repository.append_event(manual["id"], event_type="complete", idempotency_key="manual-complete")

    with database.transaction() as connection:
        connection.execute(
            "UPDATE jobs SET lease_expires_at=? WHERE id=?",
            ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), old.id),
        )

    class Producer:
        name = "fake"

        def __init__(self):
            self.calls = 0

        def produce(self, *_args, **_kwargs):
            self.calls += 1
            return [_action()], [_issue()]

    producer = Producer()
    pipeline = ReadinessPipeline(repository, producers=[producer])

    async def dispatch_after_reclaim(current):
        # This is the old process waking after the shared queue has reclaimed
        # its lease. Its owner/attempt may not publish into the resumed run.
        await pipeline.process(old)
        await pipeline.process(current)

    worker = _worker(repository, dispatch_after_reclaim)
    assert await worker.run_once()

    with closing(database.connect()) as connection:
        job = connection.execute("SELECT status,attempt_count FROM jobs WHERE id=?", (old.id,)).fetchone()
        actions = connection.execute("SELECT id,action_key,origin FROM readiness_actions WHERE readiness_run_id=?", (run["id"],)).fetchall()
        evidence_count = connection.execute(
            "SELECT COUNT(*) FROM readiness_action_evidence WHERE action_id IN (SELECT id FROM readiness_actions WHERE readiness_run_id=?)",
            (run["id"],),
        ).fetchone()[0]
        issue_count = connection.execute("SELECT COUNT(*) FROM readiness_producer_issues WHERE readiness_run_id=?", (run["id"],)).fetchone()[0]
    assert tuple(job) == ("succeeded", 2)
    assert producer.calls == 1
    manual_actions = [row for row in actions if row["origin"] == "user"]
    system_actions = [row for row in actions if row["origin"] == "system"]
    assert len(manual_actions) == len(system_actions) == 1
    assert manual_actions[0]["id"] == manual["id"]
    assert system_actions[0]["action_key"] == ReadinessPolicy.action_key(run["trip_version_id"], _action())
    system_action_id = system_actions[0]["id"]
    assert evidence_count == 2  # one manual audit trail plus one system source
    assert issue_count == 1
    detail = repository.get_detail(run["id"])
    assert detail["status"] == "partial"
    assert next(item for item in detail["actions"] if item["id"] == manual["id"])["progress"] == "completed"

    # The generated current result remains actionable after it becomes ready/partial.
    follow_up = repository.create_manual_action(
        run["id"], title="确认随身物品", idempotency_key="after-generation",
    )
    assert repository.append_event(follow_up["id"], event_type="complete", idempotency_key="after-complete")
    assert repository.append_event(follow_up["id"], event_type="reopen", idempotency_key="after-reopen")
    assert repository.append_override(
        follow_up["id"], patch={"display_title": "再次确认随身物品", "user_note": "出发前检查"},
        idempotency_key="after-override",
    )
    follow_up_detail = next(
        item for item in repository.get_detail(run["id"])["actions"] if item["id"] == follow_up["id"]
    )
    assert follow_up_detail["progress"] == "pending"
    assert follow_up_detail["title"] == "再次确认随身物品"
    assert follow_up_detail["user_note"] == "出发前检查"
    with database.transaction() as connection:
        connection.execute("INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) VALUES('v2','t',2,1,'h2','x','2026-01-01','2026-01-02','{}','now')")
        connection.execute("UPDATE trips SET current_version_id='v2',updated_at='now' WHERE id='t'")
    with pytest.raises(ReadinessConflictError, match="stale_run"):
        repository.create_manual_action(run["id"], title="版本变化后禁止新增", idempotency_key="stale-create")
    with pytest.raises(ReadinessConflictError, match="stale_run"):
        repository.append_event(follow_up["id"], event_type="reopen", idempotency_key="stale-reopen")

    # A late duplicate dispatch after publication cannot append evidence/issues.
    await pipeline.process(old)
    with closing(database.connect()) as connection:
        assert connection.execute("SELECT COUNT(*) FROM readiness_action_evidence WHERE action_id=?", (system_action_id,)).fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM readiness_producer_issues WHERE readiness_run_id=?", (run["id"],)).fetchone()[0] == 1


@pytest.mark.asyncio
async def test_worker_cancellation_does_not_publish_or_reopen_readiness_run(tmp_path):
    database, repository, run = _readiness_fixture(tmp_path)

    class CancellingProducer:
        name = "fake"

        def produce(self, *_args, **_kwargs):
            assert repository.request_cancel(run["id"])
            return [_action()], [_issue()]

    pipeline = ReadinessPipeline(repository, producers=[CancellingProducer()])
    worker = _worker(repository, pipeline.process)
    assert await worker.run_once()

    with closing(database.connect()) as connection:
        job = connection.execute("SELECT status,cancel_requested FROM jobs WHERE target_id=?", (run["id"],)).fetchone()
        stored = connection.execute("SELECT status,cancel_requested,error_code,finished_at FROM readiness_runs WHERE id=?", (run["id"],)).fetchone()
        action_count = connection.execute("SELECT COUNT(*) FROM readiness_actions WHERE readiness_run_id=?", (run["id"],)).fetchone()[0]
        issue_count = connection.execute("SELECT COUNT(*) FROM readiness_producer_issues WHERE readiness_run_id=?", (run["id"],)).fetchone()[0]
    assert tuple(job) == ("cancelled", 1)
    assert stored["status"] == "cancelled" and stored["cancel_requested"] == 1
    assert stored["error_code"] == "job_cancelled" and stored["finished_at"]
    assert action_count == issue_count == 0


@pytest.mark.asyncio
async def test_worker_version_change_marks_run_stale_without_publishing(tmp_path):
    database, repository, run = _readiness_fixture(tmp_path)

    class VersionChangingProducer:
        name = "fake"

        def produce(self, *_args, **_kwargs):
            with database.transaction() as connection:
                connection.execute("INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) VALUES('v2','t',2,1,'h2','x','2026-01-01','2026-01-02','{}','now')")
                connection.execute("UPDATE trips SET current_version_id='v2',updated_at='now' WHERE id='t'")
            return [_action()], [_issue()]

    pipeline = ReadinessPipeline(repository, producers=[VersionChangingProducer()])
    worker = _worker(repository, pipeline.process)
    assert await worker.run_once()

    with closing(database.connect()) as connection:
        job = connection.execute("SELECT status FROM jobs WHERE target_id=?", (run["id"],)).fetchone()
        stored = connection.execute("SELECT status,error_code,finished_at FROM readiness_runs WHERE id=?", (run["id"],)).fetchone()
        action_count = connection.execute("SELECT COUNT(*) FROM readiness_actions WHERE readiness_run_id=?", (run["id"],)).fetchone()[0]
        issue_count = connection.execute("SELECT COUNT(*) FROM readiness_producer_issues WHERE readiness_run_id=?", (run["id"],)).fetchone()[0]
    assert job["status"] == "succeeded"
    assert stored["status"] == "stale" and stored["error_code"] == "trip_version_changed" and stored["finished_at"]
    assert action_count == issue_count == 0


@pytest.mark.asyncio
async def test_worker_expiry_at_retry_limit_fails_readiness_run(tmp_path):
    database, repository, run = _readiness_fixture(tmp_path, max_attempts=1)
    jobs = repository.jobs
    leased = jobs.lease_next("expired-owner", lease_seconds=60)
    assert leased is not None
    assert repository.mark_running(run["id"], lease_guard=(leased.id, leased.lease_owner, leased.attempt_count))
    with database.transaction() as connection:
        connection.execute(
            "UPDATE jobs SET lease_expires_at=? WHERE id=?",
            ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), leased.id),
        )

    worker = _worker(repository, ReadinessPipeline(repository).process)
    assert await worker.run_once() is False
    with closing(database.connect()) as connection:
        job = connection.execute("SELECT status,attempt_count,error_code FROM jobs WHERE id=?", (leased.id,)).fetchone()
        stored = connection.execute("SELECT status,error_code,error_message,finished_at FROM readiness_runs WHERE id=?", (run["id"],)).fetchone()
    assert tuple(job) == ("failed", 1, "lease_expired")
    assert stored["status"] == "failed" and stored["error_code"] == "lease_expired"
    assert stored["error_message"] and stored["finished_at"]


@pytest.mark.asyncio
async def test_worker_rolls_back_entire_readiness_publication_on_mid_batch_error(tmp_path):
    database, repository, run = _readiness_fixture(tmp_path)

    class BrokenProducer:
        name = "fake"

        def produce(self, *_args, **_kwargs):
            invalid_issue = {"producer": "broken", "code": "bad_details", "details": {"not_json": {"set"}}}
            return [_action()], [_issue(), invalid_issue]

    pipeline = ReadinessPipeline(repository, producers=[BrokenProducer()])
    worker = _worker(repository, pipeline.process)
    assert await worker.run_once()

    with closing(database.connect()) as connection:
        job = connection.execute("SELECT status,error_code FROM jobs WHERE target_id=?", (run["id"],)).fetchone()
        stored = connection.execute("SELECT status FROM readiness_runs WHERE id=?", (run["id"],)).fetchone()
        action_count = connection.execute("SELECT COUNT(*) FROM readiness_actions WHERE readiness_run_id=?", (run["id"],)).fetchone()[0]
        evidence_count = connection.execute("SELECT COUNT(*) FROM readiness_action_evidence WHERE action_id IN (SELECT id FROM readiness_actions WHERE readiness_run_id=?)", (run["id"],)).fetchone()[0]
        issue_count = connection.execute("SELECT COUNT(*) FROM readiness_producer_issues WHERE readiness_run_id=?", (run["id"],)).fetchone()[0]
    assert job["status"] == "failed" and job["error_code"] == "unexpected_job_error"
    assert stored["status"] == "failed"
    assert action_count == evidence_count == issue_count == 0


def test_readiness_job_uses_shared_queue_and_leases(tmp_path):
    database = Database(tmp_path)
    database.initialize()
    with database.transaction() as connection:
        connection.execute("INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) VALUES('t','v','now','now',3,'x','2026-01-01','2026-01-02','{}')")
        connection.execute("INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) VALUES('v','t',1,1,'h','x','2026-01-01','2026-01-02','{}','now')")
        connection.execute("INSERT INTO readiness_runs(id,trip_id,trip_version_id,trip_version_no,plan_hash,producer_versions_json,config_snapshot,status,idempotency_key_hash,request_hash,created_at,updated_at) VALUES('r','t','v',1,'h','{}','{}','queued','k','q','now','now')")
    jobs = JobRepository(database)
    job_id, created = jobs.enqueue(JobTargetKind.READINESS_RUN, "r", JobType.READINESS_GENERATE, max_attempts=2)
    assert created
    assert jobs.enqueue(JobTargetKind.READINESS_RUN, "r", JobType.READINESS_GENERATE, max_attempts=2) == (job_id, False)
    leased = jobs.lease_next("test-worker", lease_seconds=60, now=datetime.now(timezone.utc))
    assert leased and leased.job_type is JobType.READINESS_GENERATE
    assert jobs.succeed(job_id, "test-worker", attempt_count=leased.attempt_count) is False
    with closing(database.connect()) as connection:
        job = connection.execute("SELECT status,error_code FROM jobs WHERE id=?", (job_id,)).fetchone()
        run = connection.execute("SELECT status,error_code,finished_at FROM readiness_runs WHERE id='r'").fetchone()
    assert tuple(job) == ("failed", "readiness_result_invalid")
    assert run["status"] == "failed" and run["error_code"] == "readiness_result_invalid" and run["finished_at"]
