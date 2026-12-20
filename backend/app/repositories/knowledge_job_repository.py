"""Backward-compatible knowledge queue facade over the shared JobRepository."""

from dataclasses import dataclass
from datetime import datetime, timezone

from ..models.knowledge import JobStatus as KnowledgeJobStatus, JobType as KnowledgeJobType
from ..models.jobs import JobStatus, JobTargetKind, JobType
from ..repositories.job_repository import JobRepository


@dataclass(frozen=True)
class KnowledgeJob:
    id: str
    item_id: str
    job_type: KnowledgeJobType
    status: KnowledgeJobStatus
    attempt_count: int
    max_attempts: int
    lease_owner: str | None
    lease_expires_at: str | None


class KnowledgeJobRepository:
    def __init__(self, database) -> None:
        self.database = database
        self._jobs = JobRepository(database)

    @staticmethod
    def _type(value: KnowledgeJobType) -> JobType:
        return {
            KnowledgeJobType.OCR: JobType.KNOWLEDGE_OCR,
            KnowledgeJobType.EXTRACT: JobType.KNOWLEDGE_EXTRACT,
            KnowledgeJobType.PURGE: JobType.KNOWLEDGE_PURGE,
        }[value]

    @staticmethod
    def _from_job(job) -> KnowledgeJob:
        return KnowledgeJob(
            id=job.id, item_id=job.target_id,
            job_type={JobType.KNOWLEDGE_OCR: KnowledgeJobType.OCR,
                      JobType.KNOWLEDGE_EXTRACT: KnowledgeJobType.EXTRACT,
                      JobType.KNOWLEDGE_PURGE: KnowledgeJobType.PURGE}[job.job_type],
            status=KnowledgeJobStatus(job.status.value), attempt_count=job.attempt_count,
            max_attempts=job.max_attempts, lease_owner=job.lease_owner,
            lease_expires_at=job.lease_expires_at,
        )

    def enqueue(self, item_id: str, job_type: KnowledgeJobType, *, max_attempts: int,
                available_at: datetime | None = None) -> tuple[str, bool]:
        return self._jobs.enqueue(JobTargetKind.KNOWLEDGE_ITEM, item_id, self._type(job_type),
                                  max_attempts=max_attempts, available_at=available_at)

    def enqueue_in_connection(self, connection, item_id: str, job_type: KnowledgeJobType, *,
                              max_attempts: int,
                              available_at: datetime | None = None) -> tuple[str, bool]:
        return self._jobs.enqueue_in_connection(
            connection, JobTargetKind.KNOWLEDGE_ITEM, item_id, self._type(job_type),
            max_attempts=max_attempts, available_at=available_at,
        )

    @staticmethod
    def cancel_item_processing_in_connection(connection, item_id: str, *, now: str) -> None:
        """Cancel active OCR/extraction work atomically with an inbox lifecycle change.

        Leased handlers may still be inside an uninterruptible provider call. Their
        cancellation bit is therefore also checked at every knowledge persistence
        boundary; queued/retry work is made non-runnable immediately.
        """
        connection.execute(
            """UPDATE jobs
               SET cancel_requested=1,
                   status=CASE WHEN status IN ('queued','retry_wait') THEN 'cancelled' ELSE status END,
                   error_code=CASE WHEN status IN ('queued','retry_wait') THEN 'job_cancelled' ELSE error_code END,
                   error_message=CASE WHEN status IN ('queued','retry_wait') THEN '任务已取消' ELSE error_message END,
                   updated_at=?
               WHERE target_kind='knowledge_item' AND target_id=?
                 AND job_type IN ('knowledge_ocr','knowledge_extract')
                 AND status NOT IN ('succeeded','failed','cancelled')""",
            (now, item_id),
        )

    def enqueue_followup_if_current(self, connection, job: KnowledgeJob,
                                    job_type: KnowledgeJobType, *, max_attempts: int
                                    ) -> tuple[str, bool] | None:
        item = connection.execute(
            "SELECT status FROM knowledge_items WHERE id=?", (job.item_id,)
        ).fetchone()
        if item is None or item["status"] == "recycled" or not is_current_knowledge_job(connection, job):
            return None
        return self.enqueue_in_connection(
            connection, job.item_id, job_type, max_attempts=max_attempts
        )

    def lease_next(self, owner: str, *, lease_seconds: int, now: datetime | None = None) -> KnowledgeJob | None:
        job = self._jobs.lease_next(owner, lease_seconds=lease_seconds, now=now)
        return self._from_job(job) if job and job.target_kind == JobTargetKind.KNOWLEDGE_ITEM else None

    def renew(self, job_id: str, owner: str, *, lease_seconds: int, now: datetime | None = None) -> bool:
        return self._jobs.renew(job_id, owner, lease_seconds=lease_seconds, now=now)

    def succeed(self, job_id: str, owner: str, *, now: datetime | None = None) -> bool:
        return self._jobs.succeed(job_id, owner, now=now)

    def fail(self, job_id: str, owner: str, *, code: str, message: str, retryable: bool,
             now: datetime | None = None, jitter_seconds: float | None = None) -> KnowledgeJobStatus | None:
        status = self._jobs.fail(job_id, owner, code=code, message=message, retryable=retryable,
                                 now=now, jitter_seconds=jitter_seconds)
        return KnowledgeJobStatus(status.value) if status else None

    def recover_expired(self, *, now: datetime | None = None) -> int:
        return self._jobs.recover_expired(now=now)


def is_current_knowledge_job(connection, job: KnowledgeJob, *, now: datetime | None = None) -> bool:
    """Fence knowledge writes to the exact live, uncancelled lease attempt."""
    if not job.lease_owner:
        return False
    current = (now or datetime.now(timezone.utc)).isoformat()
    return connection.execute(
        """SELECT 1 FROM jobs
           WHERE id=? AND target_kind='knowledge_item' AND target_id=?
             AND job_type=? AND status='leased' AND lease_owner=?
             AND attempt_count=? AND cancel_requested=0 AND lease_expires_at>?""",
        (job.id, job.item_id, KnowledgeJobRepository._type(job.job_type).value,
         job.lease_owner, job.attempt_count, current),
    ).fetchone() is not None
