from datetime import datetime, timedelta, timezone
import asyncio
import threading
import time

import pytest

from app.db import Database
from app.models.jobs import JobTargetKind, JobType, JobStatus
from app.repositories.job_repository import JobRepository
from app.repositories.restaurant_repository import RestaurantRepository
from app.workers.job_worker import JobWorker


def _seed_run(database):
    with database.transaction() as c:
        c.execute("INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) VALUES ('t','v','now','now',1,'重庆','2026-08-01','2026-08-01','{}')")
        c.execute("INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) VALUES ('v','t',1,1,'h','重庆','2026-08-01','2026-08-01','{}','now')")
        c.execute("INSERT INTO restaurant_runs(id,trip_id,trip_version_id,trip_version_no,plan_hash,preferences_json,knowledge_snapshot_json,config_snapshot,provider_budget_json,rules_version,status,idempotency_key_hash,request_hash,created_at,updated_at) VALUES ('r','t','v',1,'h','{}','{}','{}','{}','v1','queued','i','q','now','now')")


def test_restaurant_job_uses_shared_lease_retry_and_cancel(tmp_path):
    database = Database(tmp_path); database.initialize(); _seed_run(database)
    repo = JobRepository(database)
    job_id, created = repo.enqueue(JobTargetKind.RESTAURANT_RUN, 'r', JobType.RESTAURANT_RESEARCH, max_attempts=2)
    assert created
    leased = repo.lease_next("worker", lease_seconds=30, now=datetime.now(timezone.utc) + timedelta(seconds=1))
    assert leased and leased.id == job_id and leased.attempt_count == 1
    assert repo.fail(job_id, "worker", code="provider_timeout", message="temporary", retryable=True, jitter_seconds=0) == JobStatus.RETRY_WAIT
    leased = repo.lease_next("worker", lease_seconds=30, now=datetime.now(timezone.utc) + timedelta(seconds=31))
    assert leased and leased.attempt_count == 2
    assert repo.request_cancel(job_id)
    assert repo.fail(job_id, "worker", code="cancelled", message="cancelled", retryable=True) == JobStatus.CANCELLED


def test_expired_restaurant_lease_recovers_without_second_queue(tmp_path):
    database = Database(tmp_path); database.initialize(); _seed_run(database)
    repo = JobRepository(database)
    job_id, _ = repo.enqueue(JobTargetKind.RESTAURANT_RUN, 'r', JobType.RESTAURANT_RESEARCH, max_attempts=2)
    now = datetime.now(timezone.utc)
    repo.lease_next("worker", lease_seconds=1, now=now + timedelta(seconds=1))
    assert repo.recover_expired(now=now + timedelta(seconds=3)) == 1
    leased = repo.lease_next("worker-2", lease_seconds=30, now=now + timedelta(seconds=3))
    assert leased and leased.id == job_id


def test_release_unstarted_lease_requires_matching_owner_and_attempt(tmp_path):
    database = Database(tmp_path); database.initialize(); _seed_run(database)
    repo = JobRepository(database)
    job_id, _ = repo.enqueue(
        JobTargetKind.RESTAURANT_RUN, "r", JobType.RESTAURANT_RESEARCH, max_attempts=2,
    )
    job = repo.lease_next("worker", lease_seconds=60)
    assert job and job.id == job_id

    assert repo.release_lease(job.id, "other-worker", attempt_count=job.attempt_count) is False
    assert repo.release_lease(job.id, job.lease_owner, attempt_count=job.attempt_count - 1) is False
    with database.connect() as connection:
        leased = connection.execute(
            "SELECT status,attempt_count,lease_owner FROM jobs WHERE id=?", (job_id,),
        ).fetchone()
    assert tuple(leased) == ("leased", 1, "worker")

    assert repo.release_lease(job.id, job.lease_owner, attempt_count=job.attempt_count) is True
    with database.connect() as connection:
        released = connection.execute(
            "SELECT status,attempt_count,lease_owner FROM jobs WHERE id=?", (job_id,),
        ).fetchone()
    assert tuple(released) == ("queued", 0, None)


def test_unowned_mark_running_keeps_queued_only_repository_contract(tmp_path):
    database = Database(tmp_path); database.initialize(); _seed_run(database)
    restaurants = RestaurantRepository(database)

    assert restaurants.mark_running("r") is True
    assert restaurants.mark_running("r") is False
    assert restaurants.get_run("r")["status"] == "running"


