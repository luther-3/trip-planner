"""Idempotently ensure lightweight restaurant work for one TripVersion."""

from __future__ import annotations

from dataclasses import dataclass

from ..repositories.restaurant_repository import RestaurantConflictError, RestaurantRepository
from ..repositories.trip_repository import TripRepository, TripVersionSnapshot


@dataclass(frozen=True)
class RestaurantEnsureResult:
    run_id: str | None
    job_id: str | None
    created: bool
    reused: bool
    reason: str | None = None


class RestaurantRunEnsurer:
    """Create/reuse exactly one automatic meal run per immutable version."""

    def __init__(
        self,
        repository: RestaurantRepository,
        trips: TripRepository,
        *,
        enabled: bool,
        max_recall: int = 30,
        max_external_calls: int = 24,
        max_attempts: int = 2,
    ) -> None:
        self.repository = repository
        self.trips = trips
        self.enabled = bool(enabled)
        self.max_recall = max(1, int(max_recall))
        self.max_external_calls = min(24, max(1, int(max_external_calls)))
        self.max_attempts = max(1, int(max_attempts))

    def ensure_current(self, trip_id: str, *, project_meals: bool = False) -> RestaurantEnsureResult:
        snapshot = self.trips.get_current_snapshot(trip_id)
        if snapshot is None:
            return RestaurantEnsureResult(None, None, False, False, "trip_not_found")
        return self.ensure_snapshot(snapshot, project_meals=project_meals)

    def ensure_snapshot(
        self, snapshot: TripVersionSnapshot, *, project_meals: bool = False
    ) -> RestaurantEnsureResult:
        if not self.enabled:
            return RestaurantEnsureResult(None, None, False, False, "restaurant_disabled")
        try:
            result = self.repository.create_run_with_job(
                trip_id=snapshot.trip_id,
                trip_version_id=snapshot.version_id,
                trip_version_no=snapshot.version_no,
                plan_hash=snapshot.plan_hash,
                preferences={},
                config={
                    "mode": "meal_options_v1",
                    "max_recall": self.max_recall,
                    "automatic": True,
                    "project_meals": bool(project_meals),
                },
                provider_budget={"max_external_calls": self.max_external_calls},
                idempotency_key=f"auto-restaurant:{snapshot.version_id}",
                max_attempts=self.max_attempts,
            )
        except RestaurantConflictError as exc:
            return RestaurantEnsureResult(None, None, False, False, str(exc))
        return RestaurantEnsureResult(
            result.get("run_id"), result.get("job_id"),
            bool(result.get("created")), bool(result.get("reused")), None,
        )
