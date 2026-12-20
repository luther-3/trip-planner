"""Deterministically project ready meal options into an immutable TripVersion."""

from __future__ import annotations

import json
from typing import Any

from ..models.schemas import TripPlan
from ..repositories.job_repository import utc_now
from ..repositories.trip_repository import TripRepository, TripVersionConflictError
from .hotel_itinerary_finalizer import apply_restaurant_options


class MealProjectionError(RuntimeError):
    retryable = True

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _without_meals(plan: TripPlan) -> dict[str, Any]:
    payload = plan.model_dump(mode="json")
    for day in payload.get("days", []):
        day["meals"] = []
    return payload


def _clear_meals(plan: TripPlan) -> TripPlan:
    return plan.model_copy(update={
        "days": [day.model_copy(update={"meals": []}) for day in plan.days],
    })


def _replacement_error(before: TripPlan, after: TripPlan) -> str | None:
    def filled_slots(plan: TripPlan) -> set[tuple[int, str]]:
        return {
            (day_index, meal.type)
            for day_index, day in enumerate(plan.days)
            for meal in day.meals
            if meal.type in {"lunch", "dinner"}
        }

    new_slots = filled_slots(after)
    if not new_slots:
        return "meal_options_empty"
    if filled_slots(before) - new_slots:
        return "meal_projection_would_remove_existing_slot"
    return None


