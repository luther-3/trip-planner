"""Small compatibility facade for the skeleton-first hotel workflow.

The facade deliberately projects the existing hotel tables instead of creating a
second hotel data model.  It is the only place where the thin UI is allowed to
see workflow state; the older list/detail endpoints remain untouched.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
import json
import re
import uuid
from hashlib import sha256
from typing import Any

from pydantic import ValidationError

from ..db import Database
from ..models.hotels import HotelSearchContext, TransportPreference
from ..models.hotel_lists import (
    HotelListQueryContext,
    HotelRankingPreference,
    effective_hotel_ranking_preference,
)
from ..models.schemas import TripPlan
from ..models.jobs import JobTargetKind, JobType
from ..repositories.job_repository import JobRepository
from ..repositories.hotel_session_repository import HotelSessionError, HotelSessionRepository
from ..repositories.trip_repository import SCHEMA_VERSION, TripRepository


class HotelFinalSelectionError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ThinHotelFlow:
    session_id: str
    trip_id: str
    trip_version_id: str
    status: str
    reused: bool


_ROAD_REQUEST_PREFERENCES = frozenset({
    "自驾", "驾车", "开车", "drive", "driving", "self-drive", "self drive",
    "taxi", "打车", "出租", "出租车", "网约车",
})
_LEGACY_CHINESE_ROAD_TOKENS = ("打车", "出租", "网约车", "自驾", "驾车", "开车")
_NON_ROAD_TRANSPORTATION_TOKENS = (
    "混合", "公交", "公共交通", "地铁", "轨道交通", "步行",
    "mixed", "hybrid", "walking", "walk", "transit", "subway", "metro",
)
_LEGACY_ENGLISH_ROAD_PATTERN = re.compile(
    r"(?<![a-z])(?:taxi|drive|driving|self[ -]drive)(?![a-z])"
)
_LEGACY_NEGATED_ROAD_PATTERN = re.compile(
    r"\b(?:not|no|without)\s+(?:self[ -])?(?:drive|driving|taxi)\b"
)
_LEGACY_CHINESE_NEGATION_TOKENS = (
    "不自驾", "非自驾", "不驾车", "非驾车", "不打车", "不用打车",
    "不需要打车", "无需打车", "不出租", "非出租",
)


def _is_explicit_road_transportation(value: Any) -> bool:
    normalized = str(value or "").strip().casefold()
    if (
        not normalized
        or any(token in normalized for token in _NON_ROAD_TRANSPORTATION_TOKENS)
        or any(token in normalized for token in _LEGACY_CHINESE_NEGATION_TOKENS)
        or _LEGACY_NEGATED_ROAD_PATTERN.search(normalized)
    ):
        return False
    return (
        any(token in normalized for token in _LEGACY_CHINESE_ROAD_TOKENS)
        or bool(_LEGACY_ENGLISH_ROAD_PATTERN.search(normalized))
    )


def _is_requested_road_preference(value: Any) -> bool:
    normalized = " ".join(str(value or "").casefold().split())
    return normalized in _ROAD_REQUEST_PREFERENCES


def _transportation(plan: Any, request_preference: Any | None = None) -> TransportPreference:
    # The original Home request is authoritative when available.  Unknown and
    # mixed preferences keep the existing public-transit compatibility behavior.
    if request_preference is not None:
        return (
            TransportPreference.TAXI
            if _is_requested_road_preference(request_preference)
            else TransportPreference.PUBLIC_TRANSIT
        )

    values = [str(getattr(day, "transportation", "") or "").strip() for day in getattr(plan, "days", [])]
    # Legacy versions have no request summary.  Infer driving only if every
    # day is explicitly road-only; a blank or mixed day must not imply taxi.
    if values and all(_is_explicit_road_transportation(value) for value in values):
        return TransportPreference.TAXI
    return TransportPreference.PUBLIC_TRANSIT


def compatibility_context(plan: Any) -> HotelSearchContext:
    """Build only schema-valid legacy values; none are thin-flow criteria."""
    start = date.fromisoformat(plan.start_date)
    end = date.fromisoformat(plan.end_date)
    return HotelSearchContext(
        check_in_date=start,
        check_out_date=end,
        adults=1,
        children=0,
        rooms=1,
        currency="CNY",
        max_total_price_minor=1,
        transportation=_transportation(plan),
        center_preference=False,
    )


def skeleton_summary(plan: Any) -> dict[str, Any]:
    attractions: list[dict[str, Any]] = []
    for day in plan.days:
        for item in day.attractions:
            attractions.append({
                "name": item.name,
                "address": item.address,
                "poi_id": item.poi_id or None,
                "location": item.location.model_dump(mode="json"),
                "day_index": day.day_index,
            })
    return {
        "city": plan.city,
        "start_date": plan.start_date,
        "end_date": plan.end_date,
        "day_count": len(plan.days),
        "attraction_count": len(attractions),
        "must_attractions": attractions,
        "optional_attractions": [],
        "compatibility_mode": True,
    }


STRATEGY_KINDS = ("central_convenience", "balanced", "value_potential")
STRATEGY_LABELS = {
    "central_convenience": "中心便利",
    "balanced": "均衡",
    "value_potential": "主城区价值型次中心",
}


def select_strategy_areas(raw_areas: list[dict[str, Any]], plan: Any) -> list[tuple[str, dict[str, Any]]]:
    """Select strategy roles from facts, independent of database row order."""
    if not raw_areas:
        return []
    # Batch 3 persists the role chosen from independent evidence.  Prefer it
    # over re-ranking the rows at presentation time; this keeps the role and
    # its provenance stable across refreshes and old UUID ordering.
    persisted: dict[str, dict[str, Any]] = {}
    for area in raw_areas:
        kind = (area.get("metrics") or {}).get("strategy_kind")
        if kind in STRATEGY_KINDS and kind not in persisted:
            persisted[kind] = area
    if persisted:
        return [(kind, persisted[kind]) for kind in STRATEGY_KINDS if kind in persisted]

    def key(area: dict[str, Any], fields: tuple[str, ...]) -> tuple[Any, ...]:
        metrics = area.get("metrics") or {}
        return tuple(2**31 if metrics.get(field) is None else float(metrics[field]) for field in fields) + (area.get("name", ""), area.get("id", ""))
    central = min(raw_areas, key=lambda area: key(area, ("total_transit_seconds", "worst_leg_seconds", "transfer_count")))
    selected: list[tuple[str, dict[str, Any]]] = [("central_convenience", central)]
    remaining = [area for area in raw_areas if area["id"] != central["id"]]
    if not remaining:
        return selected
    def geo_distance(area: dict[str, Any], other: dict[str, Any]) -> float:
        return (area["center_longitude"] - other["center_longitude"]) ** 2 + (area["center_latitude"] - other["center_latitude"]) ** 2
    balanced = min(remaining, key=lambda area: key(area, ("worst_leg_seconds", "transfer_count", "total_transit_seconds")))
    selected.append(("balanced", balanced))
    remaining = [area for area in remaining if area["id"] != balanced["id"] and geo_distance(area, balanced) >= 0.003 ** 2]
    coords = [a.location for day in plan.days for a in day.attractions if a.location]
    if not remaining or not coords:
        return selected
    cx = sum(point.longitude for point in coords) / len(coords)
    cy = sum(point.latitude for point in coords) / len(coords)
    def center_distance(area: dict[str, Any]) -> float:
        return (area["center_longitude"] - cx) ** 2 + (area["center_latitude"] - cy) ** 2
    central_total = float((central.get("metrics") or {}).get("total_transit_seconds", 0) or 0)
    def total_seconds(area: dict[str, Any]) -> float:
        value = (area.get("metrics") or {}).get("total_transit_seconds")
        return 2**31 if value is None else float(value)
    eligible = [area for area in remaining if center_distance(area) > max(center_distance(central) * 1.15, 1e-8) and total_seconds(area) <= max(central_total * 1.15, central_total + 900)]
    if eligible:
        selected.append(("value_potential", max(eligible, key=lambda area: (center_distance(area), area.get("name", ""), area.get("id", "")))))
    return selected


def strategy_projection(area: dict[str, Any], plan: Any, index: int, strategy_kind: str | None = None) -> dict[str, Any]:
    """Project one real route result into a user-facing strategy card."""
    kind = strategy_kind or STRATEGY_KINDS[min(index, len(STRATEGY_KINDS) - 1)]
    metrics = dict(area.get("metrics") or {})
    anchor_names: list[str] = list(metrics.get("benefit_attractions") or [])
    anchor_scores: list[tuple[float, str]] = []
    if not anchor_names:
        for day in plan.days:
            for attraction in day.attractions:
                if attraction.location:
                    dx = attraction.location.longitude - area["center_longitude"]
                    dy = attraction.location.latitude - area["center_latitude"]
                    anchor_scores.append((dx * dx + dy * dy, attraction.name))
        for _, name in sorted(anchor_scores)[:3]:
            if name not in anchor_names:
                anchor_names.append(name)
    commute = {
        key: metrics[key]
        for key in (
            "total_transit_seconds", "worst_leg_seconds", "transfer_count",
            "station_poi_id", "city_core_transit_seconds", "metro_walk_meters",
        )
        if key in metrics
    }
    metrics.update({
        "strategy_kind": kind,
        "strategy_label": STRATEGY_LABELS[kind],
        "benefit_attractions": anchor_names,
        "commute_facts": commute,
        "price_tendency_hypothesis": {
            "kind": "potentially_lower" if kind == "value_potential" else "potentially_higher" if kind == "central_convenience" else "mixed",
            "is_fact": False,
        },
        "llm_explanation": "deterministic_fallback",
    })
    return {
        "id": area["id"], "strategy_kind": kind,
        "title": STRATEGY_LABELS[kind], "name": area["name"],
        "search_text": area["name"],
        "selection_status": area["selection_status"],
        "center": {"longitude": area["center_longitude"], "latitude": area["center_latitude"]},
        "radius_meters": area["radius_meters"], "metrics": metrics,
        "explanation": explanation_for_strategy(kind, metrics, anchor_names),
    }


def explanation_for_strategy(kind: str, metrics: dict[str, Any], attractions: list[str]) -> str:
    names = "、".join(attractions) if attractions else "暂无明确利好景点"
    def duration(value: Any) -> str:
        return f"约 {round(float(value) / 60, 1)} 分钟" if value is not None else "暂无路线数值"
    total = duration(metrics.get("total_transit_seconds"))
    worst = duration(metrics.get("worst_leg_seconds"))
    transfers = str(metrics["transfer_count"]) if metrics.get("transfer_count") is not None else "暂无换乘数值"
    relative = metrics.get("relative_to_central") or {}
    extra_total = relative.get("extra_total_transit_seconds")
    extra_core = relative.get("extra_city_core_transit_seconds")
    relative_text = ""
    if extra_total is not None or extra_core is not None:
        pieces = []
        if extra_total is not None:
            pieces.append(f"总通勤较中心方案增加约 {round(float(extra_total) / 60, 1)} 分钟")
        if extra_core is not None:
            pieces.append(f"到城市核心增加约 {round(float(extra_core) / 60, 1)} 分钟")
        relative_text = "；" + "、".join(pieces)
    commercial = metrics.get("commercial_evidence") or {}
    commercial_text = ""
    if commercial:
        commercial_text = (
            f"商业/生活配套证据：商业 {commercial.get('commercial_count', 0)}、"
            f"餐饮 {commercial.get('dining_count', 0)}、酒店 {commercial.get('hotel_count', 0)} 个"
        )
    if kind == "central_convenience":
        return f"中心便利：总通勤 {total}，利好景点：{names}{relative_text}。{commercial_text}"
    if kind == "balanced":
        return f"均衡：最差单段 {worst}、预计换乘 {transfers} 次，利好景点：{names}{relative_text}。{commercial_text}"
    return f"主城区价值型次中心：仍通过主城区距离、公交、地铁和商业配套硬门；价格仅表示潜力假设，不是已验证价格。利好景点：{names}{relative_text}。{commercial_text}"


class HotelThinFlowService:
    def __init__(self, database: Database, trips: TripRepository, sessions: HotelSessionRepository, *, job_max_attempts: int = 2, restaurant_ensurer=None) -> None:
        self.database = database
        self.trips = trips
        self.sessions = sessions
        self.jobs = JobRepository(database)
        self.job_max_attempts = job_max_attempts
        self.restaurant_ensurer = restaurant_ensurer

    def create(self, trip_id: str, *, idempotency_key: str) -> ThinHotelFlow:
        snapshot = self.trips.get_current_snapshot(trip_id)
        if snapshot is None:
            raise HotelSessionError("trip_not_found", "行程不存在")
        context = self._existing_thin_context(snapshot, idempotency_key)
        if context is None:
            context = compatibility_context(snapshot.plan)
            if snapshot.planning_run_id:
                has_request_preference, request_transportation = (
                    self._planning_request_transportation(snapshot)
                )
                if has_request_preference:
                    context = context.model_copy(
                        update={"transportation": _transportation(snapshot.plan, request_transportation)}
                    )
        created = self.sessions.create(
            trip_id,
            context,
            idempotency_key=idempotency_key,
            # Thin flow always pins the then-current version.  A caller cannot
            # select an arbitrary historical version through this facade.
            trip_version_id=snapshot.version_id,
            config_snapshot={"thin_flow_compat": True, "criteria_source": "trip"},
        )
        if self.restaurant_ensurer is not None:
            # Compatibility backfill for TripVersions created before the
            # lightweight restaurant hook existed.  Restaurant failure must
            # not prevent the hotel flow from opening.
            self.restaurant_ensurer.ensure_snapshot(snapshot)
        return ThinHotelFlow(
            created.session_id, created.trip_id, created.trip_version_id,
            created.status, created.reused,
        )

    def _existing_thin_context(
        self, snapshot, idempotency_key: str,
    ) -> HotelSearchContext | None:
        key_hash = sha256(idempotency_key.encode("utf-8")).hexdigest()
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT trip_version_id,context_json,config_snapshot "
                "FROM hotel_search_sessions WHERE trip_id=? AND idempotency_key_hash=?",
                (snapshot.trip_id, key_hash),
            ).fetchone()
        if row is None or row["trip_version_id"] != snapshot.version_id:
            return None
        try:
            config = json.loads(row["config_snapshot"] or "{}")
            if not isinstance(config, dict) or config.get("thin_flow_compat") is not True:
                return None
            value = json.loads(row["context_json"])
            return HotelSearchContext.model_validate(value)
        except (TypeError, ValueError, ValidationError):
            return None

    def _planning_request_transportation(self, snapshot) -> tuple[bool, str | None]:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT trip_id,request_summary_json FROM planning_runs WHERE id=?",
                (snapshot.planning_run_id,),
            ).fetchone()
        if row is None or row["trip_id"] != snapshot.trip_id:
            return True, ""
        try:
            summary = json.loads(row["request_summary_json"])
        except (TypeError, ValueError):
            return True, ""
        if not isinstance(summary, dict):
            return True, ""
        if "transportation" not in summary:
            # An older otherwise-valid summary with no preference follows the
            # conservative legacy daily-text inference.
            return False, None
        # An explicitly empty/unknown preference is transit, not a missing key.
        return True, str(summary.get("transportation") or "")

    def detail(self, session_id: str) -> dict[str, Any] | None:
        detail = self.sessions.get_detail(session_id)
        if detail is None:
            return None
        context = detail.get("context")
        trip_id = detail["trip_id"]
        version_id = detail["trip_version_id"]
        snapshot = self.trips.get_version(trip_id, version_id)
        if snapshot is None:
            raise HotelSessionError("hotel_session_stale", "酒店流程绑定的行程版本不存在")
        current = self.trips.get_current_snapshot(trip_id)
        is_current = bool(current and current.version_id == version_id)
        with self.database.connect() as connection:
            batches = connection.execute(
                "SELECT * FROM hotel_list_batches WHERE session_id=? AND deleted_at IS NULL ORDER BY created_at DESC LIMIT 1",
                (session_id,),
            ).fetchone()
            names: list[dict[str, Any]] = []
            if batches is not None:
                rows = connection.execute(
                    """SELECT c.id,c.logical_key,c.version,c.data_json,c.status,c.resolution_status
                       FROM hotel_list_candidates c
                       WHERE c.batch_id=? AND c.status<>'excluded' AND c.version=(SELECT MAX(x.version) FROM hotel_list_candidates x WHERE x.batch_id=c.batch_id AND x.logical_key=c.logical_key)
                       ORDER BY COALESCE(json_extract(c.data_json,'$.first_seen_order'),json_extract(c.data_json,'$.card_order'),2147483647),c.logical_key""",
                    (batches["id"],),
                ).fetchall()
                for position, row in enumerate(rows):
                    try:
                        data = json.loads(row["data_json"])
                    except (TypeError, ValueError):
                        data = {}
                    names.append({
                        "id": row["id"], "logical_key": row["logical_key"],
                        "name": data.get("hotel_name", row["logical_key"]),
                        "position": position,
                        "card_order": data.get("first_seen_order", data.get("card_order")),
                        "visible_start_price_minor": data.get("visible_start_price_minor"),
                        "distance_text": data.get("distance_text"),
                        "opening_signal_text": data.get("opening_signal_text"),
                        "status": row["status"],
                    })
            batch = None
            shortlist = None
            enrichment_funnel = None
            enrichment_job = None
            processing_progress = None
            final_row = None
            finalization_committed = False
            finalization_result_invalid = False
            if batches is not None:
                slice_counts = {
                    row["status"]: row["count"]
                    for row in connection.execute(
                        "SELECT status,COUNT(*) AS count FROM hotel_list_slices WHERE batch_id=? GROUP BY status",
                        (batches["id"],),
                    ).fetchall()
                }
                process_job = connection.execute(
                    """SELECT id,status,error_code FROM jobs
                        WHERE target_kind='hotel_list_batch' AND target_id=?
                          AND job_type='hotel_list_process'
                        ORDER BY created_at DESC,id DESC LIMIT 1""",
                    (batches["id"],),
                ).fetchone()
                total_slices = sum(slice_counts.values())
                completed_slices = slice_counts.get("succeeded", 0)
                failed_slices = slice_counts.get("failed", 0)
                active_slices = slice_counts.get("processing", 0) if process_job and process_job["status"] == "leased" else 0
                pending_slices = max(0, total_slices - completed_slices - failed_slices - active_slices)
                process_job_status = process_job["status"] if process_job else None
                if process_job_status in {"queued", "retry_wait"}:
                    progress_status = "pending"
                elif process_job_status == "leased":
                    progress_status = "started"
                elif process_job_status == "failed":
                    progress_status = "error"
                elif process_job_status == "cancelled":
                    progress_status = "cancelled"
                elif process_job_status == "succeeded" and total_slices > 0 and pending_slices == 0:
                    progress_status = "partial" if failed_slices else "completed"
                elif process_job_status == "succeeded":
                    progress_status = "incomplete"
                else:
                    # Older batches may predate job tracking or have no slices;
                    # keep the state unknown instead of implying completion.
                    progress_status = "unknown"
                processing_progress = {
                    "total": total_slices,
                    "completed": completed_slices,
                    "failed": failed_slices,
                    "pending": pending_slices,
                    "active": active_slices,
                    "status": progress_status,
                    "job_id": process_job["id"] if process_job else None,
                    "job_status": process_job_status,
                    "error_code": process_job["error_code"] if process_job else None,
                }
                batch = {"id": batches["id"], "status": batches["status"],
                         "source_platform": batches["source_platform"],
                         "captured_at": batches["captured_at"],
                         "failure_code": batches["failure_code"],
                         "failure_message": batches["failure_message"],
                         "strategy_kind": batches["strategy_kind"] if "strategy_kind" in batches.keys() else None,
                         "strategy_area_id": batches["strategy_area_id"] if "strategy_area_id" in batches.keys() else None,
                         "name_confirmation_hash": batches["name_confirmation_hash"] if "name_confirmation_hash" in batches.keys() else None,
                         "enrichment_digest": batches["enrichment_digest"] if "enrichment_digest" in batches.keys() else None}
                try:
                    saved_context = json.loads(batches["query_context_json"] or "{}")
                    batch_ranking_preference = effective_hotel_ranking_preference(
                        saved_context, batch["strategy_kind"],
                    )
                except (TypeError, ValueError):
                    batch_ranking_preference = None
                batch["ranking_preference"] = batch_ranking_preference
                batch["processing_progress"] = processing_progress
                if "enrichment_job_id" in batches.keys() and batches["enrichment_job_id"]:
                    job = connection.execute(
                        "SELECT id,status,error_code FROM jobs WHERE id=? AND target_kind='hotel_list_batch' AND target_id=?",
                        (batches["enrichment_job_id"], batches["id"]),
                    ).fetchone()
                    if job is not None:
                        enrichment_job = {"status": job["status"], "error_code": job["error_code"]}
                version = connection.execute(
                    "SELECT * FROM hotel_shortlist_versions WHERE batch_id=? ORDER BY version DESC LIMIT 1",
                    (batches["id"],),
                ).fetchone()
                if version is not None:
                    try:
                        shortlist_config = json.loads(version["config_snapshot"] or "{}")
                    except (TypeError, ValueError):
                        shortlist_config = {}
                    snapshot_ranking_preference = shortlist_config.get(
                        "ranking_preference", shortlist_config.get("strategy_kind"),
                    )
                    # A previous name digest must never remain selectable
                    # while a newer enrichment run is still in progress.
                    if (
                        batches["status"] != "shortlist_ready"
                        or shortlist_config.get("thin_flow") is not True
                        or shortlist_config.get("input_names_digest") != batches["name_confirmation_hash"]
                        or batches["enrichment_digest"] != batches["name_confirmation_hash"]
                        or version["strategy_kind"] != batches["strategy_kind"]
                        or shortlist_config.get("strategy_kind") != batches["strategy_kind"]
                        or shortlist_config.get("strategy_area_id") != batches["strategy_area_id"]
                        or snapshot_ranking_preference != batch_ranking_preference
                        or enrichment_job is None
                        or enrichment_job["status"] in {"failed", "cancelled"}
                    ):
                        version = None
                    elif isinstance(shortlist_config.get("funnel"), dict):
                        enrichment_funnel = shortlist_config["funnel"]
                if version is not None:
                    entries = connection.execute(
                        """SELECT e.position,e.slot,e.candidate_id,e.reason_codes_json,e.metrics_json,c.data_json
                             FROM hotel_shortlist_entries e
                             JOIN hotel_list_candidates c ON c.id=e.candidate_id
                            WHERE e.shortlist_version_id=? ORDER BY e.position""",
                        (version["id"],),
                    ).fetchall()
                    candidates = []
                    for entry in entries[:5]:
                        data = json.loads(entry["data_json"] or "{}")
                        metrics = json.loads(entry["metrics_json"] or "{}")
                        codes = json.loads(entry["reason_codes_json"] or "[]")
                        reasons = []
                        metro = metrics.get("metro_walk_meters")
                        commute = metrics.get("total_commute_seconds")
                        opening_status = metrics.get("opening_status", "unknown")
                        opening_year = metrics.get("opening_year")
                        if "commute_core" in codes:
                            if batch_ranking_preference == "central_convenience":
                                reasons.append("通勤优先：主要按多日总通勤、最长一天及换乘排序")
                            elif batch_ranking_preference == "balanced":
                                reasons.append("均衡优先：主要看最长一天和换乘，再比较总通勤")
                            elif batch_ranking_preference == "value_potential":
                                reasons.append("低价优先下的交通候选补位")
                            else:
                                reasons.append("按旧版酒店排序规则排列")
                        elif "visible_price_advantage" in codes:
                            reasons.append("低价优先：使用同批次 OTA 列表起价排序（仅起价软信号，不代表品质或可订报价）")
                        elif "visible_opening_signal" in codes and opening_year:
                            reasons.append(f"已确认 {opening_year} 年开业，作为本次排序依据")
                        elif "visible_opening_signal" in codes:
                            reasons.append("有已确认的新开业信号，作为本次排序依据")
                        elif "core_backfill" in codes and batch_ranking_preference == "value_potential":
                            reasons.append("缺少已核实的新开业或列表起价信号，按原始顺序补位")
                        elif "core_backfill" in codes:
                            reasons.append("按当前排序后的稳定顺序补位")
                        if metro is not None:
                            reasons.append(f"最近地铁入口步行约 {metro} 米")
                        if commute is not None:
                            reasons.append(f"多日往返通勤约 {round(float(commute) / 60, 1)} 分钟")
                        if opening_status == "verified_new" and opening_year:
                            if not any("开业" in reason for reason in reasons):
                                reasons.append(f"已确认 {opening_year} 年开业")
                        elif opening_year:
                            reasons.append(f"已确认 {opening_year} 年开业（非新酒店优先层）")
                        else:
                            reasons.append("开业年份 unknown，不作为新酒店优先依据")
                        if metrics.get("maturity_risk"):
                            reasons.append("开业未满 90 天，存在磨合风险")
                        if metrics.get("list_starting_price_minor") is not None:
                            reasons.append("保留 OTA 列表起价作为软信号")
                        candidates.append({
                            "selection_token": entry["candidate_id"] if "candidate_id" in entry.keys() else None,
                            "position": entry["position"],
                            "name": data.get("hotel_name"),
                            "metrics": {key: metrics.get(key) for key in (
                                "total_commute_seconds", "worst_day_seconds", "transfer_count",
                                "metro_walk_meters", "opening_verified_new", "list_starting_price_minor",
                                "opening_year", "opening_status", "maturity_risk",
                            ) if key in metrics},
                            "reasons": reasons[:4],
                        })
                    shortlist = {
                        "id": version["id"],
                        "supersedes_id": version["supersedes_id"],
                        "strategy_kind": version["strategy_kind"],
                        "strategy_area_id": batches["strategy_area_id"],
                        "ranking_preference": snapshot_ranking_preference,
                        "digest": version["candidate_digest"],
                        "status": "ready", "candidates": candidates,
                        "funnel": enrichment_funnel,
                    }
                if enrichment_funnel is None and batches["failure_message"]:
                    try:
                        failure_payload = json.loads(batches["failure_message"])
                    except (TypeError, ValueError):
                        failure_payload = {}
                    if isinstance(failure_payload, dict) and isinstance(failure_payload.get("funnel"), dict):
                        enrichment_funnel = failure_payload["funnel"]
                final_row = connection.execute(
                    """SELECT c.id,c.selected_candidate_id,c.result_trip_version_id,
                              c.finalization_job_id,c.finalization_status,c.finalization_error_code,
                              c.finalization_summary_json,
                              j.status AS job_status,j.error_code AS job_error_code
                         FROM hotel_shortlist_confirmations c
                         LEFT JOIN jobs j ON j.id=c.finalization_job_id
                        WHERE c.shortlist_version_id=?""",
                    (version["id"],),
                ).fetchone() if version is not None else None
                if final_row is not None and final_row["result_trip_version_id"]:
                    # A non-empty confirmation pointer is not enough to claim
                    # success: verify the committed child belongs to this
                    # trip, directly descends from the pinned input version,
                    # and was created by this finalization job.
                    finalized_version = connection.execute(
                        "SELECT id FROM trip_versions WHERE id=? AND trip_id=? "
                        "AND parent_version_id=? AND created_by_job_id=?",
                        (final_row["result_trip_version_id"], trip_id, version_id,
                         final_row["finalization_job_id"]),
                    ).fetchone()
                    finalization_committed = finalized_version is not None
                    finalization_result_invalid = not finalization_committed
            final_selection = None
            finalization_job = None
            if final_row is not None and final_row["selected_candidate_id"]:
                try:
                    final_summary = json.loads(final_row["finalization_summary_json"] or "{}")
                except (TypeError, ValueError):
                    final_summary = {}
                if not isinstance(final_summary, dict):
                    final_summary = {}
                restaurant_summary = final_summary.get("restaurant")
                meal_followup = (
                    restaurant_summary.get("followup")
                    if isinstance(restaurant_summary, dict)
                    else None
                )
                final_selection = {
                    "status": (
                        "succeeded" if finalization_committed else
                        "failed" if finalization_result_invalid else
                        final_row["finalization_status"] or "waiting"
                    ),
                    "selection_token": final_row["selected_candidate_id"],
                    "result_trip_version_id": (
                        final_row["result_trip_version_id"] if finalization_committed else None
                    ),
                    "change_summary": final_summary.get("change_summary"),
                    "hotel_return_explanation": final_summary.get("hotel_return_explanation"),
                    "meal_followup": meal_followup,
                }
                if final_row["finalization_job_id"]:
                    finalization_job = {
                        "id": final_row["finalization_job_id"],
                        "status": final_row["job_status"] or final_row["finalization_status"] or "waiting",
                        "error_code": (
                            final_row["job_error_code"] or final_row["finalization_error_code"]
                            or ("finalization_result_unverified" if finalization_result_invalid else None)
                        ),
                    }
        meal_completion = {"status": "not_applicable", "run_id": None, "result_trip_version_id": None}
        if finalization_committed:
            meal_run = None
            if current is not None:
                with self.database.connect() as meal_connection:
                    meal_run = meal_connection.execute(
                        "SELECT id,status,summary_json,config_snapshot FROM restaurant_runs "
                        "WHERE trip_id=? AND trip_version_id=? ORDER BY created_at DESC LIMIT 1",
                        (trip_id, current.version_id),
                    ).fetchone()
            meal_summary = {}
            meal_config = {}
            if meal_run is not None:
                try:
                    meal_summary = json.loads(meal_run["summary_json"] or "{}")
                except (TypeError, ValueError):
                    meal_summary = {}
                try:
                    meal_config = json.loads(meal_run["config_snapshot"] or "{}")
                except (TypeError, ValueError):
                    meal_config = {}
            if not isinstance(meal_summary, dict):
                meal_summary = {}
            if not isinstance(meal_config, dict):
                meal_config = {}
            projection = meal_summary.get("meal_projection") or {}
            if not isinstance(projection, dict):
                projection = {}
            run_status = meal_run["status"] if meal_run is not None else None
            project_meals = bool(meal_config.get("project_meals"))
            projection_status = projection.get("status")
            followup = final_selection.get("meal_followup") if final_selection else None
            if meal_run is None and isinstance(followup, dict):
                followup_status = followup.get("status")
                if followup_status == "pending":
                    # A persisted run should always be readable by its id. If
                    # it is missing, do not present a phantom queued task.
                    followup_status = "failed"
                    error_code = "restaurant_run_missing"
                else:
                    error_code = followup.get("error_code")
                meal_completion = {
                    "status": followup_status,
                    "run_id": followup.get("run_id"),
                    "result_trip_version_id": current.version_id if current else final_selection.get("result_trip_version_id"),
                    "error_code": error_code,
                }
            elif project_meals and run_status in {"failed", "cancelled"}:
                meal_completion = {
                    "status": "failed", "run_id": meal_run["id"],
                    "result_trip_version_id": projection.get("result_trip_version_id"),
                    "error_code": projection.get("error_code") or meal_run["status"],
                }
            elif project_meals and run_status == "stale":
                meal_completion = {
                    "status": "stale", "run_id": meal_run["id"],
                    "result_trip_version_id": projection.get("result_trip_version_id"),
                    "error_code": projection.get("error_code"),
                }
            elif project_meals and projection_status == "failed":
                meal_completion = {
                    "status": "failed", "run_id": meal_run["id"],
                    "result_trip_version_id": projection.get("result_trip_version_id"),
                    "error_code": projection.get("error_code") or "meal_projection_failed",
                }
            elif project_meals and projection_status == "stale":
                meal_completion = {
                    "status": "stale", "run_id": meal_run["id"],
                    "result_trip_version_id": projection.get("result_trip_version_id"),
                    "error_code": projection.get("error_code"),
                }
            elif project_meals and projection_status == "ready":
                meal_completion = {
                    "status": "partial" if run_status == "partial" else "ready",
                    "run_id": meal_run["id"],
                    "result_trip_version_id": projection.get("result_trip_version_id"),
                }
            elif project_meals and (
                run_status in {"queued", "running"}
                or projection_status == "pending"
                or (run_status in {"ready", "partial"} and projection_status is None)
            ):
                # A finalizer can carry useful breakfast hints while the
                # restaurant worker is still filling lunch/dinner.  Keep the
                # active projection pending even when breakfast exists, but
                # only after terminal job/run states have had precedence.
                meal_completion = {
                    "status": "pending", "run_id": meal_run["id"],
                    "result_trip_version_id": projection.get("result_trip_version_id"),
                    "error_code": projection.get("error_code"),
                }
            else:
                meal_count = sum(len(day.meals) for day in current.plan.days) if current else 0
                meal_complete = bool(current) and all(
                    sum(meal.type == "breakfast" for meal in day.meals) >= 1
                    and sum(meal.type == "lunch" for meal in day.meals) >= 2
                    and sum(meal.type == "dinner" for meal in day.meals) >= 2
                    for day in current.plan.days
                )
                if meal_count:
                    meal_completion = {
                        "status": "ready" if meal_complete else "partial", "run_id": None,
                        "result_trip_version_id": current.version_id if current else None,
                    }
                elif current is not None:
                    if meal_run is None:
                        meal_completion = {
                            "status": "absent", "run_id": None,
                            "result_trip_version_id": current.version_id,
                        }
                    else:
                        meal_completion = {
                            "status": "failed" if run_status in {"failed", "cancelled"} else "partial",
                            "run_id": meal_run["id"],
                            "result_trip_version_id": projection.get("result_trip_version_id"),
                            "error_code": projection.get("error_code"),
                        }
        current_names_digest = sha256(json.dumps(
            [{"logical_key": item["logical_key"], "name": item["name"], "position": item["position"]} for item in names],
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")).hexdigest()
        transportation = context.get("transportation") if context else None
        if not transportation:
            transportation = _transportation(snapshot.plan).value
        selected_strategies = select_strategy_areas(detail.get("recommended_areas", []), snapshot.plan)
        areas = [strategy_projection(area, snapshot.plan, index, kind) for index, (kind, area) in enumerate(selected_strategies)]
        central_area = next((item for item in areas if item["strategy_kind"] == "central_convenience"), None)
        central_metrics = central_area.get("metrics", {}) if central_area else {}
        central_total = central_metrics.get("total_transit_seconds")
        central_core = central_metrics.get("city_core_transit_seconds")
        central_distance = central_metrics.get("distance_to_city_core_meters")
        # Keep the selected role explicit even though the old table stores only
        # accepted/excluded.  Batch 3 also exposes the additional commute
        # relative to the center card; it is a derived comparison, never a
        # price or route fact of its own.
        for area, (kind, _) in zip(areas, selected_strategies, strict=True):
            area["strategy_kind"] = kind
            area["title"] = STRATEGY_LABELS[kind]
            area["metrics"]["strategy_kind"] = kind
            area["metrics"].setdefault("provenance", "deterministic_fallback")
            if kind == "central_convenience":
                area["metrics"]["relative_to_central"] = {
                    "reference_area_id": area["id"],
                    "extra_total_transit_seconds": 0 if central_total is not None else None,
                    "extra_city_core_transit_seconds": 0 if central_core is not None else None,
                    "extra_distance_to_city_core_meters": 0 if central_distance is not None else None,
                }
            else:
                total = area["metrics"].get("total_transit_seconds")
                core = area["metrics"].get("city_core_transit_seconds")
                area["metrics"]["relative_to_central"] = {
                    "reference_area_id": central_area["id"] if central_area else None,
                    "extra_total_transit_seconds": (
                        max(0, total - central_total)
                        if total is not None and central_total is not None
                        else None
                    ),
                    "extra_city_core_transit_seconds": (
                        max(0, core - central_core)
                        if core is not None and central_core is not None
                        else None
                    ),
                    "extra_distance_to_city_core_meters": (
                        max(0, area["metrics"].get("distance_to_city_core_meters") - central_distance)
                        if area["metrics"].get("distance_to_city_core_meters") is not None and central_distance is not None
                        else None
                    ),
                }
                area["explanation"] = explanation_for_strategy(
                    kind, area["metrics"], area["metrics"].get("benefit_attractions") or []
                )
        names_confirmed = bool(batch and batch.get("name_confirmation_hash"))
        return {
            "session_id": session_id,
            "trip_id": trip_id,
            "trip_version_id": version_id,
            "is_current": is_current,
            "stale": not is_current,
            "stage": (
                "completed" if finalization_committed else
                "finalization_failed" if finalization_result_invalid or (finalization_job and finalization_job["status"] in {"failed", "cancelled"}) else
                "finalization_processing" if finalization_job and finalization_job["status"] == "leased" else
                "finalization_waiting" if finalization_job and finalization_job["status"] in {"queued", "retry_wait"} else
                "shortlist_ready" if shortlist else
                "enrichment_failed" if names_confirmed and batch and batch.get("status") in {"failed", "review_required"} else
                "enrichment_failed" if names_confirmed and enrichment_job and enrichment_job["status"] in {"failed", "cancelled"} else
                "list_processing" if processing_progress and processing_progress["status"] in {"pending", "started", "incomplete"} else
                "name_review" if names and not names_confirmed else
                "enrichment_processing" if enrichment_job and enrichment_job["status"] in {"queued", "leased", "retry_wait"} else
                "names_confirmed_waiting_enrichment" if batch and batch.get("name_confirmation_hash") else detail["status"]
            ),
            "status": detail["status"],
            "skeleton": skeleton_summary(snapshot.plan),
            "transportation": transportation,
            "area_discovery_summary": detail.get("summary") if isinstance(detail.get("summary"), dict) else None,
            "area_discovery_error": (
                {"code": detail.get("error_code"), "message": detail.get("error_message")}
                if detail.get("error_code") or detail.get("error_message")
                else None
            ),
            "recommended_areas": areas,
            "selected_area": next((item for item in areas if item["selection_status"] == "accepted"), None),
            "batch": batch,
            "enrichment_job": enrichment_job,
            "shortlist": shortlist,
            "enrichment_funnel": enrichment_funnel,
            "names": names,
            "name_confirmation": {
                "confirmed": bool(batch and batch.get("name_confirmation_hash")),
                "digest": batch.get("name_confirmation_hash") if batch else None,
            },
            "current_names_digest": current_names_digest,
            "confirmed_digest": batch.get("name_confirmation_hash") if batch else None,
            "final_selection": final_selection,
            "finalization_job": finalization_job,
            "meal_completion": meal_completion,
            "pending": {
                "enrichment": shortlist is None,
                "final_hotel": final_selection is None,
                "final_trip_version": not finalization_committed,
            },
        }

    def select_final_hotel(
        self, session_id: str, *, selection_token: str,
        expected_shortlist_id: str, expected_digest: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Select one current thin shortlist entry and enqueue finalization.

        All mutable pointers and the confirmation/job pair are handled under
        one BEGIN IMMEDIATE transaction.  No planner or TripVersion work is
        performed here; the queued job is intentionally only a durable intent.
        """
        key_hash = sha256(idempotency_key.encode("utf-8")).hexdigest()
        request_hash = sha256(json.dumps({
            "session_id": session_id,
            "shortlist_id": expected_shortlist_id,
            "digest": expected_digest,
            "selection_token": selection_token,
        }, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            session = connection.execute(
                """SELECT s.id,s.trip_id,s.trip_version_id,s.config_snapshot,t.current_version_id
                     FROM hotel_search_sessions s JOIN trips t ON t.id=s.trip_id
                    WHERE s.id=?""", (session_id,)
            ).fetchone()
            if session is None:
                raise HotelSessionError("hotel_session_not_found", "酒店搜索会话不存在")
            try:
                config = json.loads(session["config_snapshot"] or "{}")
            except (TypeError, ValueError):
                config = {}
            # A successful finalization advances trips.current_version_id past
            # the version pinned by the session.  Resolve an exact completed
            # replay before applying the normal stale-session guard, while
            # keeping the lookup scoped to this session, shortlist, and
            # idempotency key/request hash.
            prior_key = connection.execute(
                """SELECT c.id,c.shortlist_version_id,c.finalization_request_hash,
                          c.finalization_job_id,c.selected_candidate_id,c.result_trip_version_id
                     FROM hotel_shortlist_confirmations c
                     JOIN hotel_shortlist_versions v ON v.id=c.shortlist_version_id
                     JOIN hotel_list_batches b ON b.id=v.batch_id
                    WHERE b.session_id=? AND b.deleted_at IS NULL
                      AND v.id=? AND c.finalization_idempotency_key_hash=?""",
                (session_id, expected_shortlist_id, key_hash),
            ).fetchone()
            if prior_key is not None:
                if prior_key["finalization_request_hash"] != request_hash:
                    raise HotelFinalSelectionError("idempotency_conflict", "幂等键已用于另一酒店选择")
                if prior_key["result_trip_version_id"]:
                    return {
                        "confirmation_id": prior_key["id"],
                        "job_id": prior_key["finalization_job_id"],
                        "result_trip_version_id": prior_key["result_trip_version_id"],
                        "stage": "completed",
                        "reused": True,
                    }
            if not config.get("thin_flow_compat"):
                raise HotelSessionError("hotel_final_selection_not_thin", "该酒店流程不属于薄流程")
            if session["current_version_id"] != session["trip_version_id"]:
                raise HotelSessionError("hotel_session_stale", "酒店流程绑定的行程版本已不是当前版本")

            batch = connection.execute(
                """SELECT b.id,b.status,b.query_context_json,b.name_confirmation_hash,b.enrichment_digest,b.enrichment_job_id,
                          b.strategy_kind,b.strategy_area_id,
                          j.status AS enrichment_job_status
                     FROM hotel_list_batches b
                     LEFT JOIN jobs j ON j.id=b.enrichment_job_id
                    WHERE b.session_id=? AND b.deleted_at IS NULL
                    ORDER BY b.created_at DESC LIMIT 1""", (session_id,)
            ).fetchone()
            if batch is None:
                raise HotelSessionError("hotel_list_batch_not_found", "酒店列表不存在")
            selected_area = connection.execute(
                "SELECT id FROM hotel_recommended_areas WHERE session_id=? AND selection_status='accepted' LIMIT 1",
                (session_id,),
            ).fetchone()
            try:
                query_context = json.loads(batch["query_context_json"] or "{}")
            except (TypeError, ValueError):
                query_context = {}
            try:
                ranking_preference = effective_hotel_ranking_preference(
                    query_context, batch["strategy_kind"],
                )
            except ValueError:
                raise HotelFinalSelectionError(
                    "hotel_strategy_context_invalid", "酒店排序偏好无效",
                ) from None
            if selected_area is None or query_context.get("accepted_area_ids") != [selected_area["id"]]:
                raise HotelFinalSelectionError("hotel_area_context_stale", "住宿区域与酒店列表上下文不一致")
            if (
                batch["strategy_kind"] != query_context.get("strategy_kind")
                or batch["strategy_area_id"] != query_context.get("strategy_area_id")
            ):
                raise HotelFinalSelectionError("hotel_area_context_stale", "住宿策略上下文不一致")
            if (
                batch["status"] != "shortlist_ready"
                or not batch["name_confirmation_hash"]
                or batch["enrichment_digest"] != batch["name_confirmation_hash"]
                or not batch["enrichment_job_id"]
                or batch["enrichment_job_status"] in {"failed", "cancelled"}
            ):
                raise HotelFinalSelectionError("hotel_final_selection_stale", "酒店名称或 enrichment 结果已变化")
            shortlist = connection.execute(
                """SELECT v.id,v.candidate_digest,v.batch_id,v.strategy_kind
                     FROM hotel_shortlist_versions v
                    WHERE v.batch_id=? ORDER BY v.version DESC LIMIT 1""", (batch["id"],)
            ).fetchone()
            shortlist_config = {}
            if shortlist is not None:
                row = connection.execute("SELECT config_snapshot FROM hotel_shortlist_versions WHERE id=?", (shortlist["id"],)).fetchone()
                try:
                    shortlist_config = json.loads(row["config_snapshot"] or "{}") if row else {}
                except (TypeError, ValueError):
                    shortlist_config = {}
            snapshot_ranking_preference = shortlist_config.get(
                "ranking_preference", shortlist_config.get("strategy_kind"),
            )
            if (
                shortlist is None
                or shortlist["id"] != expected_shortlist_id
                or shortlist["candidate_digest"] != expected_digest
                or shortlist_config.get("thin_flow") is not True
                or shortlist_config.get("input_names_digest") != batch["name_confirmation_hash"]
                or shortlist["strategy_kind"] != batch["strategy_kind"]
                or shortlist_config.get("strategy_kind") != batch["strategy_kind"]
                or shortlist_config.get("strategy_area_id") != batch["strategy_area_id"]
                or snapshot_ranking_preference != ranking_preference
            ):
                raise HotelFinalSelectionError("hotel_shortlist_conflict", "酒店短名单已变化，请刷新后重试")
            count = connection.execute(
                "SELECT COUNT(*) FROM hotel_shortlist_entries WHERE shortlist_version_id=?", (shortlist["id"],)
            ).fetchone()[0]
            if not 1 <= count <= 5:
                raise HotelFinalSelectionError("hotel_shortlist_invalid", "当前酒店短名单不可选择")
            if prior_key is not None:
                if prior_key["finalization_request_hash"] != request_hash:
                    raise HotelFinalSelectionError("idempotency_conflict", "幂等键已用于另一酒店选择")
                if prior_key["result_trip_version_id"]:
                    return {"confirmation_id": prior_key["id"], "job_id": prior_key["finalization_job_id"], "result_trip_version_id": prior_key["result_trip_version_id"], "stage": "completed", "reused": True}
                job = connection.execute("SELECT id,status FROM jobs WHERE id=?", (prior_key["finalization_job_id"],)).fetchone()
                if job and job["status"] in {"failed", "cancelled"}:
                    new_job, _ = self.jobs.enqueue_in_connection(
                        connection, JobTargetKind.HOTEL_LIST_BATCH, batch["id"],
                        JobType.HOTEL_ITINERARY_FINALIZE, max_attempts=self.job_max_attempts,
                    )
                    connection.execute("UPDATE hotel_shortlist_confirmations SET finalization_job_id=?,finalization_status='waiting',finalization_error_code=NULL WHERE id=?", (new_job, prior_key["id"]))
                    return {"confirmation_id": prior_key["id"], "job_id": new_job, "stage": "finalization_waiting", "reused": True, "requeued": True}
                return {"confirmation_id": prior_key["id"], "job_id": job["id"] if job else prior_key["finalization_job_id"], "stage": "finalization_processing" if job and job["status"] == "leased" else "finalization_waiting", "reused": True}
            candidate = connection.execute(
                """SELECT e.candidate_id,e.property_id,c.status,c.batch_id
                     FROM hotel_shortlist_entries e
                     JOIN hotel_list_candidates c ON c.id=e.candidate_id
                    WHERE e.shortlist_version_id=? AND e.candidate_id=? AND e.position BETWEEN 1 AND 5
                      AND c.batch_id=? AND c.status='usable'
                      AND c.version=(SELECT MAX(x.version) FROM hotel_list_candidates x
                                      WHERE x.batch_id=c.batch_id AND x.logical_key=c.logical_key)""",
                (shortlist["id"], selection_token, batch["id"]),
            ).fetchone()
            if candidate is None:
                raise HotelFinalSelectionError("hotel_selection_token_invalid", "酒店选择已不在当前短名单中")

            existing = connection.execute(
                "SELECT id,selected_candidate_id,finalization_idempotency_key_hash,finalization_request_hash,finalization_job_id,result_trip_version_id FROM hotel_shortlist_confirmations WHERE shortlist_version_id=?",
                (shortlist["id"],),
            ).fetchone()
            if existing is not None and existing["selected_candidate_id"] is not None:
                if existing["finalization_request_hash"] != request_hash or existing["selected_candidate_id"] != selection_token:
                    raise HotelFinalSelectionError("hotel_final_selection_conflict", "最终酒店已经选择，请刷新")
                if existing["result_trip_version_id"]:
                    return {"confirmation_id": existing["id"], "job_id": existing["finalization_job_id"], "result_trip_version_id": existing["result_trip_version_id"], "stage": "completed", "reused": True}
                job = connection.execute("SELECT id,status FROM jobs WHERE id=?", (existing["finalization_job_id"],)).fetchone()
                if job and job["status"] in {"failed", "cancelled"}:
                    job_id, _ = self.jobs.enqueue_in_connection(
                        connection, JobTargetKind.HOTEL_LIST_BATCH, batch["id"],
                        JobType.HOTEL_ITINERARY_FINALIZE, max_attempts=self.job_max_attempts,
                    )
                    connection.execute("UPDATE hotel_shortlist_confirmations SET finalization_job_id=?,finalization_idempotency_key_hash=?,finalization_status='waiting',finalization_error_code=NULL WHERE id=?", (job_id, key_hash, existing["id"]))
                    return {"confirmation_id": existing["id"], "job_id": job_id, "stage": "finalization_waiting", "reused": True, "requeued": True}
                return {"confirmation_id": existing["id"], "job_id": job["id"] if job else existing["finalization_job_id"], "stage": "finalization_processing" if job and job["status"] == "leased" else "finalization_waiting", "reused": True}

            job_id, _ = self.jobs.enqueue_in_connection(
                connection, JobTargetKind.HOTEL_LIST_BATCH, batch["id"],
                JobType.HOTEL_ITINERARY_FINALIZE, max_attempts=self.job_max_attempts,
            )
            if existing is None:
                confirmation_id = str(uuid.uuid4())
                connection.execute(
                    """INSERT INTO hotel_shortlist_confirmations
                       (id,shortlist_version_id,idempotency_key_hash,request_hash,actor,created_at,
                        selected_candidate_id,finalization_job_id,finalization_idempotency_key_hash,
                        finalization_request_hash,finalization_status)
                       VALUES (?,?,?,?, 'local_user',?,?,?,?,?,?)""",
                    (confirmation_id, shortlist["id"], key_hash, request_hash, now,
                     selection_token, job_id, key_hash, request_hash, "waiting"),
                )
            else:
                confirmation_id = existing["id"]
                connection.execute(
                    """UPDATE hotel_shortlist_confirmations
                          SET selected_candidate_id=?,finalization_job_id=?,
                              finalization_idempotency_key_hash=?,finalization_request_hash=?,
                              finalization_status=? WHERE id=?""",
                    (selection_token, job_id, key_hash, request_hash, "waiting", confirmation_id),
                )
        return {"confirmation_id": confirmation_id, "job_id": job_id, "stage": "finalization_waiting", "reused": False}

    def retry_meals(self, session_id: str) -> dict[str, Any]:
        if self.restaurant_ensurer is None:
            raise HotelSessionError("restaurant_recovery_unavailable", "餐食恢复功能未配置")
        detail = self.sessions.get_detail(session_id)
        if detail is None:
            raise HotelSessionError("hotel_session_not_found", "酒店流程不存在")
        snapshot = self.trips.get_current_snapshot(detail["trip_id"])
        if snapshot is None:
            raise HotelSessionError("trip_not_found", "行程不存在")
        if not snapshot.plan.days or any(day.hotel is None for day in snapshot.plan.days):
            raise HotelSessionError("restaurant_recovery_hotel_missing", "最终酒店尚未写入行程")
        meal_complete = all(
            sum(meal.type == "breakfast" for meal in day.meals) >= 1
            and sum(meal.type == "lunch" for meal in day.meals) >= 2
            and sum(meal.type == "dinner" for meal in day.meals) >= 2
            for day in snapshot.plan.days
        )
        if meal_complete:
            return {
                "status": "ready", "run_id": None, "job_id": None,
                "trip_version_id": snapshot.version_id, "reused": True,
            }
        ensured = self.restaurant_ensurer.ensure_snapshot(snapshot, project_meals=True)
        if not ensured.run_id:
            raise HotelSessionError(
                "restaurant_recovery_unavailable", ensured.reason or "餐食任务无法创建"
            )
        return {
            "status": "processing", "run_id": ensured.run_id,
            "job_id": ensured.job_id, "trip_version_id": snapshot.version_id,
            "reused": ensured.reused,
        }

    def select_area(self, session_id: str, area_id: str, *, expected_area_id: str | None = None) -> dict[str, Any]:
        """Atomically select one generated area; replaying the same choice is safe."""
        from datetime import datetime, timezone

        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            session = connection.execute(
                "SELECT s.id,s.trip_id,s.trip_version_id,t.current_version_id FROM hotel_search_sessions s JOIN trips t ON t.id=s.trip_id WHERE s.id=?", (session_id,)
            ).fetchone()
            if session is None:
                raise HotelSessionError("hotel_session_not_found", "酒店搜索会话不存在")
            if session["current_version_id"] != session["trip_version_id"]:
                raise HotelSessionError("hotel_session_stale", "酒店流程绑定的行程版本已不是当前版本")
            target = connection.execute(
                "SELECT id FROM hotel_recommended_areas WHERE id=? AND session_id=?",
                (area_id, session_id),
            ).fetchone()
            if target is None:
                raise HotelSessionError("hotel_area_not_found", "住宿区域不存在")
            selected = connection.execute(
                "SELECT id FROM hotel_recommended_areas WHERE session_id=? AND selection_status='accepted' LIMIT 1",
                (session_id,),
            ).fetchone()
            current_id = selected["id"] if selected else None
            if current_id == area_id:
                return {"session_id": session_id, "area_id": area_id, "status": "accepted", "reused": True}
            if connection.execute(
                "SELECT 1 FROM hotel_list_batches WHERE session_id=? AND deleted_at IS NULL LIMIT 1",
                (session_id,),
            ).fetchone() is not None:
                raise HotelSessionError("hotel_area_locked", "酒店列表已上传，住宿区域不能再修改")
            if expected_area_id != current_id:
                raise HotelSessionError("hotel_area_selection_conflict", "住宿区域选择已变化，请刷新")
            connection.execute(
                "UPDATE hotel_recommended_areas SET selection_status=CASE WHEN id=? THEN 'accepted' ELSE 'excluded' END,updated_at=? WHERE session_id=?",
                (area_id, now, session_id),
            )
        return {"session_id": session_id, "area_id": area_id, "status": "accepted", "reused": current_id == area_id}

    def list_context(
        self,
        session_id: str,
        *,
        ranking_preference: HotelRankingPreference = "balanced",
    ) -> HotelListQueryContext:
        detail = self.sessions.get_detail(session_id)
        if detail is None:
            raise HotelSessionError("hotel_session_not_found", "酒店搜索会话不存在")
        current = self.trips.get_current_snapshot(detail["trip_id"])
        if current is None or current.version_id != detail["trip_version_id"]:
            raise HotelSessionError("hotel_session_stale", "酒店流程绑定的行程版本已不是当前版本")
        area = next((item for item in detail.get("recommended_areas", []) if item["selection_status"] == "accepted"), None)
        if area is None:
            raise HotelSessionError("hotel_area_required", "请先选择住宿区域")
        return self._build_list_context(
            HotelSearchContext.model_validate(detail["context"]),
            area["id"], area["name"], json.dumps(area.get("metrics") or {}, ensure_ascii=False),
            ranking_preference=ranking_preference,
        )

    @staticmethod
    def list_context_in_connection(connection, session_id: str) -> HotelListQueryContext:
        """Build the same accepted-area context from a caller's DB snapshot.

        Mobile intake uses this inside its write transaction so version and
        area checks cannot go stale between validation and batch/job creation.
        """
        session = connection.execute(
            """SELECT s.id,s.trip_id,s.trip_version_id,s.trip_version_no,s.plan_hash,s.context_json,s.status,
                      t.current_version_id,t.schema_version AS mirror_schema_version,
                      t.plan_json AS mirror_plan_json,v.trip_id AS version_trip_id,
                      v.version_no,v.plan_hash AS version_plan_hash,
                      v.plan_json AS version_plan_json
                 FROM hotel_search_sessions s
                 JOIN trips t ON t.id=s.trip_id
                 LEFT JOIN trip_versions v ON v.id=s.trip_version_id
                WHERE s.id=?""",
            (session_id,),
        ).fetchone()
        if session is None:
            raise HotelSessionError("hotel_session_not_found", "酒店搜索会话不存在")
        if (
            session["status"] not in {"ready", "partial"}
            or session["current_version_id"] != session["trip_version_id"]
            or session["mirror_schema_version"] != SCHEMA_VERSION
            or session["version_trip_id"] != session["trip_id"]
            or session["version_no"] != session["trip_version_no"]
            or session["version_plan_hash"] != session["plan_hash"]
            or session["mirror_plan_json"] != session["version_plan_json"]
        ):
            raise HotelSessionError("hotel_session_stale", "酒店流程绑定的行程版本已不是当前版本")
        try:
            stored_hash = sha256(session["version_plan_json"].encode("utf-8")).hexdigest()
            TripPlan.model_validate_json(session["version_plan_json"])
            HotelSearchContext.model_validate_json(session["context_json"])
        except (AttributeError, TypeError, ValueError):
            raise HotelSessionError("hotel_session_stale", "酒店流程绑定的行程版本已不是当前版本") from None
        if stored_hash != session["version_plan_hash"]:
            raise HotelSessionError("hotel_session_stale", "酒店流程绑定的行程版本已不是当前版本")
        areas = connection.execute(
            """SELECT id,name,metrics_json FROM hotel_recommended_areas
                 WHERE session_id=? AND selection_status='accepted'
                ORDER BY created_at,id""",
            (session_id,),
        ).fetchall()
        if not areas:
            raise HotelSessionError("hotel_area_required", "请先选择住宿区域")
        if len(areas) != 1:
            raise HotelSessionError("hotel_area_selection_conflict", "住宿区域选择状态不唯一，请刷新后重试")
        area = areas[0]
        return HotelThinFlowService._build_list_context(
            HotelSearchContext.model_validate_json(session["context_json"]),
            area["id"], area["name"], area["metrics_json"],
        )

    @staticmethod
    def _build_list_context(
        context: HotelSearchContext,
        area_id: str,
        area_name: str,
        metrics_json: str,
        *,
        ranking_preference: HotelRankingPreference = "balanced",
    ) -> HotelListQueryContext:
        try:
            area_metrics = json.loads(metrics_json or "{}")
        except (TypeError, ValueError):
            area_metrics = {}
        strategy_kind = area_metrics.get("strategy_kind")
        if strategy_kind not in STRATEGY_KINDS:
            # Historical area rows predate Batch 4 and deliberately retain the
            # old shortlist path instead of inventing a strategy.
            strategy_kind = None
        return HotelListQueryContext(
            check_in_date=context.check_in_date,
            check_out_date=context.check_out_date,
            adults=context.adults,
            children=context.children,
            rooms=context.rooms,
            currency="CNY",
            max_total_price_minor=context.max_total_price_minor,
            transportation=context.transportation,
            accepted_area_ids=[area_id],
            strategy_kind=strategy_kind,
            strategy_area_id=area_id if strategy_kind else None,
            area_anchor_text=area_name,
            ranking_preference=ranking_preference,
            sort_label="用户在 OTA 中自行筛选后的原始顺序",
        )

    def assert_current(self, session_id: str) -> None:
        detail = self.sessions.get_detail(session_id)
        if detail is None:
            raise HotelSessionError("hotel_session_not_found", "酒店搜索会话不存在")
        current = self.trips.get_current_snapshot(detail["trip_id"])
        if current is None or current.version_id != detail["trip_version_id"]:
            raise HotelSessionError("hotel_session_stale", "酒店流程绑定的行程版本已不是当前版本")