def test_exhausted_expired_lease_marks_restaurant_run_failed(tmp_path):
    database = Database(tmp_path); database.initialize(); _seed_run(database)
    repo = JobRepository(database)
    job_id, _ = repo.enqueue(JobTargetKind.RESTAURANT_RUN, 'r', JobType.RESTAURANT_RESEARCH, max_attempts=1)
    now = datetime.now(timezone.utc)
    job = repo.lease_next("worker", lease_seconds=1, now=now)
    assert job and job.id == job_id
    assert repo.recover_expired(now=now + timedelta(seconds=2)) == 1
    with database.connect() as connection:
        job_status = connection.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()[0]
        run_status = connection.execute("SELECT status,error_code FROM restaurant_runs WHERE id='r'").fetchone()
    assert (job_status, run_status["status"], run_status["error_code"]) == (
        "failed", "failed", "lease_expired",
    )


def test_terminal_retry_exhaustion_marks_restaurant_run_failed(tmp_path):
    database = Database(tmp_path); database.initialize(); _seed_run(database)
    repo = JobRepository(database)
    job_id, _ = repo.enqueue(JobTargetKind.RESTAURANT_RUN, 'r', JobType.RESTAURANT_RESEARCH, max_attempts=1)
    job = repo.lease_next("worker", lease_seconds=30)
    assert job and job.id == job_id
    assert repo.fail(
        job.id, job.lease_owner, code="provider_timeout", message="timeout",
        retryable=True, attempt_count=job.attempt_count,
    ) == JobStatus.FAILED
    with database.connect() as connection:
        status = connection.execute("SELECT status FROM restaurant_runs WHERE id='r'").fetchone()[0]
    assert status == "failed"


def test_cancelled_leased_restaurant_run_finishes_in_sync(tmp_path):
    database = Database(tmp_path); database.initialize(); _seed_run(database)
    jobs = JobRepository(database)
    job_id, _ = jobs.enqueue(JobTargetKind.RESTAURANT_RUN, 'r', JobType.RESTAURANT_RESEARCH, max_attempts=2)
    job = jobs.lease_next("worker", lease_seconds=30)
    assert job and job.id == job_id
    restaurants = RestaurantRepository(database)
    assert restaurants.mark_running('r', lease_guard=(job.id, job.lease_owner, job.attempt_count))
    assert restaurants.request_cancel('r')
    assert restaurants.save_result(
        'r', candidates=[], route_metrics=[], anchors=[], areas=[], source_attempts=[],
        status="partial", lease_guard=(job.id, job.lease_owner, job.attempt_count),
    ) is False
    assert jobs.succeed(job.id, job.lease_owner, attempt_count=job.attempt_count)
    with database.connect() as connection:
        row = connection.execute(
            "SELECT j.status,r.status FROM jobs j JOIN restaurant_runs r ON r.id=j.target_id WHERE j.id=?",
            (job_id,),
        ).fetchone()
    assert tuple(row) == ("cancelled", "cancelled")


def test_cancel_during_retry_wait_marks_restaurant_run_terminal(tmp_path):
    database = Database(tmp_path); database.initialize(); _seed_run(database)
    jobs = JobRepository(database)
    job_id, _ = jobs.enqueue(JobTargetKind.RESTAURANT_RUN, 'r', JobType.RESTAURANT_RESEARCH, max_attempts=2)
    first = jobs.lease_next("worker", lease_seconds=30)
    assert first and first.id == job_id
    restaurants = RestaurantRepository(database)
    assert restaurants.mark_running('r', lease_guard=(first.id, first.lease_owner, first.attempt_count))
    assert jobs.fail(
        first.id, first.lease_owner, code="provider_timeout", message="retry",
        retryable=True, attempt_count=first.attempt_count, jitter_seconds=0,
    ) == JobStatus.RETRY_WAIT
    assert restaurants.request_cancel('r')
    with database.connect() as connection:
        row = connection.execute(
            "SELECT j.status,r.status FROM jobs j JOIN restaurant_runs r ON r.id=j.target_id WHERE j.id=?",
            (job_id,),
        ).fetchone()
    assert tuple(row) == ("cancelled", "cancelled")


