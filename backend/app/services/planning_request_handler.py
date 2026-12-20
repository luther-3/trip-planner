"""Run recoverable plan requests through the existing shared Job worker."""

from __future__ import annotations

import asyncio
from copy import copy
import inspect
import logging
from typing import Any, Callable

from ..agents.trip_planner_agent import TripPlanningError
from ..models.jobs import JobTargetKind, JobType
from ..models.planning import PlanningResult
from ..models.planning_request import (
    PUBLIC_PLANNING_ERROR_CODES,
    PlanningRequestError,
    PlanningRequestLeaseLost,
)
from ..models.schemas import TripPlan
from ..repositories.planning_request_repository import (
    PlanningRequestAttempt,
    PlanningRequestRepository,
)
from ..repositories.job_repository import Job
from ..repositories.trip_repository import TripRepository

logger = logging.getLogger(__name__)


class _LeaseFencedPlanningRepository:
    """Fence the Planner's pre-generation knowledge snapshot write."""

    def __init__(
        self,
        requests: PlanningRequestRepository,
        job: Job,
        attempt: PlanningRequestAttempt,
    ) -> None:
        self.requests = requests
        self.job = job
        self.attempt = attempt

    def record_knowledge_snapshot(self, run_id: str, snapshot: Any) -> None:
        self.requests.record_knowledge_snapshot_for_attempt(
            self.job, self.attempt, run_id, snapshot
        )


class PlanningRequestHandler:
    """A shared-worker handler; all expensive Planner work stays outside SQLite txs."""

    def __init__(
        self,
        requests: PlanningRequestRepository,
        trips: TripRepository,
        planner_factory: Callable[[], Any],
        *,
        call_budget: int,
        restaurant_ensurer: Any | None = None,
    ) -> None:
        self.requests = requests
        self.trips = trips
        self.planner_factory = planner_factory
        self.call_budget = max(0, int(call_budget))
        self.restaurant_ensurer = restaurant_ensurer

    async def process(self, job: Job) -> None:
        if (
            job.target_kind != JobTargetKind.PLANNING_REQUEST
            or job.job_type != JobType.TRIP_PLAN
        ):
            raise ValueError("planning request handler received an incompatible job")

        try:
            attempt = self.requests.begin_attempt(job, call_budget=self.call_budget)
        except PlanningRequestLeaseLost:
            # The shared worker may still invoke this handler after renewal or
            # cancellation raced with dispatch.  A stale attempt is a no-op.
            return
        except PlanningRequestError as exc:
            self.requests.finish_failure(
                job, None, error_code=exc.code, calls_used=0, sources=()
            )
            return

        try:
            planner = self._planner_for_job(job, attempt)
        except Exception:
            self.requests.finish_failure(
                job, attempt, error_code="planner_unavailable", calls_used=0
            )
            return

        planner_method = getattr(planner, "plan_trip_with_metadata", None)
        if not callable(planner_method):
            self.requests.finish_failure(
                job, attempt, error_code="planner_unavailable", calls_used=0
            )
            return

        try:
            result = await self._invoke_planner(planner_method, attempt)
        except TripPlanningError as exc:
            code = exc.code if exc.code in PUBLIC_PLANNING_ERROR_CODES else "planning_failed"
            self.requests.finish_failure(
                job,
                attempt,
                error_code=code,
                sources=tuple(exc.sources or ()),
                calls_used=int(exc.calls_used or 0),
                summary={"sources": [source.public_dict() for source in exc.sources or ()]},
            )
            return
        except PlanningRequestLeaseLost:
            return
        except Exception:
            # Provider exception text must not enter jobs, run summaries or
            # public request metadata.
            self.requests.finish_failure(
                job, attempt, error_code="planning_failed", calls_used=0
            )
            return

        if not isinstance(result, PlanningResult):
            self.requests.finish_failure(
                job, attempt, error_code="planning_result_invalid", calls_used=0
            )
            return

        try:
            if result.run_id != attempt.run_id:
                raise PlanningRequestError("planning_result_invalid")
            plan = TripPlan.model_validate(result.plan)
            validator = getattr(planner, "_validate_plan", None)
            if callable(validator):
                validator(plan, attempt.request)
        except (PlanningRequestError, ValueError, TypeError):
            self.requests.finish_failure(
                job,
                attempt,
                error_code="planning_result_invalid",
                sources=result.sources,
                calls_used=result.calls_used,
                summary={"sources": result.source_dicts()},
            )
            return

        try:
            published = self.requests.publish_success(
                job, attempt, self.trips, result, plan
            )
        except PlanningRequestLeaseLost:
            return
        except PlanningRequestError as exc:
            self.requests.finish_failure(
                job,
                attempt,
                error_code=exc.code,
                sources=result.sources,
                calls_used=result.calls_used,
                summary={"sources": result.source_dicts()},
            )
            return
        except Exception:
            self.requests.finish_failure(
                job,
                attempt,
                error_code="planning_persistence_failed",
                sources=result.sources,
                calls_used=result.calls_used,
                summary={"sources": result.source_dicts()},
            )
            return

        if published is None or self.restaurant_ensurer is None:
            return
        try:
            await asyncio.to_thread(
                self.restaurant_ensurer.ensure_current, published.trip_id
            )
        except Exception as exc:
            logger.warning(
                "Best-effort restaurant follow-up failed after planning request %s (%s)",
                attempt.request_id,
                type(exc).__name__,
            )

    def _planner_for_job(
        self, job: Job, attempt: PlanningRequestAttempt
    ) -> Any:
        planner = self.planner_factory()
        # The HTTP route and worker may share the app's trusted planner
        # factory.  A shallow per-job copy allows a lease-fenced provenance
        # writer without mutating the synchronous route's repository binding.
        planner = copy(planner)
        if hasattr(planner, "planning_repository"):
            planner.planning_repository = _LeaseFencedPlanningRepository(
                self.requests, job, attempt
            )
        return planner

    @staticmethod
    async def _invoke_planner(planner_method, attempt: PlanningRequestAttempt):
        value = await asyncio.to_thread(
            planner_method, attempt.request, run_id=attempt.run_id
        )
        if inspect.isawaitable(value):
            return await value
        return value
