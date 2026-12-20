"""Durable worker handler for the thin hotel finalization job."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import inspect
import json
import logging
from collections.abc import Mapping
from typing import Any, Callable

from ..models.schemas import Hotel, Location, TripPlan
from ..repositories.job_repository import Job
from ..repositories.restaurant_repository import RestaurantRepository
from ..repositories.trip_repository import TripRepository, TripVersionConflictError
from ..services.hotel_itinerary_finalizer import (
    FinalizationError,
    FinalizationProviderError,
    FinalizationResult,
    HotelAwareItineraryFinalizer,
)


class FinalizationStaleError(FinalizationError):
    """The durable intent no longer points at the same facts."""


@dataclass(frozen=True)
class FinalizationIntent:
    job_id: str
    confirmation_id: str
    batch_id: str
    shortlist_id: str
    trip_id: str
    trip_version_id: str
    plan_hash: str
    plan: TripPlan
    hotel: Hotel
    selected_candidate_id: str
    result_trip_version_id: str | None
    # A compact immutable snapshot of the shortlist/name/area pointers used
    # to build the LLM input.  It is checked again after the provider call so
    # a concurrent user edit can never finalize a different hotel intent.
    input_fingerprint: str = ""
    restaurant_run_id: str | None = None
    restaurant_anchors: tuple[dict, ...] = ()
    restaurant_options: tuple[dict, ...] = ()
    breakfast_options: tuple[dict, ...] = ()
    transportation: str | None = None


class HotelItineraryFinalizeHandler:
    """Validate durable pointers, call one LLM outside the DB transaction,
    then commit confirmation and child TripVersion in one transaction."""

    def __init__(
        self,
        database,
        trips: TripRepository,
        llm_factory: Callable[[], Any],
        *,
        restaurant_repository: RestaurantRepository | None = None,
        restaurant_provider: Any | None = None,
        restaurant_max_external_calls: int = 9,
        restaurant_ensurer: Any | None = None,
    ) -> None:
        self.database = database
        self.trips = trips
        self.llm_factory = llm_factory
        self.restaurant_repository = restaurant_repository
        self.restaurant_provider = restaurant_provider
        self.restaurant_max_external_calls = max(0, int(restaurant_max_external_calls))
        self.restaurant_ensurer = restaurant_ensurer

    async def process(self, job: Job) -> None:
        import asyncio

        await asyncio.to_thread(self.run, job)

    def run(self, job: Job) -> None:
        try:
            intent = self._prepare(job)
            if intent.result_trip_version_id:
                return
            try:
                result = HotelAwareItineraryFinalizer(self.llm_factory()).finalize(
                    intent.plan, intent.hotel, restaurant_anchors=intent.restaurant_anchors,
                    restaurant_options=intent.restaurant_options,
                    breakfast_options=intent.breakfast_options,
                    # Keep the user's original day/meal selection, but check
                    # its route against the actual final attraction mapping.
                    # This reuses the existing bounded route budget.
                    restaurant_anchor_rechecker=(
                        lambda final_plan, anchors: self._recheck_restaurants(
                            intent, final_plan=final_plan, anchors=anchors,
                        )
                    ),
                )
            except FinalizationError:
                raise
            except (TimeoutError, ConnectionError) as exc:
                raise FinalizationProviderError(
                    "finalization_provider_unavailable", "最终行程模型暂时不可用"
                ) from exc
            snapshot = self._commit(job, intent, result)
        except Exception as exc:
            self._record_failure(job, exc)
            raise
        if snapshot is not None:
            self._ensure_restaurants_after_commit(job, snapshot)

    def _ensure_restaurants_after_commit(self, job: Job, snapshot) -> None:
        if (
            self.restaurant_ensurer is None
            or any(
                meal.type in {"lunch", "dinner"}
                for day in snapshot.plan.days for meal in day.meals
            )
        ):
            return

        # This is deliberately outside the finalization failure boundary:
        # the immutable hotel TripVersion and confirmation have already
        # committed.  A local follow-up failure must not make JobWorker mark
        # that successful finalization failed.
        try:
            ensured = self.restaurant_ensurer.ensure_snapshot(snapshot, project_meals=True)
            followup = self._restaurant_followup_result(ensured)
        except Exception as exc:
            followup = {
                "status": "failed",
                "run_id": None,
                "job_id": None,
                "error_code": self._safe_followup_error_code(exc),
            }
        try:
            self._persist_restaurant_followup(job.id, snapshot.version_id, followup)
        except Exception:
            # Even a failure while annotating the optional follow-up cannot
            # roll back or reclassify the already committed trip.  The
            # detail projection still derives absent/partial from the saved
            # TripVersion and exposes its existing meal-recovery action.
            logging.getLogger(__name__).exception(
                "Could not persist restaurant follow-up state for finalized trip version %s",
                snapshot.version_id,
            )

    @staticmethod
    def _safe_followup_error_code(exc: Exception) -> str:
        value = getattr(exc, "code", None)
        if isinstance(value, str) and value and len(value) <= 100 and all(
            char.isalnum() or char in "_-" for char in value
        ):
            return value
        return "restaurant_ensure_failed"

    @classmethod
    def _restaurant_followup_result(cls, ensured: Any) -> dict[str, Any]:
        run_id = getattr(ensured, "run_id", None)
        job_id = getattr(ensured, "job_id", None)
        if run_id:
            return {
                "status": "pending",
                "run_id": run_id,
                "job_id": job_id,
                "reused": bool(getattr(ensured, "reused", False)),
                "error_code": None,
            }

        reason = getattr(ensured, "reason", None)
        if not isinstance(reason, str) or not reason:
            reason = "restaurant_run_unavailable"
        if reason == "restaurant_disabled":
            status = "disabled"
        elif reason == "version_conflict":
            status = "stale"
        else:
            status = "unavailable"
        return {
            "status": status,
            "run_id": None,
            "job_id": None,
            "error_code": reason if len(reason) <= 100 and all(
                char.isalnum() or char in "_-" for char in reason
            ) else "restaurant_run_unavailable",
        }

    def _persist_restaurant_followup(
        self, job_id: str, result_trip_version_id: str, followup: dict[str, Any],
    ) -> None:
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT finalization_summary_json FROM hotel_shortlist_confirmations "
                "WHERE finalization_job_id=? AND result_trip_version_id=?",
                (job_id, result_trip_version_id),
            ).fetchone()
            if row is None:
                return
            try:
                summary = json.loads(row["finalization_summary_json"] or "{}")
            except (TypeError, ValueError):
                summary = {}
            if not isinstance(summary, dict):
                summary = {}
            restaurant = summary.get("restaurant")
            if not isinstance(restaurant, dict):
                restaurant = {}
                summary["restaurant"] = restaurant
            restaurant["followup"] = followup
            connection.execute(
                "UPDATE hotel_shortlist_confirmations SET finalization_summary_json=? "
                "WHERE finalization_job_id=? AND result_trip_version_id=?",
                (json.dumps(summary, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                 job_id, result_trip_version_id),
            )

    def _prepare(self, job: Job) -> FinalizationIntent:
        with self.database.transaction() as connection:
            intent = self._load_intent(connection, job.id, job.target_id)
            if intent.result_trip_version_id:
                return intent
            connection.execute(
                "UPDATE hotel_shortlist_confirmations SET finalization_status='processing',"
                "finalization_error_code=NULL WHERE id=? AND result_trip_version_id IS NULL",
                (intent.confirmation_id,),
            )
        return intent

    def _commit(self, job: Job, prior: FinalizationIntent, result: FinalizationResult):
        with self.database.transaction() as connection:
            intent = self._load_intent(connection, job.id, job.target_id)
            if intent.result_trip_version_id:
                return None
            if (
                intent.trip_version_id != prior.trip_version_id
                or intent.plan_hash != prior.plan_hash
                or intent.shortlist_id != prior.shortlist_id
                or intent.selected_candidate_id != prior.selected_candidate_id
                or intent.hotel != prior.hotel
                or intent.input_fingerprint != prior.input_fingerprint
            ):
                raise FinalizationStaleError("finalization_stale", "酒店最终行程输入已变化")
            try:
                snapshot = self.trips.create_finalized_child_version_in_connection(
                    connection, intent.trip_id,
                    expected_version_id=intent.trip_version_id,
                    expected_plan_hash=intent.plan_hash,
                    plan=result.plan,
                    job_id=job.id,
                )
            except TripVersionConflictError as exc:
                raise FinalizationStaleError("finalization_stale", "行程版本已变化，未创建最终行程") from exc
            restaurant_report = list(result.restaurant_report)
            summary = json.dumps({
                "change_summary": result.output.change_summary,
                "hotel_return_explanation": result.output.hotel_return_explanation,
                "daily_explanations": [day.explanation for day in result.output.days],
            "restaurant": {
                "run_id": prior.restaurant_run_id,
                "status": self._restaurant_summary_status(result.plan, restaurant_report),
                "external_calls": sum(
                    int(item.get("route_calls", 0) or 0)
                    for item in restaurant_report
                ),
                "external_call_limit": self.restaurant_max_external_calls,
                "anchors": restaurant_report,
            },
            }, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            updated = connection.execute(
                "UPDATE hotel_shortlist_confirmations SET result_trip_version_id=?,"
                "finalization_status='succeeded',finalization_error_code=NULL,"
                "finalization_summary_json=? WHERE id=? AND result_trip_version_id IS NULL",
                (snapshot.version_id, summary, intent.confirmation_id),
            )
            if updated.rowcount != 1:
                raise FinalizationStaleError("finalization_stale", "最终酒店确认状态已变化")
            return snapshot

    @staticmethod
    def _restaurant_summary_status(plan: TripPlan, report: list[dict]) -> str:
        light_reports = [item for item in report if item.get("kind") == "meal_option"]
        strict_reports = [item for item in report if item.get("anchor_id")]
        breakfast_reports = [item for item in report if item.get("kind") == "breakfast_hint"]

        if not light_reports:
            # Keep the historical strict-anchor status contract independent
            # from the newer meal-sized candidate coverage contract.
            if strict_reports:
                return (
                    "partial" if any(item.get("status") == "omitted" for item in strict_reports)
                    else "ready" if any(item.get("status") == "included" for item in strict_reports)
                    else "absent"
                )
            return "partial" if breakfast_reports else "absent"

        slot_names: dict[tuple[int, str], set[str]] = {}
        for day_index, day in enumerate(plan.days):
            for segment in ("lunch", "dinner"):
                slot_names[(day_index, segment)] = {
                    meal.name.strip() for meal in day.meals
                    if meal.type == segment and meal.name.strip()
                }
        positioned: dict[tuple[int, str], set[str]] = {}
        for item in report:
            if item.get("status") != "included":
                continue
            try:
                pointer = str(item.get("day_pointer") or "")
                day_index = int(pointer.strip("/").split("/")[-1])
                segment = str(item.get("meal_segment") or "")
                key = (day_index, segment)
                if key not in slot_names:
                    continue
            except (TypeError, ValueError):
                continue
            name = str(item.get("display_name") or "").strip()
            if not name:
                continue
            if item.get("kind") == "meal_option":
                fit_status = (item.get("location_fit") or {}).get("status")
                if fit_status in {"near", "possible"}:
                    positioned.setdefault(key, set()).add(name)
            elif item.get("anchor_id") and int(item.get("route_calls", 0) or 0) > 0:
                positioned.setdefault(key, set()).add(name)

        insufficient = any(
            len(names) < 2 or len(names.intersection(positioned.get(key, set()))) < 2
            for key, names in slot_names.items()
        )
        return "partial" if insufficient else "ready"

    def _load_intent(self, connection, job_id: str, batch_id: str) -> FinalizationIntent:
        row = connection.execute(
            """SELECT j.id AS job_id,j.target_id,
                      c.id AS confirmation_id,c.selected_candidate_id,c.result_trip_version_id,
                      c.finalization_status,c.finalization_job_id,
                      v.id AS shortlist_id,v.candidate_digest,v.config_snapshot AS shortlist_config,
                      b.status AS batch_status,b.name_confirmation_hash,b.enrichment_digest,
                      b.enrichment_job_id,b.query_context_json,
                      s.trip_id,s.trip_version_id,s.transportation,
                      s.config_snapshot AS session_config,
                      t.current_version_id,
                      tv.plan_hash,tv.plan_json,tv.city AS trip_city,
                      e.candidate_id AS entry_candidate_id,e.property_id,
                      cnd.batch_id AS candidate_batch_id,cnd.status AS candidate_status,cnd.version AS candidate_version,
                      p.city AS property_city,p.canonical_name,p.canonical_address,p.longitude,p.latitude,
                      p.resolution_status
                 FROM jobs j
                 JOIN hotel_list_batches b ON b.id=j.target_id
                 JOIN hotel_shortlist_confirmations c ON c.finalization_job_id=j.id
                 JOIN hotel_shortlist_versions v ON v.id=c.shortlist_version_id
                 JOIN hotel_search_sessions s ON s.id=b.session_id
                 JOIN trips t ON t.id=s.trip_id
                 JOIN trip_versions tv ON tv.id=s.trip_version_id
                 JOIN hotel_shortlist_entries e ON e.shortlist_version_id=v.id AND e.candidate_id=c.selected_candidate_id
                 JOIN hotel_list_candidates cnd ON cnd.id=e.candidate_id
                 JOIN hotel_properties p ON p.id=e.property_id
                WHERE j.id=? AND j.target_kind='hotel_list_batch' AND j.job_type='hotel_itinerary_finalize'
                  AND b.id=? AND v.batch_id=b.id AND cnd.property_id=e.property_id""",
            (job_id, batch_id),
        ).fetchone()
        if row is None:
            raise FinalizationStaleError("finalization_intent_missing", "最终酒店确认任务已失效")
        if row["result_trip_version_id"]:
            return FinalizationIntent(
                row["job_id"], row["confirmation_id"], batch_id, row["shortlist_id"],
                row["trip_id"], row["trip_version_id"], row["plan_hash"],
                self._plan(row["plan_json"]), self._hotel(row), row["selected_candidate_id"],
                row["result_trip_version_id"], transportation=row["transportation"],
            )
        try:
            session_config = json.loads(row["session_config"] or "{}")
            shortlist_config = json.loads(row["shortlist_config"] or "{}")
            context = json.loads(row["query_context_json"] or "{}")
        except (TypeError, ValueError) as exc:
            raise FinalizationStaleError("finalization_intent_invalid", "最终酒店确认输入已损坏") from exc
        accepted_area = connection.execute(
            "SELECT id FROM hotel_recommended_areas WHERE session_id=(SELECT session_id FROM hotel_list_batches WHERE id=?) AND selection_status='accepted'",
            (batch_id,),
        ).fetchall()
        accepted_area_ids = context.get("accepted_area_ids")
        if (
            not session_config.get("thin_flow_compat")
            or row["current_version_id"] != row["trip_version_id"]
            or row["batch_status"] != "shortlist_ready"
            or not row["name_confirmation_hash"]
            or row["enrichment_digest"] != row["name_confirmation_hash"]
            or row["enrichment_job_id"] is None
            or shortlist_config.get("thin_flow") is not True
            or shortlist_config.get("input_names_digest") != row["name_confirmation_hash"]
            or row["finalization_job_id"] != job_id
            or row["candidate_batch_id"] != batch_id
            or row["candidate_status"] != "usable"
            or row["candidate_version"] != connection.execute(
                "SELECT MAX(version) FROM hotel_list_candidates WHERE batch_id=? AND logical_key=(SELECT logical_key FROM hotel_list_candidates WHERE id=?)",
                (batch_id, row["entry_candidate_id"]),
            ).fetchone()[0]
            or row["entry_candidate_id"] != row["selected_candidate_id"]
            or row["resolution_status"] != "resolved"
            or row["property_city"] != row["trip_city"]
            or row["longitude"] is None or row["latitude"] is None
            or not isinstance(accepted_area_ids, list)
            or len(accepted_area_ids) != 1
            or len(accepted_area) != 1
            or accepted_area_ids[0] != accepted_area[0]["id"]
        ):
            raise FinalizationStaleError("finalization_stale", "酒店或行程输入已变化，未创建最终行程")
        restaurant_run_id, restaurant_anchors = self._restaurant_intent(
            row["trip_id"], row["trip_version_id"], connection=connection
        )
        restaurant_options, breakfast_options = self._restaurant_options(
            row["trip_id"], row["trip_version_id"], connection=connection
        )
        input_fingerprint = json.dumps({
            "name_confirmation_hash": row["name_confirmation_hash"],
            "enrichment_digest": row["enrichment_digest"],
            "candidate_digest": row["candidate_digest"],
            "accepted_area_ids": accepted_area_ids,
            "transportation": row["transportation"],
            # The complete immutable restaurant snapshot is part of the
            # finalization CAS.  A run/choice id alone is not enough: the
            # selected day/meal, candidate identity, route evidence and
            # source can all affect the final TripVersion.
            "restaurant": {
                "run_id": restaurant_run_id,
                "anchors": restaurant_anchors,
                "meal_options": restaurant_options,
                "breakfast_options": breakfast_options,
            },
        }, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return FinalizationIntent(
            row["job_id"], row["confirmation_id"], batch_id, row["shortlist_id"],
            row["trip_id"], row["trip_version_id"], row["plan_hash"],
            self._plan(row["plan_json"]), self._hotel(row), row["selected_candidate_id"],
            None, input_fingerprint, restaurant_run_id, tuple(restaurant_anchors),
            tuple(restaurant_options), tuple(breakfast_options), row["transportation"],
        )

    def _restaurant_intent(
        self, trip_id: str, trip_version_id: str, *, connection=None
    ) -> tuple[str | None, list[dict]]:
        if self.restaurant_repository is None:
            return None, []
        reader = self.restaurant_repository.finalization_anchors
        kwargs = {"trip_id": trip_id, "trip_version_id": trip_version_id}
        # Keep small test/durable repository facades written before the
        # connection-aware API compatible while using the atomic path for the
        # production repository.
        if connection is not None and "connection" in inspect.signature(reader).parameters:
            kwargs["connection"] = connection
        snapshot = reader(**kwargs)
        return snapshot.get("run_id"), list(snapshot.get("anchors") or [])

    def _restaurant_options(
        self, trip_id: str, trip_version_id: str, *, connection=None
    ) -> tuple[list[dict], list[dict]]:
        if self.restaurant_repository is None:
            return [], []
        reader = getattr(self.restaurant_repository, "latest_meal_options", None)
        if not callable(reader):
            return [], []
        kwargs = {"trip_id": trip_id, "trip_version_id": trip_version_id}
        if connection is not None and "connection" in inspect.signature(reader).parameters:
            kwargs["connection"] = connection
        snapshot = reader(**kwargs)
        return list(snapshot.get("meal_options") or []), list(snapshot.get("breakfast_options") or [])

    def _recheck_restaurants(
        self,
        intent: FinalizationIntent,
        *,
        final_plan: TripPlan | None = None,
        anchors: Any | None = None,
    ) -> tuple[dict, ...]:
        # The database trigger already caps persisted anchors at three.  Keep
        # the same hard gate here for defensive callers and make excess
        # anchors visible as omissions instead of allowing them into the
        # final itinerary.
        final_plan = final_plan or intent.plan
        anchor_rows = [dict(item) for item in (intent.restaurant_anchors if anchors is None else anchors)]
        for anchor in anchor_rows[3:]:
            anchor["final_hotel_route_status"] = "unknown"
            anchor["final_hotel_route_reason"] = "restaurant_anchor_limit"
            anchor["final_hotel_route_calls"] = 0
        if not anchor_rows:
            return ()
        provider = self.restaurant_provider
        available = bool(
            provider is not None and callable(getattr(provider, "route", None))
            and self._provider_configured(provider)
        )
        calls_left = self.restaurant_max_external_calls
        for index, anchor in enumerate(anchor_rows[:3]):
            candidate = anchor.get("candidate") or {}
            if (
                not isinstance(candidate, Mapping)
                or candidate.get("source_kind") == "planner_meal"
                or candidate.get("resolution_status") != "resolved"
                or not candidate.get("location")
            ):
                anchor["final_hotel_route_status"] = "unknown"
                anchor["final_hotel_route_reason"] = "restaurant_identity_invalid"
                anchor["final_hotel_route_calls"] = 0
                continue
            if not available:
                anchor["final_hotel_route_status"] = "unknown"
                anchor["final_hotel_route_reason"] = "final_hotel_route_unavailable"
                anchor["final_hotel_route_calls"] = 0
                continue
            if calls_left < 3:
                anchor["final_hotel_route_status"] = "unknown"
                anchor["final_hotel_route_reason"] = "final_hotel_route_budget_exhausted"
                anchor["final_hotel_route_calls"] = 0
                continue
            attempted = False
            try:
                day_index = int(str(anchor.get("day_pointer", "")).strip("/").split("/")[-1])
                day = final_plan.days[day_index]
                points = [item.location for item in day.attractions if item.location]
                if not points:
                    raise ValueError("final_hotel_route_destination_missing")
                meal_segment = str(anchor.get("meal_segment") or "")
                if meal_segment == "dinner":
                    # Dinner ends at the chosen hotel: the last attraction is
                    # the route origin, not the hotel.  This is deliberately
                    # symmetric with the stored restaurant research context.
                    origin, destination = points[-1], intent.hotel.location
                else:
                    # Lunch starts from the chosen hotel and continues to the
                    # day's first/midday attraction.  For a one-attraction
                    # day these are naturally the same point.
                    origin, destination = intent.hotel.location, points[0]
                location = Location.model_validate(candidate["location"])
                mode = "driving" if intent.transportation == "taxi" else "transit"
                attempted = True
                # RestaurantAmapProvider.route reserves and performs exactly
                # three calls: origin→restaurant, restaurant→destination and
                # the direct baseline.  Keep the accounting beside the
                # persisted summary even when one provider call fails.
                anchor["final_hotel_route_calls"] = 3
                route = provider.route(
                    origin, location, destination,
                    city=final_plan.city, mode=mode,
                )
                duration = getattr(route, "duration_seconds", None)
                if duration is None and isinstance(route, dict):
                    duration = route.get("duration_seconds", route.get("duration"))
                if duration is None:
                    raise ValueError("route_metrics_incomplete")
                anchor["final_hotel_route_status"] = "complete"
                anchor["final_hotel_route_detour_seconds"] = max(0, int(duration))
                anchor["final_hotel_route_source"] = getattr(route, "source_ref", None) or (route.get("source_ref") if isinstance(route, dict) else "amap:route")
                anchor["final_hotel_route_reason"] = None
            except Exception as exc:
                anchor["final_hotel_route_status"] = "unknown"
                anchor["final_hotel_route_reason"] = self._restaurant_route_error(exc)
            finally:
                if attempted:
                    calls_left -= 3
        return tuple(anchor_rows)

    @staticmethod
    def _provider_configured(provider: Any) -> bool:
        service = getattr(provider, "service", None)
        if service is None and hasattr(provider, "service"):
            return False
        return bool(getattr(service, "is_configured", True))

    @staticmethod
    def _restaurant_route_error(exc: Exception) -> str:
        value = str(exc)
        if value in {"amap_not_configured", "route_unavailable", "provider_failed", "provider_timeout"}:
            return "final_hotel_route_" + value.removeprefix("provider_")
        return "final_hotel_route_unavailable"

    @staticmethod
    def _plan(raw: str) -> TripPlan:
        try:
            return TripPlan.model_validate(json.loads(raw))
        except (TypeError, ValueError) as exc:
            raise FinalizationError("finalization_source_invalid", "固定行程版本数据无效") from exc

    @staticmethod
    def _hotel(row) -> Hotel:
        try:
            return Hotel(
                name=row["canonical_name"], address=row["canonical_address"] or "",
                location=Location(longitude=row["longitude"], latitude=row["latitude"]),
            )
        except (TypeError, ValueError) as exc:
            raise FinalizationError("finalization_hotel_invalid", "所选酒店事实无效") from exc

    def _record_failure(self, job: Job, exc: Exception) -> None:
        retryable = bool(getattr(exc, "retryable", False))
        final = not retryable or job.attempt_count >= job.max_attempts
        code = str(getattr(exc, "code", "finalization_failed"))
        message = str(exc) if isinstance(exc, FinalizationError) else "最终行程任务执行失败"
        with self.database.transaction() as connection:
            connection.execute(
                "UPDATE hotel_shortlist_confirmations SET finalization_status=?,"
                "finalization_error_code=? WHERE finalization_job_id=? AND result_trip_version_id IS NULL",
                ("failed" if final else "waiting", code[:100], job.id),
            )
