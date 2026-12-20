"""Single-instance asynchronous worker over the SQLite lease queue."""

import asyncio
import uuid

from ..repositories.knowledge_job_repository import KnowledgeJobRepository
from ..services.knowledge_pipeline import KnowledgePipeline, PipelineError


class KnowledgeWorker:
    def __init__(
        self,
        repository: KnowledgeJobRepository,
        pipeline: KnowledgePipeline,
        *,
        poll_seconds: float,
        lease_seconds: int,
    ) -> None:
        self.repository = repository
        self.pipeline = pipeline
        self.poll_seconds = poll_seconds
        self.lease_seconds = lease_seconds
        self.owner = f"worker-{uuid.uuid4()}"
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self.run(), name="knowledge-worker")

    async def stop(self, timeout: float = 10) -> None:
        self._stop.set()
        if self._task is None:
            return
        try:
            await asyncio.wait_for(self._task, timeout=timeout)
        except TimeoutError:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def run_once(self) -> bool:
        job = await asyncio.to_thread(
            self.repository.lease_next,
            self.owner,
            lease_seconds=self.lease_seconds,
        )
        if job is None:
            return False
        try:
            await self.pipeline.process(job)
        except PipelineError as exc:
            await asyncio.to_thread(
                self.repository.fail,
                job.id,
                self.owner,
                code=exc.code,
                message=str(exc),
                retryable=exc.retryable,
            )
        except Exception:
            await asyncio.to_thread(
                self.repository.fail,
                job.id,
                self.owner,
                code="unexpected_pipeline_error",
                message="知识处理发生未预期错误",
                retryable=True,
            )
        else:
            await asyncio.to_thread(self.repository.succeed, job.id, self.owner)
        return True

    async def run(self) -> None:
        await asyncio.to_thread(self.repository.recover_expired)
        while not self._stop.is_set():
            processed = await self.run_once()
            if processed:
                continue
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.poll_seconds)
            except TimeoutError:
                pass