@pytest.mark.asyncio
async def test_shared_worker_renews_long_running_job_lease(tmp_path):
    database = Database(tmp_path); database.initialize(); _seed_run(database)
    repository = JobRepository(database)
    job_id, _ = repository.enqueue(
        JobTargetKind.RESTAURANT_RUN, 'r', JobType.RESTAURANT_RESEARCH, max_attempts=1,
    )

    class SlowDispatcher:
        async def dispatch(self, _job):
            await asyncio.to_thread(time.sleep, 1.25)

    worker = JobWorker(repository, SlowDispatcher(), poll_seconds=1, lease_seconds=1)
    assert await worker.run_once()
    with database.connect() as connection:
        row = connection.execute(
            "SELECT status,lease_expires_at,attempt_count FROM jobs WHERE id=?", (job_id,),
        ).fetchone()
    assert row["status"] == "succeeded" and row["attempt_count"] == 1


@pytest.mark.asyncio
async def test_worker_stop_is_bounded_but_does_not_fake_stopping_thread_handler(tmp_path):
    database = Database(tmp_path); database.initialize(); _seed_run(database)
    repository = JobRepository(database)
    job_id, _ = repository.enqueue(
        JobTargetKind.RESTAURANT_RUN, 'r', JobType.RESTAURANT_RESEARCH, max_attempts=1,
    )
    completed = False
    started = asyncio.Event()

    class ThreadBackedDispatcher:
        async def dispatch(self, _job):
            nonlocal completed
            started.set()
            await asyncio.to_thread(time.sleep, 0.15)
            completed = True

    worker = JobWorker(repository, ThreadBackedDispatcher(), poll_seconds=0.1, lease_seconds=1)
    worker.start()
    await asyncio.wait_for(started.wait(), timeout=1)
    assert await worker.stop(timeout=0.001) is False
    assert completed is False  # the underlying thread is not cancelled by its async wrapper
    assert worker._task is not None
    await asyncio.wait_for(worker._task, timeout=1)
    with database.connect() as connection:
        row = connection.execute(
            "SELECT j.status,r.status FROM jobs j JOIN restaurant_runs r ON r.id=j.target_id WHERE j.id=?",
            (job_id,),
        ).fetchone()
    assert completed and tuple(row) == ("cancelled", "cancelled")


@pytest.mark.asyncio
async def test_worker_stop_racing_lease_return_requeues_undispatched_generic_job(tmp_path):
    database = Database(tmp_path); database.initialize()
    now = datetime.now(timezone.utc).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO knowledge_items(id,input_type,content_hash,status,created_at,updated_at) "
            "VALUES ('item','text','hash','received',?,?)", (now, now),
        )
    underlying_repository = JobRepository(database)
    job_id, _ = underlying_repository.enqueue(
        JobTargetKind.KNOWLEDGE_ITEM, "item", JobType.KNOWLEDGE_EXTRACT, max_attempts=2,
    )
    leased_before_return = threading.Event()
    allow_return = threading.Event()

    class LeaseReturnBarrier:
        def __getattr__(self, name):
            return getattr(underlying_repository, name)

        def lease_next(self, owner, *, lease_seconds):
            job = underlying_repository.lease_next(owner, lease_seconds=lease_seconds)
            if job is not None:
                leased_before_return.set()
                if not allow_return.wait(timeout=2):
                    raise TimeoutError("test did not release the leased job")
            return job

    class MustNotDispatch:
        async def dispatch(self, _job):
            raise AssertionError("the stopped worker must not dispatch a newly leased job")

    worker = JobWorker(LeaseReturnBarrier(), MustNotDispatch(), poll_seconds=1, lease_seconds=60)
    worker.start()
    assert await asyncio.wait_for(asyncio.to_thread(leased_before_return.wait), timeout=1)
    stop_task = asyncio.create_task(worker.stop(timeout=2))
    await asyncio.sleep(0)  # let stop publish its request while lease_next is still returning
    assert worker._stop.is_set()
    allow_return.set()
    assert await stop_task is True
    with database.connect() as connection:
        row = connection.execute(
            "SELECT status,attempt_count,lease_owner FROM jobs WHERE id=?", (job_id,),
        ).fetchone()
        target_status = connection.execute(
            "SELECT status FROM knowledge_items WHERE id='item'",
        ).fetchone()[0]
    assert tuple(row) == ("queued", 0, None)
    assert target_status == "received"
