"""Reproducible hotel decision execution over pinned snapshots and Amap facts."""

from dataclasses import replace
from datetime import date, datetime, timezone
from hashlib import sha256
from fractions import Fraction
import json

from ..adapters.hotel.amap import HotelAmapError, HotelAmapProvider
from ..models.hotels import EvidenceField
from ..models.jobs import JobTargetKind, JobType
from ..models.schemas import Location
from ..repositories.hotel_decision_repository import HotelDecisionRepository
from ..repositories.hotel_property_repository import HotelPropertyRepository
from ..repositories.job_repository import Job
from .hotel_discovery_pipeline import ExternalCallBudget
from .hotel_rules import (
    HotelCandidateFacts,
    HotelRuleConfig,
    evaluate_candidate,
    select_candidate_slots,
    strict_rank,
)
from .knowledge_pipeline import PipelineError


class HotelDecisionPipeline:
    def __init__(
        self,
        repository: HotelDecisionRepository,
        properties: HotelPropertyRepository,
        amap: HotelAmapProvider,
    ) -> None:
        self.repository = repository
        self.properties = properties
        self.amap = amap

    async def process(self, job: Job) -> None:
        if job.target_kind != JobTargetKind.HOTEL_DECISION_RUN or job.job_type != JobType.HOTEL_DECIDE:
            raise PipelineError("hotel_job_target_invalid", "酒店决策任务非法", retryable=False)
        self.repository.mark_running(job.target_id)
        try:
            data = self.repository.load_pipeline_input(job.target_id)
            if self.repository.is_cancel_requested(job.target_id):
                self._save_cancelled(job.target_id)
                return
            run = data["run"]
            config_data = json.loads(run["config_snapshot"])
            config = HotelRuleConfig(
                metro_walk_max_meters=config_data.get("metro_walk_max_meters", 1000),
                new_window_years=config_data.get("new_window_years", 2),
                chain_window_years=config_data.get("chain_window_years", 3),
                maturity_days=config_data.get("maturity_days", 90),
                price_advantage=Fraction(str(config_data.get("price_advantage_ratio", 0.15))),
                commute_advantage=Fraction(str(config_data.get("commute_advantage_ratio", 0.20))),
                area_slack=Fraction(str(config_data.get("area_commute_slack_ratio", 0.15))),
                brand_allowlist=frozenset(config_data.get("brand_allowlist", []))
                or HotelRuleConfig().brand_allowlist,
            )
            budget = ExternalCallBudget(config_data.get("max_external_calls", 300))
            run_created = datetime.fromisoformat(run["created_at"])
            routes: list[dict] = []
            evaluated = []
            evidence_by_property: dict[str, list[str]] = {}
            for item in data["inputs"]:
                if self.repository.is_cancel_requested(job.target_id):
                    self._save_cancelled(job.target_id)
                    return
                fixed = json.loads(item["fixed_facts_json"])
                opening = self.properties.effective_evidence(
                    item["property_id"], EvidenceField.OPENING_DATE
                )
                brand = self.properties.effective_evidence(
                    item["property_id"], EvidenceField.BRAND_ID
                )
                evidence_by_property[item["property_id"]] = [
                    *opening.evidence_ids,
                    *brand.evidence_ids,
                ]
                comparable = self._price_group(fixed)
                base = HotelCandidateFacts(
                    property_id=item["property_id"],
                    snapshot_id=item["snapshot_id"],
                    pinned=True,
                    snapshot_confirmed=True,
                    snapshot_expires_at=datetime.fromisoformat(fixed["expires_at"]),
                    context_matches=fixed["context_hash"] == data["session_context_hash"],
                    availability=fixed["availability"],
                    property_resolved=item["resolution_status"] == "resolved",
                    property_city=item["city"],
                    trip_city=run["city"],
                    normalized_total_price_minor=fixed["normalized_total_price_minor"],
                    max_total_price_minor=run["max_total_price_minor"],
                    unresolved_core_issue=(
                        ("hotel_property", item["property_id"]) in data["open_issues"]
                        or ("hotel_offer_snapshot", item["snapshot_id"]) in data["open_issues"]
                    ),
                    route_complete=True,
                    transportation=run["transportation"],
                    metro_entrance_walk_meters=0 if run["transportation"] == "public_transit" else None,
                    total_commute_seconds=0,
                    worst_day_commute_seconds=0,
                    total_transfer_count=0 if run["transportation"] == "public_transit" else None,
                    area_id=item.get("area_id"),
                    price_comparable_group=comparable,
                    check_in_date=date.fromisoformat(fixed["check_in_date"]),
                    opening_value=opening.value,
                    opening_precision=opening.precision,
                    opening_status=opening.status,
                    brand_id=brand.value,
                    brand_confirmed=brand.status == "confirmed",
                )
                provisional = evaluate_candidate(base, run_created_at=run_created, config=config)
                if provisional.eligibility != "eligible":
                    evaluated.append(provisional)
                    continue
                metrics, candidate_routes = await self._route_candidate(
                    item, data["plan"], run["city"], run["transportation"], budget
                )
                routes.extend(candidate_routes)
                final_facts = replace(base, **metrics)
                evaluated.append(
                    evaluate_candidate(final_facts, run_created_at=run_created, config=config)
                )

            ranked = strict_rank(evaluated)
            accepted = set(json.loads(run["accepted_area_ids_json"]))
            selected = select_candidate_slots(ranked, accepted_area_ids=accepted, config=config)
            selected_by_property = {item.facts.property_id: item for item in selected}
            rank_by_property = {item.facts.property_id: item for item in ranked}
            candidate_rows = []
            for item in evaluated:
                effective = selected_by_property.get(item.facts.property_id) or rank_by_property.get(item.facts.property_id) or item
                candidate_rows.append(self._candidate_row(effective, evidence_by_property[item.facts.property_id]))
            eligible_count = len(ranked)
            route_unknown = sum(item.eligibility == "route_unknown" for item in evaluated)
            status = "failed" if eligible_count == 0 else ("partial" if route_unknown else "completed")
            summary = {
                "eligible_count": eligible_count,
                "selected_count": len(selected),
                "route_unknown_count": route_unknown,
                "external_calls": budget.used,
                "no_solution_reason": "hotel_no_eligible_candidates" if eligible_count == 0 else None,
                "departure_calculation": self._departure_summary(data["context"], config_data),
            }
            self.repository.save_result(
                job.target_id,
                status=status,
                routes=routes,
                candidates=candidate_rows,
                summary=summary,
            )
        except HotelAmapError as exc:
            self.repository.mark_failed(job.target_id, exc.code, str(exc))
            raise PipelineError(exc.code, str(exc), retryable=exc.retryable) from exc
        except PipelineError:
            raise
        except Exception as exc:
            self.repository.mark_failed(
                job.target_id, "hotel_pipeline_failed", "酒店决策处理失败"
            )
            raise PipelineError(
                "hotel_pipeline_failed", "酒店决策处理失败", retryable=False
            ) from exc

    async def _route_candidate(
        self,
        item: dict,
        plan: dict,
        city: str,
        transportation: str,
        budget: ExternalCallBudget,
    ) -> tuple[dict, list[dict]]:
        if item["longitude"] is None or item["latitude"] is None:
            return {"route_complete": False}, []
        hotel = Location(longitude=item["longitude"], latitude=item["latitude"])
        routes: list[dict] = []
        metro_walk: int | None = None
        if transportation == "public_transit":
            try:
                budget.consume()
                entrances = await self.amap.nearby_metro_entrances(
                    hotel, radius_meters=3000, limit=20
                )
            except HotelAmapError as exc:
                if exc.code == "hotel_external_budget_exhausted":
                    raise
                return {"route_complete": False, "metro_entrance_walk_meters": None}, routes
            walking = []
            for entrance in entrances:
                try:
                    budget.consume()
                    route = await self.amap.route(hotel, entrance.location, city=city, mode="walking")
                except HotelAmapError:
                    continue
                walking.append((route.distance_meters, entrance.poi_id, entrance, route))
            if not walking:
                return {"route_complete": False, "metro_entrance_walk_meters": None}, routes
            distance, poi_id, entrance, route = min(walking, key=lambda value: (value[0], value[1]))
            metro_walk = distance
            routes.append(
                self._route_row(
                    item["property_id"], f"metro:{poi_id}", "metro", None,
                    item["canonical_name"], entrance.name, "walking", route,
                    f"amap:route:metro:{poi_id}",
                )
            )
        total = 0
        transfers = 0
        daily: dict[str, int] = {}
        mode = "transit" if transportation == "public_transit" else "driving"
        stored_mode = "public_transit" if transportation == "public_transit" else "taxi"
        for day in plan.get("days", []):
            located = [entry for entry in day.get("attractions", []) if entry.get("location")]
            if not located:
                return {"route_complete": False, "metro_entrance_walk_meters": metro_walk}, routes
            trip_date = day["date"]
            legs = [
                ("outbound", hotel, Location.model_validate(located[0]["location"]), item["canonical_name"], located[0]["name"]),
                ("return", Location.model_validate(located[-1]["location"]), hotel, located[-1]["name"], item["canonical_name"]),
            ]
            for direction, origin, destination, origin_name, destination_name in legs:
                try:
                    budget.consume()
                    route = await self.amap.route(origin, destination, city=city, mode=mode)
                except HotelAmapError:
                    return {"route_complete": False, "metro_entrance_walk_meters": metro_walk}, routes
                total += route.duration_seconds
                transfers += route.transfer_count
                daily[trip_date] = daily.get(trip_date, 0) + route.duration_seconds
                routes.append(
                    self._route_row(
                        item["property_id"], f"{direction}:{trip_date}", direction,
                        trip_date, origin_name, destination_name, stored_mode, route,
                        f"amap:route:{direction}:{trip_date}",
                    )
                )
        if not daily:
            return {"route_complete": False, "metro_entrance_walk_meters": metro_walk}, routes
        return {
            "route_complete": True,
            "metro_entrance_walk_meters": metro_walk,
            "total_commute_seconds": total,
            "worst_day_commute_seconds": max(daily.values()),
            "total_transfer_count": transfers if transportation == "public_transit" else None,
        }, routes

    @staticmethod
    def _route_row(property_id, leg_key, direction, trip_date, origin_name, destination_name, mode, route, source_ref):
        return {
            "property_id": property_id,
            "leg_key": leg_key,
            "direction": direction,
            "trip_date": trip_date,
            "origin_name": origin_name,
            "destination_name": destination_name,
            "route_mode": mode,
            "distance_meters": route.distance_meters,
            "duration_seconds": route.duration_seconds,
            "walking_distance_meters": route.walking_distance_meters,
            "transfer_count": route.transfer_count,
            "source_ref": source_ref,
            "captured_at": datetime.now(timezone.utc).isoformat(),
        }

    @staticmethod
    def _price_group(fixed: dict) -> str:
        comparable = {
            key: fixed[key]
            for key in (
                "check_in_date", "check_out_date", "adults", "children", "rooms",
                "currency", "price_scope", "tax_status",
            )
        }
        return sha256(
            json.dumps(comparable, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

    @staticmethod
    def _candidate_row(candidate, evidence_ids: list[str]) -> dict:
        facts = candidate.facts
        tradeoff = ",".join(candidate.alternative_dimensions)
        explanation = (
            f"资格：{candidate.eligibility}；新酒店层：{candidate.newness_tier}；"
            f"全程通勤：{facts.total_commute_seconds if facts.total_commute_seconds is not None else '未知'} 秒"
        )
        if tradeoff:
            explanation += f"；差异优势：{tradeoff}"
        return {
            "property_id": facts.property_id,
            "snapshot_id": facts.snapshot_id,
            "eligibility": candidate.eligibility,
            "reasons": list(candidate.reasons),
            "newness_tier": candidate.newness_tier,
            "opening_status": candidate.opening_status,
            "maturity_risk": candidate.maturity_risk,
            "total_commute_seconds": facts.total_commute_seconds,
            "worst_day_commute_seconds": facts.worst_day_commute_seconds,
            "total_transfer_count": facts.total_transfer_count,
            "metro_entrance_walk_meters": facts.metro_entrance_walk_meters,
            "normalized_total_price_minor": facts.normalized_total_price_minor,
            "comparable_group": facts.price_comparable_group,
            "strict_rank": candidate.strict_rank,
            "slot": candidate.slot,
            "alternative_dimensions": list(candidate.alternative_dimensions),
            "alternative_score": float(candidate.alternative_score) if candidate.alternative_score is not None else None,
            "explanation": explanation,
            "evidence_ids": evidence_ids,
            "fixed_facts": {
                "property_id": facts.property_id,
                "area_id": facts.area_id,
                "opening_date_conservative": candidate.opening_date_conservative.isoformat() if candidate.opening_date_conservative else None,
            },
        }

    @staticmethod
    def _departure_summary(context: dict, config: dict) -> dict | None:
        departure = context.get("departure")
        if not departure or not config.get("include_departure_calculation"):
            return None
        defaults = {
            "domestic_flight": 120,
            "international_flight": 180,
            "train": 60,
        }
        buffer_minutes = departure.get("arrival_buffer_minutes") or defaults[departure["kind"]]
        return {
            "terminal_name": departure["terminal_name"],
            "departure_at": departure["departure_at"],
            "arrival_buffer_minutes": buffer_minutes,
            "route_status": "not_calculated",
            "recommendation": None,
        }

    def _save_cancelled(self, run_id: str) -> None:
        self.repository.save_result(
            run_id,
            status="cancelled",
            routes=[],
            candidates=[],
            summary={"cancelled": True},
        )
