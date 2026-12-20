"""Single-instance worker for all shared SQLite jobs."""

import asyncio
import logging
import uuid

from ..repositories.job_repository import JobRepository
from ..models.jobs import JobTargetKind, JobType
from ..services.job_dispatcher import JobDispatcher

logger = logging.getLogger(__name__)


class JobWorker:
    def __init__(self, repository: JobRepository, dispatcher: JobDispatcher, *, poll_seconds: float, lease_seconds: int) -> None:
        self.repository = repository
        self.dispatcher = dispatcher
        self.poll_seconds = poll_seconds
        self.lease_seconds = lease_seconds
        self.owner = f"worker-{uuid.uuid4()}"
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._active_job = None

    @property
    def is_running(self) -> bool:
        """Whether this process currently has a live, non-stopping worker task."""
        task = self._task
        return task is not None and not task.done() and not self._stop.is_set()

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self.run(), name="job-worker")

    async def stop(self, timeout: float = 10) -> bool:
        """Request stop and return whether the worker drained within timeout.

        If restaurant research outlives the grace period, request cancellation
        for that exact lease but leave its handler alone: asyncio cannot stop a
        thread started by ``to_thread``. Restaurant persistence validates the
        lease/cancel state before committing. Other job types are not assumed
        to share that fence, so they are left running and draining.
        """
        self._stop.set()
        task = self._task
        if task is None:
            return True
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        except TimeoutError:
            job = self._active_job
            if (
                job is not None and job.lease_owner
                and job.target_kind == JobTargetKind.RESTAURANT_RUN
                and job.job_type == JobType.RESTAURANT_RESEARCH
            ):
                try:
                    await asyncio.to_thread(
                        self.repository.request_cancel, job.id, owner=job.lease_owner,
                        attempt_count=job.attempt_count,
                    )
                except Exception:
                    logger.exception("Could not request cancellation for active job %s", job.id)
                logger.warning(
                    "Restaurant job %s exceeded the %.2fs shutdown grace period; its thread may continue, "
                    "but the matching lease fence blocks later restaurant commits",
                    job.id, timeout,
                )
            else:
                logger.warning(
                    "Job worker did not drain within %.2fs; leaving the active generic handler running "
                    "because its cancellation/commit fence is not guaranteed",
                    timeout,
                )
            return False
        if task.done() and self._task is task:
            self._task = None
        return True

    async def run_once(self) -> bool:
        job = await asyncio.to_thread(self.repository.lease_next, self.owner, lease_seconds=self.lease_seconds)
        if job is None:
            return False
        self._active_job = job
        try:
            if self._stop.is_set():
                if job.lease_owner:
                    await asyncio.to_thread(
                        self.repository.release_lease, job.id, job.lease_owner,
                        attempt_count=job.attempt_count,
                    )
                return True
            await self._dispatch_with_lease_renewal(job)
        except Exception as exc:
            retryable = bool(getattr(exc, "retryable", False))
            code = str(getattr(exc, "code", "unexpected_job_error"))
            message = str(exc) if getattr(exc, "code", None) else "后台任务执行失败"
            await asyncio.to_thread(
                self.repository.fail, job.id, self.owner, code=code, message=message,
                retryable=retryable, attempt_count=job.attempt_count,
            )
        else:
            await asyncio.to_thread(
                self.repository.succeed, job.id, self.owner, attempt_count=job.attempt_count,
            )
        finally:
            if self._active_job is job:
                self._active_job = None
        return True

    async def _dispatch_with_lease_renewal(self, job) -> None:
        dispatch_task = asyncio.create_task(self.dispatcher.dispatch(job))
        interval = max(0.1, min(self.lease_seconds / 3, 15.0))
        while True:
            done, _ = await asyncio.wait({dispatch_task}, timeout=interval)
            if done:
                await dispatch_task
                return
            if not job.lease_owner:
                # Leased jobs normally always have an owner. Keep dispatching
                # if a legacy test double does not, but do not renew blindly.
                await dispatch_task
                return
            try:
                renewed = await asyncio.to_thread(
                    self.repository.renew, job.id, job.lease_owner,
                    lease_seconds=self.lease_seconds, attempt_count=job.attempt_count,
                )
            except Exception:
                # A transient DB error should not cancel a possibly
                # thread-backed handler. Retry on the next heartbeat; commit
                # fencing will reject it if the lease actually expires.
                continue
            if renewed:
                continue
            # The job was cancelled, expired, or reclaimed. The handler cannot
            # be force-stopped safely. RestaurantResearchPipeline validates
            # owner/attempt/cancel/expiry before each result commit; other
            # handlers' commit semantics remain domain-specific.
            await asyncio.shield(dispatch_task)
            return

    async def run(self) -> None:
        await asyncio.to_thread(self.repository.recover_expired)
        while not self._stop.is_set():
            if await self.run_once():
                continue
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.poll_seconds)
            except TimeoutError:
                pass
