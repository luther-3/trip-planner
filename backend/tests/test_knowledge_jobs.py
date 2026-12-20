from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.db import Database
from app.models.knowledge import JobStatus, JobType
from app.repositories.knowledge_item_repository import KnowledgeItemRepository
from app.repositories.knowledge_job_repository import KnowledgeJobRepository
from app.storage.knowledge_storage import KnowledgeStorage
from app.workers.knowledge_worker import KnowledgeWorker


def setup_queue(tmp_path: Path) -> tuple[Database, str, KnowledgeJobRepository]:
    database = Database(tmp_path)
    database.initialize()
    storage = KnowledgeStorage(
        tmp_path, max_bytes=1000, max_count=4, max_pixels=1000, quota_bytes=10000
    )
    item_id = KnowledgeItemRepository(database, storage).create_text("测试资料").item_id
    with database.transaction() as connection:
        connection.execute("DELETE FROM knowledge_jobs WHERE item_id = ?", (item_id,))
    return database, item_id, KnowledgeJobRepository(database)


def test_enqueue_is_idempotent_and_two_owners_cannot_lease_same_job(tmp_path: Path) -> None:
    _, item_id, queue = setup_queue(tmp_path)
    first_id, created = queue.enqueue(item_id, JobType.EXTRACT, max_attempts=3)
    second_id, second_created = queue.enqueue(item_id, JobType.EXTRACT, max_attempts=3)
    assert (first_id, created) == (second_id, True)
    assert second_created is False
    first = queue.lease_next("owner-a", lease_seconds=60)
    second = queue.lease_next("owner-b", lease_seconds=60)
    assert first is not None and first.id == first_id and first.attempt_count == 1
    assert second is None


def test_expired_lease_is_recovered_and_can_be_released(tmp_path: Path) -> None:
    _, item_id, queue = setup_queue(tmp_path)
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    queue.enqueue(item_id, JobType.EXTRACT, max_attempts=3, available_at=now)
    leased = queue.lease_next("crashed", lease_seconds=10, now=now)
    assert leased is not None
    assert queue.recover_expired(now=now + timedelta(seconds=11)) == 1
    recovered = queue.lease_next("replacement", lease_seconds=10, now=now + timedelta(seconds=11))
    assert recovered is not None and recovered.id == leased.id and recovered.attempt_count == 2


def test_transient_failures_back_off_then_reach_terminal_attempt(tmp_path: Path) -> None:
    database, item_id, queue = setup_queue(tmp_path)
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    queue.enqueue(item_id, JobType.OCR, max_attempts=3, available_at=now)
    first = queue.lease_next("worker", lease_seconds=60, now=now)
    assert first is not None
    assert queue.fail(
        first.id, "worker", code="timeout", message="timeout", retryable=True,
        now=now, jitter_seconds=0,
    ) == JobStatus.RETRY_WAIT
    with database.connect() as connection:
        available = connection.execute(
            "SELECT available_at FROM knowledge_jobs WHERE id = ?", (first.id,)
        ).fetchone()[0]
    assert datetime.fromisoformat(available) == now + timedelta(seconds=30)
    second = queue.lease_next("worker", lease_seconds=60, now=now + timedelta(seconds=30))
    assert second is not None
    queue.fail(
        second.id, "worker", code="rate_limited", message="retry", retryable=True,
        now=now + timedelta(seconds=30), jitter_seconds=0,
    )
    third_time = now + timedelta(seconds=150)
    third = queue.lease_next("worker", lease_seconds=60, now=third_time)
    assert third is not None and third.attempt_count == 3
    assert queue.fail(
        third.id, "worker", code="timeout", message="done", retryable=True,
        now=third_time, jitter_seconds=0,
    ) == JobStatus.FAILED


def test_permanent_failure_never_retries(tmp_path: Path) -> None:
    _, item_id, queue = setup_queue(tmp_path)
    queue.enqueue(item_id, JobType.EXTRACT, max_attempts=3)
    job = queue.lease_next("worker", lease_seconds=60)
    assert job is not None
    assert queue.fail(
        job.id, "worker", code="invalid_schema", message="bad", retryable=False
    ) == JobStatus.FAILED


@pytest.mark.asyncio
async def test_worker_executes_external_stage_without_holding_database_lock(tmp_path: Path) -> None:
    database, item_id, queue = setup_queue(tmp_path)
    queue.enqueue(item_id, JobType.EXTRACT, max_attempts=3)

    class InspectingPipeline:
        async def process(self, _job) -> None:
            with database.transaction() as connection:
                assert connection.execute("SELECT COUNT(*) FROM trips").fetchone()[0] == 0

    worker = KnowledgeWorker(queue, InspectingPipeline(), poll_seconds=1, lease_seconds=60)
    assert await worker.run_once() is True
    with database.connect() as connection:
        status = connection.execute("SELECT status FROM knowledge_jobs").fetchone()[0]
    assert status == "succeeded"
