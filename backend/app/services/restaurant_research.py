"""Worker-facing orchestration for trusted restaurant recommendations."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import inspect
import json
import uuid
from typing import Any, Mapping

from ..adapters.restaurant.amap import RestaurantAmapProvider
from ..models.jobs import JobTargetKind, JobType
from ..models.restaurant import MealOptionBatch
from ..models.schemas import Location
from ..repositories.job_repository import Job
from ..repositories.restaurant_repository import RestaurantRepository
from ..repositories.trip_repository import TripRepository
from ..services.entity_resolution import normalize_name
from .knowledge_pipeline import PipelineError
from .restaurant_pipeline import RestaurantPipeline
from .restaurant_knowledge_roles import coalesce_exact_knowledge, restaurant_role
from .restaurant_meal_allocation import (
    allocate_meal_options as allocate_shared_meal_options,
    point_to_segment_distance,
)
from .restaurant_research_sources import (
    CallBudget,
    DayContext,
    append_attempt,
    build_day_contexts,
    collect_density,
    invoke,
    provider_configured,
    provider_has,
    route_distance,
    route_duration,
    route_entries,
    route_source,
    resolve_candidate,
)


class RestaurantResearchPipeline:
    """Read effective knowledge, verify it with AMap, then persist one run."""

    ROUTE_CALLS = 3
    DENSITY_CALLS = 2
    MEAL_NEAR_METERS = 2000
    MEAL_MAX_STRAIGHT_METERS = 5000

    def __init__(
        self,
        repository: RestaurantRepository,
        trips: TripRepository,
        provider: RestaurantAmapProvider,
        *,
        max_external_calls: int = 120,
        max_recall: int = 30,
        area_radius_meters: int = 800,
        area_min_pois: int = 3,
        extraction_model: Any | None = None,
        meal_projector: Any | None = None,
    ) -> None:
        self.repository = repository
        self.trips = trips
        self.provider = provider
        self.max_external_calls = max(1, int(max_external_calls))
        self.max_recall = max(1, int(max_recall))
        self.area_radius_meters = max(300, int(area_radius_meters))
        self.area_min_pois = max(1, int(area_min_pois))
        self.extraction_model = extraction_model
        self.meal_projector = meal_projector

    async def process(self, job: Job) -> None:
        await asyncio.to_thread(self.run, job)

    def run(self, job: Job) -> None:
        if job.target_kind != JobTargetKind.RESTAURANT_RUN or job.job_type != JobType.RESTAURANT_RESEARCH:
            raise PipelineError("restaurant_job_target_invalid", "餐厅研究任务非法", retryable=False)
        if not job.lease_owner:
            raise PipelineError("restaurant_job_lease_missing", "餐厅研究任务租约无效", retryable=False)
        lease_guard = (job.id, job.lease_owner, job.attempt_count)
        run = self.repository.get_run(job.target_id)
        if run is None:
            raise PipelineError("restaurant_run_not_found", "餐厅研究任务不存在", retryable=False)
        if run["status"] in {"ready", "partial"}:
            if self.meal_projector is not None:
                self.meal_projector.project_ready_run(
                    run["id"], job_id=job.id, lease_guard=lease_guard,
                )
            return
        if run["status"] in {"failed", "cancelled", "stale"}:
            return
        if not self.repository.mark_running(job.target_id, lease_guard=lease_guard):
            # Only the current non-expired lease may resume an interrupted
            # running row. A stale owner must not change it or publish output.
            return
        run = self.repository.get_run(job.target_id) or run
        try:
            snapshot = self.trips.get_version(run["trip_id"], run["trip_version_id"])
            if snapshot is None or snapshot.plan_hash != run["plan_hash"] or not self._current_version(run):
                self.repository.save_status(
                    job.target_id, status="stale", summary={"reason": "trip_version_changed"},
                    error_code="trip_version_changed", lease_guard=lease_guard,
                )
                return
            if (run.get("config") or {}).get("mode") == "meal_options_v1":
                result = self._research_light(snapshot.plan, run)
            else:
                result = self._research(snapshot.plan, run)
            saved = self.repository.save_result(job.target_id, **result, lease_guard=lease_guard)
            if not saved:
                if self.repository.job_cancel_requested(job.target_id, lease_guard):
                    raise PipelineError("job_cancelled", "餐厅研究任务已取消", retryable=False)
                return
        except PipelineError:
            raise
        except Exception as exc:
            self.repository.save_status(
                job.target_id, status="failed", summary={"reason": "research_failed"},
                error_code="restaurant_research_failed", error_message="餐厅核查失败",
                lease_guard=lease_guard,
            )
            raise PipelineError("restaurant_research_failed", "餐厅核查失败", retryable=False) from exc
        if self.meal_projector is not None:
            self.meal_projector.project_ready_run(
                run["id"], job_id=job.id, lease_guard=lease_guard,
            )

    def _research(self, plan: Any, run: dict) -> dict[str, Any]:
        budget = self._budget(run)
        attempts: list[dict] = []
        general_issues: list[dict] = []
        contexts, skeleton_issues = build_day_contexts(plan)
        general_issues.extend(skeleton_issues)
        candidates, considered = self._candidates(plan.city, run["id"], self._recall_limit(run))
        resolved, identity_issues = self._resolve_candidates(candidates, plan.city, budget, attempts)
        review_issues = identity_issues
        route_metrics = self._route_candidates(resolved, contexts, plan.city, budget, attempts)
        density, density_issues = collect_density(
            self.provider, contexts, candidates, budget, attempts,
            radius_meters=self.area_radius_meters, min_pois=self.area_min_pois,
            max_calls=self.DENSITY_CALLS,
        )
        general_issues.extend(density_issues)
        days = [
            {
                "day_pointer": context.pointer, "label": context.label,
                "midday_center": context.lunch_destination.model_dump(mode="json"),
                "evening_center": (context.dinner_destination or context.lunch_destination).model_dump(mode="json"),
            }
            for context in contexts
        ]
        for candidate in candidates:
            candidate.pop("_location", None)
        rules = RestaurantPipeline(
            max_external_calls=budget.limit, max_recall=self._recall_limit(run),
        ).plan(
            candidates=candidates, route_metrics=route_metrics, days=days,
            density=density, preferences=run.get("preferences") or {},
            external_calls=budget.used, cancelled=self._cancelled(run["id"]),
        )
        general_issues.extend({"code": code} for code in rules.issues)
        selected_ids = {anchor.candidate_id for anchor in rules.anchors}
        used_claim_ids = [
            claim["claim_id"]
            for candidate in candidates if candidate["id"] in selected_ids
            for claim in candidate.get("evidence", ()) if claim.get("claim_id")
        ]
        anchors = [
            {
                "candidate_id": anchor.candidate_id, "day_pointer": anchor.day_pointer,
                "meal_segment": anchor.meal_segment, "slot": anchor.slot,
                "detour_seconds": anchor.detour_seconds, "reason": anchor.reason,
                "risk": list(anchor.risks),
            }
            for anchor in rules.anchors
        ]
        areas = [
            {
                **area,
                "source_refs": density.get((area.get("day_pointer"), area.get("kind")), {}).get("source_refs", []),
            }
            for area in rules.areas
        ]
        knowledge = {
            "city": plan.city,
            "considered_claim_ids": list(dict.fromkeys(item["claim_id"] for item in considered)),
            "considered": considered[: self._recall_limit(run) * 20],
            "used_claim_ids": list(dict.fromkeys(used_claim_ids)),
            "used_candidate_ids": sorted(selected_ids),
        }
        summary = self._summary(candidates, route_metrics, density, anchors, areas, budget, general_issues, review_issues, knowledge)
        status = "cancelled" if self._cancelled(run["id"]) else rules.status
        return {
            "candidates": candidates, "route_metrics": route_metrics,
            "anchors": anchors, "areas": areas, "source_attempts": attempts,
            "review_issues": review_issues, "knowledge_snapshot": knowledge,
            "summary": summary, "status": status,
            "error_code": None if status != "failed" else "restaurant_research_failed",
        }

    def _research_light(self, plan: Any, run: dict) -> dict[str, Any]:
        """Build meal-sized options without turning restaurants into hotels.

        The legacy tables remain the compatibility projection.  New options
        are stored in ``restaurant_runs.summary_json`` so their richer source
        and verification vocabulary does not require changing the old
        ``restaurant_candidates.source_kind`` CHECK constraint.
        """

        budget = self._budget(run)
        attempts: list[dict] = []
        issues: list[dict] = []
        contexts, skeleton_issues = build_day_contexts(plan)
        issues.extend(skeleton_issues)
        trip_hotel = self._trip_hotel_context(plan)
        candidates, considered = self._candidates(
            plan.city, run["id"], self._recall_limit(run), include_location_only=True,
        )
        knowledge = self._light_knowledge(candidates)
        llm_options, llm_issue = self._llm_meal_options(
            plan, contexts, knowledge, run.get("preferences") or {}, attempts,
            trip_hotel=trip_hotel,
        )
        if llm_issue:
            issues.append({"code": llm_issue})

        slot_candidates: dict[tuple[str, str], list[dict]] = {}
        unverified_dropped = 0
        verification_cache: dict[str, tuple[str, list[Any], str | None]] = {}
        verified_pool: dict[str, dict] = {}
        proposed_count = 0
        verified_count = 0
        knowledge_soft_kept = 0
        knowledge_by_name = {
            normalize_name(item.get("display_name", "")): item
            for item in knowledge
            if normalize_name(item.get("display_name", ""))
        }
        llm_by_slot: dict[tuple[str, str], list[dict]] = {}
        for item in llm_options:
            item = self._merge_llm_knowledge(item, knowledge_by_name)
            key = (item["day_pointer"], item["meal_segment"])
            llm_by_slot.setdefault(key, []).append(item)

        llm_valid = self.extraction_model is not None and llm_issue is None
        knowledge_cursor = 0

        # Always offer both lunch and dinner around the day skeleton.  If a
        # day has only one attraction, dinner falls back to that same area.
        slots = []
        for context in contexts:
            slots.append((context.pointer, "lunch", context.lunch_destination))
            slots.append((context.pointer, "dinner", context.dinner_destination or context.lunch_destination))

        for day_pointer, meal_segment, _center in slots:
            if llm_valid:
                # A valid model response is already slot-scoped.  Do not
                # prepend the entire knowledge pool: doing so mechanically
                # repeats the same restaurants on every day.
                selected = self._slot_candidates(
                    sorted(
                        llm_by_slot.get((day_pointer, meal_segment), []),
                        key=lambda item: item.get("source_kind") != "local_knowledge",
                    )
                )
            else:
                # Only an unavailable/invalid model response may use the
                # deterministic knowledge fallback.  A cursor gives each
                # slot a different slice and global_names caps one appearance
                # of a concrete name for the whole trip.
                selected, knowledge_cursor = self._fallback_knowledge_options(
                    knowledge, knowledge_cursor
                )
                selected = [
                    {**item, "day_pointer": day_pointer, "meal_segment": meal_segment}
                    for item in selected
                ]
            proposed_count += len(selected)
            verified_candidates: list[dict] = []
            for candidate in selected:
                if not self._is_meal_place(candidate, []):
                    continue
                normalized = normalize_name(candidate["display_name"])
                if normalized not in verification_cache:
                    verification_cache[normalized] = self._verify_light_option(
                        candidate, plan.city, budget, attempts
                    )
                verification, rows, _failure = verification_cache[normalized]
                option = dict(candidate)
                option["verification_status"] = verification
                option["amap_poi_id"] = None
                option["address"] = None
                option["_poi_points"] = [
                    poi.location.model_dump(mode="json")
                    for poi in rows if getattr(poi, "location", None) is not None
                ]
                if verification == "exact_poi" and rows:
                    poi = rows[0]
                    option["amap_poi_id"] = getattr(poi, "poi_id", None)
                    option["address"] = getattr(poi, "address", None)
                    option["location"] = poi.location.model_dump(mode="json")
                    option["area_label"] = (
                        getattr(poi, "address", "")
                        or option.get("area_label")
                        or "区域待确认"
                    )
                if not self._is_meal_place(candidate, rows):
                    continue
                if verification == "unverified":
                    if option.get("source_kind") != "local_knowledge" or not option.get("claim_ids"):
                        # Model-only names still require an AMap dining POI.
                        unverified_dropped += 1
                        continue
                    # The user's source is useful as a soft recommendation,
                    # but an unmatched provider name must never inherit a
                    # guessed branch, address, or POI identity.  A model-only
                    # area is not evidence for the source's location.
                    option["area_label"] = (
                        option.get("knowledge_area_label")
                        if option.get("knowledge_area_evidence")
                        else "区域待确认"
                    ) or "区域待确认"
                    knowledge_soft_kept += 1
                else:
                    verified_count += 1
                option = self._project_verified_option(option, verification)
                verified_candidates.append(option)
                # This pool also includes disclosed, unverified local
                # knowledge; the per-name reuse ceiling still applies.
                verified_pool.setdefault(normalized, option)
            slot_candidates[(day_pointer, meal_segment)] = verified_candidates

        # Allocate only after all bounded verification calls have finished.
        # Every meal gets a chance at its first and second option before any
        # early meal can consume scarce reuse capacity for a third option.
        hotel_location = (
            Location.model_validate(trip_hotel["location"])
            if trip_hotel and trip_hotel.get("location") else None
        )
        options = self._allocate_meal_options(
            slot_candidates, verified_pool, slots, hotel_location=hotel_location,
        )
        used_claim_ids = list(dict.fromkeys(
            claim_id for option in options for claim_id in (option.get("claim_ids") or [])
        ))

        meal_counts = {
            f"{day_pointer}:{meal_segment}": sum(
                1 for item in options
                if item.get("day_pointer") == day_pointer and item.get("meal_segment") == meal_segment
            )
            for day_pointer, meal_segment, _ in slots
        }
        located_counts = {
            f"{day_pointer}:{meal_segment}": sum(
                1 for item in options
                if item.get("day_pointer") == day_pointer
                and item.get("meal_segment") == meal_segment
                and (item.get("location_fit") or {}).get("status") in {"near", "possible"}
            )
            for day_pointer, meal_segment, _ in slots
        }
        if any(count < 2 for count in meal_counts.values()):
            issues.append({"code": "meal_options_partial"})
        if any(count < 2 for count in located_counts.values()):
            issues.append({"code": "meal_location_unverified"})
        if not options:
            issues.append({"code": "meal_options_empty"})

        # Reflect exact POI identity back into the old candidate projection,
        # while leaving LLM-only options solely in the summary snapshot.
        by_name = {normalize_name(item["display_name"]): item for item in options}
        for candidate in candidates:
            option = by_name.get(normalize_name(candidate.get("display_name", "")))
            if not option:
                continue
            if option.get("verification_status") == "exact_poi":
                candidate.update({
                    "property_id": option.get("amap_poi_id"),
                    "amap_poi_id": option.get("amap_poi_id"),
                    "address": option.get("address"),
                    "resolution_status": "resolved",
                    "eligibility": "eligible",
                })
            elif option.get("verification_status") == "brand_area":
                candidate["resolution_status"] = "review_required"

        breakfast_themes = (
            "豆花或面食", "包点或粥", "米线或油茶",
        )
        breakfast_hints = [
            {
                "day_pointer": context.pointer,
                "meal_segment": "breakfast",
                "display_name": f"酒店附近早餐：{breakfast_themes[index % len(breakfast_themes)]}",
                "cuisine_type": "早餐",
                "source_kind": "system_rule",
                "source_ref": "rule:hotel-nearby-breakfast",
                "verification_status": "unverified",
                "amap_poi_id": None,
                "address": None,
                "area_label": "最终酒店附近",
                "reason": "早餐品类轮换建议；酒店确定后在附近就近选择，不提前锁定具体门店",
                "risks": ["仅为品类建议，附近是否有售及营业情况需临行确认"],
            }
            for index, context in enumerate(contexts)
        ]
        summary = {
            "mode": "meal_options_v1",
            "meal_options": options,
            "breakfast_options": breakfast_hints,
            "trip_hotel_context": trip_hotel,
            "dinner_return_geometry": (
                "straight_line_from_last_attraction_to_trip_hotel_not_a_route"
                if trip_hotel and trip_hotel.get("location") else None
            ),
            "meal_option_counts": meal_counts,
            "meal_location_checked_counts": located_counts,
            "meal_option_status": "partial" if any(
                count < 2 for count in (*meal_counts.values(), *located_counts.values())
            ) else "ready",
            "candidate_count": len(candidates),
            "knowledge_considered": len({item["claim_id"] for item in considered}),
            "knowledge_used": len(used_claim_ids),
            "llm_candidates": len(llm_options),
            "proposed_candidates": proposed_count,
            "verified_candidates": verified_count,
            "knowledge_soft_kept": knowledge_soft_kept,
            "unverified_dropped": unverified_dropped,
            "llm_calls": 1 if self.extraction_model is not None else 0,
            "poi_calls": budget.used,
            "external_calls": budget.used,
            "issues": list(dict.fromkeys(item["code"] for item in issues if item.get("code"))),
            "metrics": {
                "llm_calls": 1 if self.extraction_model is not None else 0,
                "poi_calls": budget.used,
                "knowledge_candidates": len(knowledge),
                "llm_candidates": len(llm_options),
                "proposed_candidates": proposed_count,
                "verified_candidates": verified_count,
                "knowledge_soft_kept": knowledge_soft_kept,
                "unverified_dropped": unverified_dropped,
                "meal_counts": meal_counts,
                "meal_location_checked_counts": located_counts,
            },
        }
        knowledge_snapshot = {
            "city": plan.city,
            "considered_claim_ids": list(dict.fromkeys(item["claim_id"] for item in considered)),
            "considered": considered[: self._recall_limit(run) * 20],
            "used_claim_ids": used_claim_ids,
            "used_candidate_ids": [
                candidate["id"] for candidate in candidates
                if any(
                    claim.get("claim_id") in used_claim_ids
                    for claim in candidate.get("evidence") or []
                )
            ],
        }
        status = "cancelled" if self._cancelled(run["id"]) else (
            "partial" if any(item.get("code") for item in issues) else "ready"
        )
        return {
            "candidates": candidates,
            "route_metrics": [],
            "anchors": [],
            "areas": [],
            "source_attempts": attempts,
            "review_issues": [],
            "knowledge_snapshot": knowledge_snapshot,
            "summary": summary,
            "status": status,
            "error_code": None,
        }

    @staticmethod
    def _light_knowledge(candidates: list[dict]) -> list[dict]:
        result: list[dict] = []
        recommendation_signals = {
            "recommendation_reason", "recommended_dish", "suitable_scene",
            "taste", "atmosphere", "queue_experience", "pitfall_tip",
        }
        for candidate in candidates:
            signals = candidate.get("knowledge_signals") or {}
            def signal(*keys: str) -> str:
                for key in keys:
                    value = signals.get(key)
                    if isinstance(value, list) and value:
                        value = value[0]
                    if value not in (None, ""):
                        return str(value)[:120]
                return ""
            # ``taste`` and ``recommended_dish`` are useful reasons, but their
            # values are often full sentences or dish names rather than a
            # cuisine category.  Do not leak those long claims into the UI's
            # type tag; only explicit category fields are trusted here.
            cuisine = signal("cuisine_type", "cuisine", "dish_type")
            if not cuisine:
                cuisine = RestaurantResearchPipeline._infer_cuisine(candidate.get("display_name", ""))
            area = RestaurantResearchPipeline._clean_area_label(
                signal("area_label", "area", "location", "address", "business_district")
            )
            has_area = bool(area)
            reason = signal("recommendation_reason", "suitable_scene", "atmosphere", "recommended_dish")
            claims = candidate.get("evidence") or []
            discovery_only = not any(
                claim.get("predicate") in recommendation_signals for claim in claims
            )
            if discovery_only:
                clue = signal("location_description", "transport_suggestion")
                reason = "资料仅提供位置/交通线索，未提供明确口碑评价"
                if clue:
                    reason += f"：{clue[:100]}"
            elif not reason and claims:
                reason = str((claims[0].get("snapshot") or {}).get("evidence_text") or "本地知识推荐")[:160]
            result.append({
                "display_name": candidate.get("display_name", ""),
                "cuisine_type": cuisine or "本地特色",
                "knowledge_cuisine_type": signal("cuisine_type", "cuisine", "dish_type", "recommended_dish", "taste"),
                "role": restaurant_role(
                    candidate.get("display_name", ""),
                    cuisine_labels=(
                        cuisine, signal("cuisine_type", "cuisine", "dish_type", "recommended_dish", "taste"),
                    ),
                ),
                "area_label": area or "区域待确认",
                "reason": reason or "本地知识推荐；动态信息需临行确认",
                "source_kind": "local_knowledge",
                "source_ref": candidate.get("source_ref") or "knowledge",
                "source_refs": [candidate.get("source_ref")] if candidate.get("source_ref") else [],
                "claim_ids": [item.get("claim_id") for item in claims if item.get("claim_id")],
                "knowledge_related": has_area,
                "area_evidence": has_area,
                "knowledge_discovery_only": discovery_only,
            })
        return coalesce_exact_knowledge(result)

    @staticmethod
    def _infer_cuisine(name: str) -> str:
        value = str(name or "")
        for token, label in (("火锅", "火锅"), ("小面", "重庆小面"), ("酸辣粉", "酸辣粉"), ("烧烤", "烧烤"), ("串串", "串串"), ("抄手", "抄手"), ("江湖菜", "江湖菜"), ("茶", "饮品")):
            if token in value:
                return label
        return "本地特色"

    @staticmethod
    def _is_meal_place(option: dict, rows: list[Any]) -> bool:
        """Exclude only provider/knowledge roles known to be non-meal."""

        role = restaurant_role(
            str(option.get("display_name") or ""),
            cuisine_labels=(
                option.get("cuisine_type"), option.get("knowledge_cuisine_type"),
            ),
            poi_categories=[getattr(row, "category", "") or "" for row in rows],
        )
        return role not in {"drink", "snack"}

    @staticmethod
    def _clean_area_label(value: object) -> str:
        label = str(value or "").strip()
        if label in {"当天景点附近", "景点附近", "附近", "区域待确认"}:
            return ""
        return label[:120]

    @staticmethod
    def _trip_hotel_context(plan: Any) -> dict[str, Any] | None:
        """Return a hotel only when every day agrees on one trip-plan hotel.

        This is location context from the saved plan, not independent proof
        that the hotel or its transport routes were verified.  Conflicting or
        incomplete daily hotel identities leave the legacy attraction-only
        planning path intact.
        """

        days = list(getattr(plan, "days", ()) or ())
        if not days:
            return None
        hotels = [getattr(day, "hotel", None) for day in days]
        if any(hotel is None for hotel in hotels):
            return None

        def field(hotel: Any, name: str) -> Any:
            return hotel.get(name) if isinstance(hotel, Mapping) else getattr(hotel, name, None)

        names = [str(field(hotel, "name") or "").strip() for hotel in hotels]
        normalized_names = {normalize_name(name) for name in names if name}
        if len(normalized_names) != 1 or any(not name for name in names):
            return None

        points: list[Location | None] = []
        for hotel in hotels:
            raw = field(hotel, "location")
            if raw is None:
                points.append(None)
                continue
            try:
                points.append(Location.model_validate(raw))
            except (TypeError, ValueError):
                return None
        location = None
        if all(point is not None for point in points):
            signatures = {
                (round(point.longitude, 6), round(point.latitude, 6))
                for point in points if point is not None
            }
            if len(signatures) != 1:
                return None
            location = points[0].model_dump(mode="json") if points[0] else None

        return {
            "name": names[0],
            "location": location,
            "source": "trip_plan.hotel",
            "confirmation": "plan_context_only",
        }

    def _llm_meal_options(
        self, plan: Any, contexts: list[DayContext], knowledge: list[dict],
        preferences: dict, attempts: list[dict], *, trip_hotel: dict | None = None,
    ) -> tuple[list[dict], str | None]:
        if self.extraction_model is None:
            self._append_llm_attempt(attempts, "not_configured", "extraction_model_missing")
            return [], "llm_not_configured"
        skeleton = []
        for context in contexts:
            day = next((item for item in plan.days if f"/days/{item.day_index}" == context.pointer), None)
            attractions = []
            last_attraction = None
            if day is not None:
                attractions = [
                    {"name": item.name, "location": item.location.model_dump(mode="json")}
                    for item in day.attractions[:8]
                ]
                if day.attractions:
                    item = day.attractions[-1]
                    last_attraction = {
                        "name": item.name,
                        "location": item.location.model_dump(mode="json"),
                    }
            return_direction = None
            if last_attraction and trip_hotel and trip_hotel.get("location"):
                return_direction = {
                    "from_last_attraction": last_attraction,
                    "to_trip_hotel": {
                        "name": trip_hotel["name"],
                        "location": trip_hotel["location"],
                    },
                    "geometry": "straight_line_direction_only_not_a_road_route",
                }
            skeleton.append({
                "day_pointer": context.pointer,
                "date": context.label,
                "attractions": attractions,
                "dinner_return_direction": return_direction,
            })
        payload = {
            "skeleton": skeleton,
            "trip_hotel": trip_hotel,
            "preferences": {key: preferences.get(key) for key in ("dietary_restrictions", "preferred_tags", "avoid_tags", "party_size")},
            "knowledge_candidates": [
                {key: item.get(key) for key in (
                    "display_name", "cuisine_type", "knowledge_cuisine_type", "role",
                    "area_label", "reason", "source_ref", "source_refs",
                    "knowledge_discovery_only",
                )}
                for item in knowledge[: self.max_recall]
            ],
        }
        schema = json.dumps(MealOptionBatch.model_json_schema(), ensure_ascii=False)
        prompt = (
            "为旅行行程补充轻量餐厅候选。只输出符合 JSON_SCHEMA 的 JSON。"
            "每个午餐/晚餐餐次先提出 3～4 个内部候选（系统核验后最终展示 2～3 个）；"
            "优先使用 KNOWLEDGE_CANDIDATES 中适合午晚餐的具体店铺，同一餐可选多个不同的知识候选，"
            "仅在适合该餐的本地知识不足时才用城市常识补充；不要机械复制到所有餐次。"
            "饮品、甜点和单一菜品不是午晚餐的具体店铺，不得用它们凑数。"
            "knowledge_discovery_only=true 的资料只是店名及位置线索，不代表有口碑好评；"
            "不确定具体分店时只提出品牌，不要虚构分店后缀；"
            "午餐优先参考当天景点区域；晚餐可选择行程酒店附近、最后景点周边，或最后景点到酒店的回程方向区域，不必固定最后景点。"
            "酒店只作为当前行程提供的位置上下文；回程方向是直线粗略提示，不代表实际道路/步行/公交路线已核查。"
            "酒店或坐标缺失时不要推测酒店或回程方向。并按适合餐次的街区给出 area_label；尽量让 cuisine_type 多样。"
            "不得声称营业、价格、排队或预约事实；不要生成早餐具体店名。"
            "day_pointer 和 meal_segment 必须来自 SKELETON，不能新增日期。"
            f"\nJSON_SCHEMA:\n{schema}\nINPUT:\n{json.dumps(payload, ensure_ascii=False, sort_keys=True)}"
        )
        try:
            raw = self.extraction_model.complete(prompt)
            if inspect.isawaitable(raw):
                raw = asyncio.run(raw)
            parsed = MealOptionBatch.model_validate(json.loads(raw))
        except Exception:
            self._append_llm_attempt(attempts, "failed", "llm_schema_invalid")
            return [], "llm_schema_invalid"
        self._append_llm_attempt(attempts, "succeeded", None)
        return [item.model_dump(mode="json") | {
            "source_kind": "llm", "source_ref": "llm:meal-options",
            "claim_ids": [], "knowledge_related": False,
        } for item in parsed.options], None

    @staticmethod
    def _append_llm_attempt(attempts: list[dict], status: str, error: str | None) -> None:
        now = datetime.now(timezone.utc).isoformat()
        attempts.append({
            "provider": "llm", "purpose": "meal_options", "target_ref": "meal-options",
            "status": status, "attempt_no": 1, "error_code": error,
            "started_at": now, "finished_at": now,
        })

    @staticmethod
    def _slot_candidates(candidates: list[dict]) -> list[dict]:
        """Keep up to four distinct proposals before provider verification."""

        result: list[dict] = []
        names: set[str] = set()
        for item in candidates:
            name = normalize_name(item.get("display_name", ""))
            if not name or name in names:
                continue
            names.add(name)
            result.append(item)
            if len(result) >= 4:
                break
        return result

    @staticmethod
    def _fallback_knowledge_options(
        knowledge: list[dict], cursor: int
    ) -> tuple[list[dict], int]:
        """Rotate concrete knowledge candidates across slots.

        Global reuse is decided after provider verification, so a candidate
        that was verified but not selected can serve as a later backup.
        """

        if not knowledge:
            return [], cursor
        selected: list[dict] = []
        used_types: set[str] = set()
        scanned = 0
        size = len(knowledge)
        while scanned < size and len(selected) < 3:
            item = knowledge[cursor % size]
            cursor += 1
            scanned += 1
            name = normalize_name(item.get("display_name", ""))
            cuisine = str(item.get("cuisine_type") or "本地特色").strip().casefold()
            if not name or cuisine in used_types:
                continue
            selected.append({
                **item,
            })
            used_types.add(cuisine)
        return selected, cursor

    @staticmethod
    def _project_verified_option(option: dict, verification: str) -> dict:
        """Apply conservative reason/risk copy after POI verification."""

        result = dict(option)
        risks = list(result.get("risks") or [])
        source_kind = result.get("source_kind")
        if source_kind == "llm":
            if verification == "exact_poi":
                result["reason"] = (
                    "模型补充，高德已确认同城餐饮 POI；距离与营业信息请临行确认"
                )
            else:
                result["reason"] = (
                    "模型补充；高德确认同城餐饮品牌/区域，具体分店与距离请临行确认"
                )
        if source_kind == "local_knowledge" and verification == "unverified":
            lead = "本地资料仅提及该店" if result.get("knowledge_discovery_only") else "本地资料推荐"
            risks.append(f"{lead}；高德未确认具体门店，位置与分店需临行核对")
        if source_kind == "local_knowledge" and result.get("knowledge_discovery_only"):
            risks.append("资料仅提供位置/交通线索，未提供明确口碑评价")
        if verification == "brand_area":
            risks.append("建议区域，具体分店待确认")
        risks.append("营业、排队、价格和预约信息需临行确认")
        result["risks"] = list(dict.fromkeys(risks))
        return result

    @staticmethod
    def _point_to_segment_distance(point: dict, start: Location, end: Location) -> float:
        """Compatibility wrapper for the shared coarse geometry helper."""
        return point_to_segment_distance(point, start, end)

    @staticmethod
    def _allocate_meal_options(
        slot_candidates: dict[tuple[str, str], list[dict]],
        verified_pool: dict[str, dict],
        slots: list[tuple],
        *, hotel_location: Location | None = None,
    ) -> list[dict]:
        """Compatibility wrapper; research and finalization share one allocator."""
        return allocate_shared_meal_options(
            slot_candidates, verified_pool, slots,
            hotel_location=hotel_location,
            near_meters=RestaurantResearchPipeline.MEAL_NEAR_METERS,
            max_straight_meters=RestaurantResearchPipeline.MEAL_MAX_STRAIGHT_METERS,
            max_reuse=2,
        )

    @staticmethod
    def _merge_llm_knowledge(item: dict, knowledge_by_name: dict[str, dict]) -> dict:
        """Attribute an LLM-selected known name back to local knowledge."""

        normalized = normalize_name(item.get("display_name", ""))
        knowledge = knowledge_by_name.get(normalized)
        if knowledge is None:
            area_label = RestaurantResearchPipeline._clean_area_label(item.get("area_label"))
            return {
                **item,
                "area_label": area_label or "区域待确认",
                "area_evidence": bool(area_label),
            }
        llm_area = RestaurantResearchPipeline._clean_area_label(item.get("area_label"))
        area_label = llm_area or (
            knowledge.get("area_label") if knowledge.get("area_evidence") else "区域待确认"
        )
        return {
            **item,
            "source_kind": "local_knowledge",
            "source_ref": knowledge.get("source_ref") or item.get("source_ref"),
            "source_refs": list(knowledge.get("source_refs") or []),
            "claim_ids": list(knowledge.get("claim_ids") or []),
            "reason": knowledge.get("reason") or item.get("reason") or "本地知识推荐",
            "cuisine_type": item.get("cuisine_type") or knowledge.get("cuisine_type") or "本地特色",
            "area_label": area_label,
            "knowledge_related": bool(knowledge.get("knowledge_related")),
            "area_evidence": bool(llm_area or knowledge.get("area_evidence")),
            "knowledge_discovery_only": bool(knowledge.get("knowledge_discovery_only")),
            "knowledge_cuisine_type": knowledge.get("knowledge_cuisine_type"),
            "role": knowledge.get("role") or item.get("role"),
            "knowledge_area_label": knowledge.get("area_label") if knowledge.get("area_evidence") else None,
            "knowledge_area_evidence": bool(knowledge.get("area_evidence")),
        }

    def _verify_light_option(
        self, option: dict, city: str, budget: CallBudget, attempts: list[dict]
    ) -> tuple[str, list[Any], str | None]:
        candidate = {
            "id": f"meal:{normalize_name(option.get('display_name', ''))}",
            "display_name": option.get("display_name", ""),
        }
        if not self._provider_available("resolve"):
            reason = "amap_not_configured" if provider_has(self.provider, "resolve") else "provider_capability_missing:resolve"
            append_attempt(attempts, "resolve", candidate, "not_configured", reason)
            return "unverified", [], reason
        status, rows, failure = resolve_candidate(self.provider, candidate, city, budget, attempts)
        if status == "resolved" and rows:
            return "exact_poi", rows, None
        if status == "review_required" and rows:
            return "brand_area", rows, "amap_brand_multiple_branches"
        return "unverified", [], failure or "amap_poi_not_found"

    def _candidates(
        self, city: str, run_id: str, limit: int, *, include_location_only: bool = False,
    ) -> tuple[list[dict], list[dict]]:
        candidates: list[dict] = []
        considered: list[dict] = []
        profiles = (
            self.repository.recall(city=city, limit=limit, include_location_only=True)
            if include_location_only else self.repository.recall(city=city, limit=limit)
        )
        for profile in profiles:
            entity_id = str(getattr(profile, "entity_id", ""))
            if not entity_id:
                continue
            claims = []
            for claim in getattr(profile, "claims", ()):
                evidence = str(claim.evidence_text)[:240]
                considered.append({
                    "claim_id": claim.claim_id, "entity_id": claim.entity_id,
                    "entity_name": claim.entity_name, "predicate": claim.predicate,
                    "evidence_text": evidence, "source_url": claim.source_url,
                })
                claims.append({
                    "predicate": claim.predicate, "value": claim.value,
                    "claim_id": claim.claim_id, "source_kind": "knowledge_claim",
                    "source_ref": claim.source_url, "confirmed_at": claim.confirmed_at,
                    "valid_until": claim.valid_until,
                    "snapshot": {"authority": "knowledge", "evidence_text": evidence},
                })
            candidate_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"restaurant:{run_id}:{entity_id}"))
            candidates.append({
                "id": candidate_id, "logical_key": f"knowledge:{entity_id}",
                "display_name": str(getattr(profile, "name", "")),
                "normalized_name": str(getattr(profile, "normalized_name", "")),
                "city": city, "source_kind": "knowledge", "source_ref": f"knowledge:{entity_id}",
                "knowledge_entity_id": entity_id, "knowledge_signals": getattr(profile, "signals", {}) or {},
                "dynamic_status": "unknown", "reservation_status": "unknown",
                "resolution_status": "unresolved", "eligibility": "property_unknown",
                "reasons": [], "evidence": claims,
            })
        return candidates, considered

    def _resolve_candidates(self, candidates: list[dict], city: str, budget: CallBudget,
                            attempts: list[dict]) -> tuple[list[dict], list[dict]]:
        resolved: list[dict] = []
        review_issues: list[dict] = []
        for candidate in candidates:
            if not self._provider_available("resolve"):
                reason = "amap_not_configured" if provider_has(self.provider, "resolve") else "provider_capability_missing:resolve"
                candidate["reasons"].append(reason)
                append_attempt(attempts, "resolve", candidate, "not_configured", reason)
                continue
            status, rows, failure = resolve_candidate(self.provider, candidate, city, budget, attempts)
            candidate["resolution_status"] = status
            if status == "resolved" and rows:
                poi = rows[0]
                candidate.update({
                    "property_id": poi.poi_id, "amap_poi_id": poi.poi_id,
                    "address": poi.address, "location": poi.location.model_dump(mode="json"),
                    "tel": poi.tel, "eligibility": "eligible", "_location": poi.location,
                })
                candidate["evidence"].append({
                    "predicate": "amap_poi_identity",
                    "value": {"id": poi.poi_id, "name": poi.name, "address": poi.address, "type": poi.category},
                    "source_kind": "amap", "source_ref": f"amap:poi:{poi.poi_id}",
                    "snapshot": {"authority": "amap", "source_ref": f"amap:poi:{poi.poi_id}"},
                })
                resolved.append(candidate)
                continue
            reason = "amap_name_ambiguous" if status == "review_required" else failure or "amap_poi_not_found"
            candidate["reasons"].append(reason)
            if status == "review_required":
                review_issues.append({
                    "target_kind": "property_match", "target_ref": candidate["id"],
                    "details": {"reason": reason, "candidate_id": candidate["id"]},
                })
        return resolved, review_issues

    def _route_candidates(self, candidates: list[dict], contexts: list[DayContext], city: str,
                          budget: CallBudget, attempts: list[dict]) -> list[dict]:
        metrics: list[dict] = []
        for candidate in candidates:
            complete = False
            for segment in route_entries(contexts):
                metric = {
                    "candidate_id": candidate["id"], "day_pointer": segment["day_pointer"],
                    "meal_segment": segment["meal_segment"], "origin_ref": segment["origin_ref"],
                    "destination_ref": segment["destination_ref"], "status": "unknown",
                    "source_ref": "amap:route",
                }
                if not self._provider_available("route"):
                    reason = "amap_not_configured" if provider_has(self.provider, "route") else "provider_capability_missing:route"
                    candidate["reasons"].append(reason)
                    append_attempt(attempts, "route", candidate, "not_configured", reason, segment["day_pointer"])
                    metrics.append(metric)
                    continue
                started = datetime.now(timezone.utc).isoformat()
                result, failure = invoke(
                    self.provider, budget, self.ROUTE_CALLS,
                    lambda segment=segment: self.provider.route(
                        segment["origin"], candidate["_location"], segment["destination"],
                        city=city, mode=segment["mode"],
                    ),
                )
                if result is None:
                    failure = failure or "route_unavailable"
                    candidate["reasons"].append(failure)
                    status = "rejected" if failure == "budget_exhausted" else "not_configured" if failure == "amap_not_configured" else "failed"
                    append_attempt(attempts, "route", candidate, status, failure, segment["day_pointer"], started)
                else:
                    duration = route_duration(result)
                    if duration is None:
                        failure = "route_metrics_incomplete"
                        candidate["reasons"].append(failure)
                        append_attempt(attempts, "route", candidate, "failed", failure, segment["day_pointer"], started)
                    else:
                        metric.update({
                            "detour_seconds": duration, "distance_meters": route_distance(result),
                            "status": "complete", "source_ref": route_source(result),
                            "captured_at": datetime.now(timezone.utc).isoformat(),
                        })
                        complete = True
                        append_attempt(attempts, "route", candidate, "succeeded", None, segment["day_pointer"], started)
                metrics.append(metric)
                if failure == "budget_exhausted":
                    break
            if not complete:
                candidate["eligibility"] = "route_unknown"
                if "route_unknown" not in candidate["reasons"]:
                    candidate["reasons"].append("route_unknown")
        return metrics

    def _summary(self, candidates: list[dict], metrics: list[dict], density: dict,
                 anchors: list[dict], areas: list[dict], budget: CallBudget,
                 general: list[dict], reviews: list[dict], knowledge: dict) -> dict:
        codes = [self._issue_code(item) for item in (*general, *reviews)]
        return {
            "candidate_count": len(candidates),
            "resolved_count": sum(item.get("resolution_status") == "resolved" for item in candidates),
            "ambiguous_count": sum(item.get("resolution_status") == "review_required" for item in candidates),
            "route_metric_count": len(metrics),
            "route_complete_count": sum(item.get("status") == "complete" for item in metrics),
            "density_count": len(density),
            "density_success_count": sum(item.get("nearby_poi_count", 0) >= self.area_min_pois for item in density.values()),
            "anchors": len(anchors), "areas": len(areas), "external_calls": budget.used,
            "issues": list(dict.fromkeys(code for code in codes if code)),
            "knowledge_considered": len(knowledge["considered_claim_ids"]),
            "knowledge_used": len(knowledge["used_claim_ids"]),
        }

    def _budget(self, run: dict) -> CallBudget:
        configured = (run.get("provider_budget") or {}).get("max_external_calls", self.max_external_calls)
        try:
            limit = min(self.max_external_calls, max(1, int(configured)))
        except (TypeError, ValueError):
            limit = self.max_external_calls
        if (run.get("config") or {}).get("mode") == "meal_options_v1":
            limit = min(limit, 24)
        return CallBudget(limit)

    def _recall_limit(self, run: dict) -> int:
        try:
            return max(1, min(100, int((run.get("config") or {}).get("max_recall", self.max_recall))))
        except (TypeError, ValueError):
            return self.max_recall

    def _provider_available(self, capability: str) -> bool:
        return provider_has(self.provider, capability) and provider_configured(self.provider)

    def _current_version(self, run: dict) -> bool:
        with self.repository.database.connect() as connection:
            row = connection.execute("SELECT current_version_id FROM trips WHERE id=?", (run["trip_id"],)).fetchone()
        return row is not None and row["current_version_id"] == run["trip_version_id"]

    def _cancelled(self, run_id: str) -> bool:
        current = self.repository.get_run(run_id)
        return bool(current and current.get("cancel_requested"))

    @staticmethod
    def _issue_code(item: dict) -> str | None:
        if item.get("code"):
            return str(item["code"])
        details = item.get("details")
        return str(details["reason"]) if isinstance(details, dict) and details.get("reason") else None
