"""Explicit job-type dispatch for the single shared worker."""

from collections.abc import Awaitable, Callable

from ..models.jobs import JobType
from ..repositories.job_repository import Job

JobHandler = Callable[[Job], Awaitable[None]]


class UnknownJobTypeError(RuntimeError):
    pass


class JobDispatcher:
    def __init__(self, handlers: dict[JobType, JobHandler] | None = None) -> None:
        self.handlers = dict(handlers or {})

    def register(self, job_type: JobType, handler: JobHandler) -> None:
        self.handlers[job_type] = handler

    async def dispatch(self, job: Job) -> None:
        handler = self.handlers.get(job.job_type)
        if handler is None:
            raise UnknownJobTypeError(f"unsupported job type: {job.job_type.value}")
        await handler(job)