class RestaurantMealProjectionService:
    """Create at most one meals-only child version for a Restaurant Job."""

    def __init__(self, database, trips: TripRepository) -> None:
        self.database = database
        self.trips = trips

    def project_ready_run(
        self,
        run_id: str,
        *,
        job_id: str,
        lease_guard: tuple[str, str, int] | None = None,
    ) -> str | None:
        with self.database.transaction() as connection:
            if lease_guard is not None:
                guarded_job_id, lease_owner, attempt_count = lease_guard
                now = utc_now().isoformat()
                lease = connection.execute(
                    "SELECT 1 FROM jobs WHERE id=? AND target_kind='restaurant_run' "
                    "AND target_id=? AND job_type='restaurant_research' AND status='leased' "
                    "AND lease_owner=? AND attempt_count=? AND cancel_requested=0 "
                    "AND lease_expires_at>?",
                    (guarded_job_id, run_id, lease_owner, int(attempt_count), now),
                ).fetchone()
                if guarded_job_id != job_id or lease is None:
                    return None
            run = connection.execute(
                "SELECT * FROM restaurant_runs WHERE id=?", (run_id,)
            ).fetchone()
            if run is None:
                raise MealProjectionError("restaurant_run_not_found", "餐厅任务不存在")
            config = self._json(run["config_snapshot"])
            summary = self._json(run["summary_json"])
            if not config.get("project_meals"):
                return None

            existing = connection.execute(
                "SELECT id FROM trip_versions WHERE created_by_job_id=?", (job_id,)
            ).fetchone()
            if existing is not None:
                self._record(connection, run_id, summary, "ready", existing["id"], None)
                return existing["id"]
            if run["status"] not in {"ready", "partial"}:
                self._record(connection, run_id, summary, "pending", None, None)
                return None

            current = connection.execute(
                "SELECT t.current_version_id,v.* FROM trips t JOIN trip_versions v "
                "ON v.id=t.current_version_id WHERE t.id=?", (run["trip_id"],),
            ).fetchone()
            if (
                current is None
                or current["current_version_id"] != run["trip_version_id"]
                or current["plan_hash"] != run["plan_hash"]
            ):
                self._record(connection, run_id, summary, "stale", None, "trip_version_changed")
                return None
            try:
                plan = TripPlan.model_validate(json.loads(current["plan_json"]))
            except (TypeError, ValueError) as exc:
                self._record(connection, run_id, summary, "failed", None, "trip_plan_invalid")
                raise MealProjectionError("meal_projection_plan_invalid", "行程版本无效") from exc
            if not plan.days or any(day.hotel is None for day in plan.days):
                self._record(connection, run_id, summary, "stale", None, "final_hotel_missing")
                return None

            options = list(summary.get("meal_options") or [])
            breakfast = list(summary.get("breakfast_options") or [])
            projected, report = apply_restaurant_options(
                _clear_meals(plan), options, breakfast_options=breakfast,
            )
            replacement_error = _replacement_error(plan, projected)
            if replacement_error:
                self._record(connection, run_id, summary, "failed", None, replacement_error)
                return None
            if _without_meals(projected) != _without_meals(plan):
                self._record(connection, run_id, summary, "failed", None, "non_meal_fact_changed")
                raise MealProjectionError(
                    "meal_projection_fact_changed", "餐食投影尝试修改非餐食事实"
                )
            try:
                snapshot = self.trips.create_finalized_child_version_in_connection(
                    connection,
                    run["trip_id"],
                    expected_version_id=run["trip_version_id"],
                    expected_plan_hash=run["plan_hash"],
                    plan=projected,
                    job_id=job_id,
                )
            except TripVersionConflictError:
                self._record(connection, run_id, summary, "stale", None, "trip_version_changed")
                return None
            self._record(connection, run_id, summary, "ready", snapshot.version_id, None)
            return snapshot.version_id

    def compact_current_from_run(self, run_id: str) -> str | None:
        """Replace accumulated system meals with one latest verified snapshot.

        This is a deterministic compatibility repair for versions produced by
        the former append-only projector.  It performs no provider or LLM
        call.  Replays return the unchanged current version.
        """

        with self.database.transaction() as connection:
            run = connection.execute(
                "SELECT * FROM restaurant_runs WHERE id=?", (run_id,)
            ).fetchone()
            if run is None or run["status"] not in {"ready", "partial"}:
                return None
            summary = self._json(run["summary_json"])
            current = connection.execute(
                "SELECT t.current_version_id,v.* FROM trips t JOIN trip_versions v "
                "ON v.id=t.current_version_id WHERE t.id=?", (run["trip_id"],),
            ).fetchone()
            if current is None:
                return None
            try:
                plan = TripPlan.model_validate(json.loads(current["plan_json"]))
            except (TypeError, ValueError) as exc:
                raise MealProjectionError("meal_projection_plan_invalid", "行程版本无效") from exc
            projected, report = apply_restaurant_options(
                _clear_meals(plan),
                list(summary.get("meal_options") or []),
                breakfast_options=list(summary.get("breakfast_options") or []),
            )
            replacement_error = _replacement_error(plan, projected)
            if replacement_error:
                updated = dict(summary)
                updated["meal_compaction"] = {
                    "status": "failed", "result_trip_version_id": None,
                    "error_code": replacement_error,
                }
                connection.execute(
                    "UPDATE restaurant_runs SET summary_json=? WHERE id=?",
                    (json.dumps(updated, ensure_ascii=False, sort_keys=True), run_id),
                )
                return None
            if _without_meals(projected) != _without_meals(plan):
                raise MealProjectionError(
                    "meal_projection_fact_changed", "餐食压缩尝试修改非餐食事实"
                )
            if projected.model_dump(mode="json") == plan.model_dump(mode="json"):
                return current["id"]
            snapshot = self.trips.create_finalized_child_version_in_connection(
                connection,
                run["trip_id"],
                expected_version_id=current["id"],
                expected_plan_hash=current["plan_hash"],
                plan=projected,
                job_id=None,
            )
            updated = dict(summary)
            updated["meal_compaction"] = {
                "status": "ready", "result_trip_version_id": snapshot.version_id,
            }
            connection.execute(
                "UPDATE restaurant_runs SET summary_json=? WHERE id=?",
                (json.dumps(updated, ensure_ascii=False, sort_keys=True), run_id),
            )
            return snapshot.version_id

    @staticmethod
    def _json(raw: str | None) -> dict[str, Any]:
        try:
            value = json.loads(raw or "{}")
        except (TypeError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    @staticmethod
    def _record(connection, run_id: str, summary: dict[str, Any], status: str,
                version_id: str | None, error_code: str | None) -> None:
        updated = dict(summary)
        updated["meal_projection"] = {
            "status": status,
            "result_trip_version_id": version_id,
            "error_code": error_code,
        }
        connection.execute(
            "UPDATE restaurant_runs SET summary_json=? WHERE id=?",
            (json.dumps(updated, ensure_ascii=False, sort_keys=True), run_id),
        )
