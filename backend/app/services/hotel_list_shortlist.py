"""Pure deterministic three-core plus two-diversity shortlist rules."""

from dataclasses import dataclass
from datetime import date, datetime, timezone
import json
from contextlib import asynccontextmanager
from time import monotonic
from typing import Any

from ..models.hotel_lists import (
    HOTEL_RANKING_PREFERENCES,
    HotelShortlistReason,
    HotelShortlistSlot,
    effective_hotel_ranking_preference,
)
from ..models.hotels import EvidenceField, TransportPreference
from .hotel_rules import HotelCandidateFacts, HotelRuleConfig, evaluate_candidate
from ..adapters.hotel.amap import HotelAmapError
from ..repositories.hotel_list_repository import HotelListError, HotelListRepository


_PERFORMANCE_COUNT_LIMIT = 1_000_000
_SAFE_PERFORMANCE_ERRORS = frozenset({
    "amap_not_configured", "amap_unavailable", "hotel_route_unavailable", "other",
    "request_failed", "invalid_response", "provider_error",
})
_SAFE_PERFORMANCE_HTTP_METHODS = frozenset({
    "place_text", "place_around", "route_walking", "route_driving", "route_transit", "other",
})


def _bounded_count(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return min(max(value, 0), _PERFORMANCE_COUNT_LIMIT)


def _safe_error_counts(target: dict[str, int], source: object) -> None:
    if not isinstance(source, dict):
        return
    for key, value in source.items():
        safe_key = key if isinstance(key, str) and key in _SAFE_PERFORMANCE_ERRORS else "other"
        target[safe_key] = min(
            _PERFORMANCE_COUNT_LIMIT,
            target.get(safe_key, 0) + _bounded_count(value),
        )


def _safe_http_snapshot(scope: object) -> dict[str, Any]:
    unavailable = {"available": False, "attempts": None, "methods": {}, "safe_errors": {}}
    snapshot = getattr(scope, "performance_snapshot", None)
    if not callable(snapshot):
        return unavailable
    try:
        value = snapshot()
    except Exception:
        return unavailable
    if not isinstance(value, dict) or value.get("available") is not True:
        return unavailable
    methods: dict[str, int] = {}
    raw_methods = value.get("methods")
    if isinstance(raw_methods, dict):
        for key, count in raw_methods.items():
            safe_key = key if isinstance(key, str) and key in _SAFE_PERFORMANCE_HTTP_METHODS else "other"
            methods[safe_key] = min(
                _PERFORMANCE_COUNT_LIMIT,
                methods.get(safe_key, 0) + _bounded_count(count),
            )
    safe_errors: dict[str, int] = {}
    _safe_error_counts(safe_errors, value.get("safe_errors"))
    attempts = value.get("attempts")
    if isinstance(attempts, bool) or not isinstance(attempts, int) or attempts < 0:
        return unavailable
    return {
        "available": True,
        "attempts": min(attempts, _PERFORMANCE_COUNT_LIMIT),
        "methods": methods,
        "safe_errors": safe_errors,
    }


@asynccontextmanager
async def _optional_provider_discovery_scope(provider):
    scope_factory = getattr(provider, "discovery_scope", None)
    if callable(scope_factory):
        async with scope_factory() as scope:
            yield scope
    else:
        yield None


@dataclass(frozen=True)
class PrescreenCandidate:
    candidate_id: str
    property_id: str
    transport: TransportPreference
    total_commute_seconds: int
    worst_day_seconds: int
    transfer_count: int
    metro_walk_meters: int | None
    first_seen_order: int
    visible_start_price_minor: int | None = None
    area_id: str | None = None
    opening_signal: bool = False
    route_complete: bool = True
    rating_text: str | None = None
    opening_year: int | None = None
    opening_status: str = "unknown"
    maturity_risk: bool = False


@dataclass(frozen=True)
class ShortlistEntry:
    candidate_id: str
    property_id: str
    slot: HotelShortlistSlot
    reason: HotelShortlistReason
    metrics: dict[str, Any]


def _core_key(candidate: PrescreenCandidate) -> tuple:
    if candidate.transport == TransportPreference.PUBLIC_TRANSIT:
        return (
            candidate.total_commute_seconds, candidate.worst_day_seconds,
            candidate.transfer_count, candidate.metro_walk_meters,
            candidate.first_seen_order, candidate.property_id,
        )
    return (
        candidate.total_commute_seconds, candidate.worst_day_seconds,
        candidate.first_seen_order, candidate.property_id,
    )


THIN_STRATEGY_KINDS = frozenset({"central_convenience", "balanced", "value_potential"})


def order_thin_candidates(
    candidates: list[PrescreenCandidate], ranking_preference: str | None
) -> list[PrescreenCandidate]:
    """Apply the saved ranking preference after shared hard gates.

    ``value_potential`` (the user-facing low-price preference) intentionally
    has no commute term.  It uses exact verified-new evidence, then the
    same-batch visible starting-price signal, then OTA order.  Missing
    non-hard signals remain in the list and fall back to stable OTA/property
    order; shared metro/route gates happen before this function is called.
    """

    if ranking_preference not in HOTEL_RANKING_PREFERENCES:
        return sorted(
            candidates,
            key=lambda item: (
                0 if item.opening_signal else 1,
                item.total_commute_seconds,
                item.worst_day_seconds,
                item.transfer_count,
                item.metro_walk_meters if item.metro_walk_meters is not None else 2**31,
                item.first_seen_order,
                item.property_id,
            ),
        )
    if ranking_preference == "central_convenience":
        return sorted(
            candidates,
            key=lambda item: (
                item.total_commute_seconds,
                item.worst_day_seconds,
                item.transfer_count,
                item.metro_walk_meters if item.metro_walk_meters is not None else 2**31,
                item.first_seen_order,
                item.property_id,
            ),
        )
    if ranking_preference == "balanced":
        return sorted(
            candidates,
            key=lambda item: (
                item.worst_day_seconds,
                item.transfer_count,
                item.total_commute_seconds,
                item.metro_walk_meters if item.metro_walk_meters is not None else 2**31,
                item.first_seen_order,
                item.property_id,
            ),
        )
    price_rank = {
        value: rank
        for rank, value in enumerate(
            sorted({item.visible_start_price_minor for item in candidates if item.visible_start_price_minor is not None})
        )
    }
    return sorted(
        candidates,
        key=lambda item: (
            0 if item.opening_status == "verified_new" else 1,
            0 if item.visible_start_price_minor is not None else 1,
            price_rank.get(item.visible_start_price_minor, 2**31),
            item.first_seen_order,
            item.property_id,
        ),
    )


def _thin_entry_reason(item: PrescreenCandidate, index: int, ranking_preference: str | None) -> HotelShortlistReason:
    if ranking_preference == "value_potential":
        if item.opening_status == "verified_new":
            return HotelShortlistReason.VISIBLE_OPENING_SIGNAL
        if item.visible_start_price_minor is not None:
            return HotelShortlistReason.VISIBLE_PRICE_ADVANTAGE
        return HotelShortlistReason.CORE_BACKFILL
    return HotelShortlistReason.COMMUTE_CORE if index < 3 else (
        HotelShortlistReason.VISIBLE_OPENING_SIGNAL
        if item.opening_status == "verified_new"
        else HotelShortlistReason.CORE_BACKFILL
    )


def build_shortlist(candidates: list[PrescreenCandidate], *, price_ratio: float = 0.15, area_slack_ratio: float = 0.15) -> tuple[ShortlistEntry, ...]:
    eligible = [
        item for item in candidates
        if item.route_complete and (
            item.transport == TransportPreference.TAXI
            or (item.metro_walk_meters is not None and item.metro_walk_meters <= 1000)
        )
    ]
    ordered = sorted(eligible, key=_core_key)
    selected: list[ShortlistEntry] = []
    for index, item in enumerate(ordered[:3]):
        selected.append(_entry(item, HotelShortlistSlot(f"core_{index + 1}"), HotelShortlistReason.COMMUTE_CORE))
    remaining = [item for item in ordered if item.candidate_id not in {entry.candidate_id for entry in selected}]
    core_prices = [item.visible_start_price_minor for item in ordered[:3] if item.visible_start_price_minor]
    if remaining and core_prices:
        threshold = min(core_prices) * (1 - price_ratio)
        price_options = [item for item in remaining if item.visible_start_price_minor is not None and item.visible_start_price_minor <= threshold]
        if price_options:
            picked = min(price_options, key=lambda item: (item.visible_start_price_minor, _core_key(item)))
            selected.append(_entry(picked, HotelShortlistSlot.DIVERSITY_PRICE, HotelShortlistReason.VISIBLE_PRICE_ADVANTAGE))
            remaining.remove(picked)
    if remaining and len(selected) < 5:
        core_first = ordered[0] if ordered else None
        core_areas = {item.area_id for item in ordered[:3] if item.area_id}
        area_options = [
            item for item in remaining
            if item.area_id and item.area_id not in core_areas and core_first
            and item.total_commute_seconds <= core_first.total_commute_seconds * (1 + area_slack_ratio)
        ]
        if area_options:
            picked = min(area_options, key=_core_key); reason = HotelShortlistReason.DIFFERENT_AREA
        else:
            new_options = [item for item in remaining if item.opening_signal]
            picked = min(new_options, key=_core_key) if new_options else None
            reason = HotelShortlistReason.VISIBLE_OPENING_SIGNAL
        if picked:
            selected.append(_entry(picked, HotelShortlistSlot.DIVERSITY_AREA_OR_NEWNESS, reason)); remaining.remove(picked)
    slots = [HotelShortlistSlot.DIVERSITY_PRICE, HotelShortlistSlot.DIVERSITY_AREA_OR_NEWNESS]
    for slot in slots:
        if len(selected) >= min(5, len(ordered)):
            break
        if slot in {entry.slot for entry in selected} or not remaining:
            continue
        picked = remaining.pop(0)
        selected.append(_entry(picked, slot, HotelShortlistReason.CORE_BACKFILL))
    return tuple(selected[:5])


def _entry(item: PrescreenCandidate, slot: HotelShortlistSlot, reason: HotelShortlistReason) -> ShortlistEntry:
    return ShortlistEntry(
        item.candidate_id, item.property_id, slot, reason,
        {
            "total_commute_seconds": item.total_commute_seconds,
            "worst_day_seconds": item.worst_day_seconds,
            "transfer_count": item.transfer_count,
            "metro_walk_meters": item.metro_walk_meters,
            "list_starting_price_minor": item.visible_start_price_minor,
            "area_id": item.area_id,
            "opening_signal_unverified": item.opening_signal,
        },
    )


class HotelListShortlistPipeline:
    """Obtain provider facts outside transactions, then run the pure shortlist."""

    def __init__(self, lists: HotelListRepository, shortlists, provider, *, max_external_calls: int = 300, price_ratio: float = 0.15, area_slack_ratio: float = 0.15) -> None:
        self.lists=lists; self.shortlists=shortlists; self.provider=provider
        self.max_external_calls=max_external_calls; self.price_ratio=price_ratio; self.area_slack_ratio=area_slack_ratio

    async def build(self, batch_id: str, *, partial_acknowledged: bool) -> str:
        with self.lists.database.connect() as connection:
            batch=connection.execute("""SELECT b.status,b.query_context_json,b.query_context_hash,t.city,t.plan_json FROM hotel_list_batches b JOIN hotel_search_sessions s ON s.id=b.session_id JOIN trips t ON t.id=s.trip_id WHERE b.id=?""",(batch_id,)).fetchone()
        if batch is None: raise KeyError("hotel list batch not found")
        if batch["status"] == "partial" and not partial_acknowledged:
            raise HotelListError("hotel_list_partial_ack_required", "必须先确认列表覆盖风险")
        context=__import__('json').loads(batch["query_context_json"]); context["_city"]=batch["city"]; context["_plan_json"]=batch["plan_json"]; calls=0; facts=[]
        for row in self.shortlists.latest_candidates(batch_id):
            if row["status"] != "usable": continue
            candidate_id=row["id"]; property_id=row["property_id"]
            if row["resolution_status"] != "resolved":
                if calls >= self.max_external_calls: break
                matches=await self.provider.resolve(row["data"]["hotel_name"],context); calls += 1
                if len(matches) != 1:
                    with self.lists.database.connect() as connection:
                        options=[dict(item) for item in connection.execute("SELECT id,canonical_name,canonical_address FROM hotel_properties WHERE id IN (%s)" % ",".join("?" for _ in matches),tuple(matches)).fetchall()] if matches else []
                    self.lists.create_issue(batch_id,"property_match","candidate",candidate_id,{"match_count":len(matches),"property_options":options})
                    continue
                property_id=matches[0]; candidate_id=self.shortlists.append_resolution(candidate_id,property_id)
            if calls >= self.max_external_calls: break
            metrics=await self.provider.prescreen(property_id, context); calls += 1
            if metrics is None: continue
            calls += max(1,int(metrics.get("external_calls",1))) - 1
            self.shortlists.save_route_metric(batch_id,candidate_id,property_id,batch["query_context_hash"],metrics,metrics.get("source_refs",[]))
            facts.append(PrescreenCandidate(
                candidate_id,property_id,TransportPreference(context["transportation"]),
                metrics["total_commute_seconds"],metrics["worst_day_seconds"],metrics.get("transfer_count",0),
                metrics.get("metro_walk_meters"),row["data"].get("first_seen_order",0),
                row["data"].get("visible_start_price_minor"),metrics.get("area_id"),
                bool(row["data"].get("opening_signal_text")),metrics.get("route_complete",True),row["data"].get("rating_text"),
            ))
        entries=build_shortlist(facts,price_ratio=self.price_ratio,area_slack_ratio=self.area_slack_ratio)
        # Property resolution and prescreening are deliberately allowed to be
        # partial.  A run that discovered unresolved properties must not turn
        # an empty result into a successful, empty shortlist: the worker should
        # finish normally so the issue is actionable in the UI, while the batch
        # remains reviewable and a later property resolution can enqueue a new
        # run.
        if not entries:
            with self.lists.database.connect() as connection:
                open_issues = connection.execute(
                    "SELECT COUNT(*) FROM hotel_list_issues WHERE batch_id=? AND status='open'",
                    (batch_id,),
                ).fetchone()[0]
            if open_issues:
                self.lists.mark_shortlist_review_required(
                    batch_id,
                    code="shortlist_property_match_pending",
                    message="酒店物业或其他列表问题仍待人工确认，暂不发布空短名单",
                )
                return "review_required"
            self.lists.mark_shortlist_failure(
                batch_id,
                "hotel_shortlist_no_eligible_candidates",
                "高德预筛后没有可发布的酒店候选，未创建空短名单",
            )
            return "failed"
        confirmed=self.shortlists.confirmed(batch_id)
        return self.shortlists.create_version(
            batch_id,entries,kind="proposal" if confirmed else "auto_draft",
            partial_acknowledged=partial_acknowledged,
            config={"price_ratio":self.price_ratio,"area_slack_ratio":self.area_slack_ratio,"external_calls":calls},
            supersedes_id=confirmed["id"] if confirmed else None,
        )

    async def build_thin(self, batch_id: str, *, job_id: str | None = None) -> str | None:
        """Enrich a confirmed thin name list without creating old review issues.

        The existing list pipeline deliberately asks a human to resolve
        ambiguous properties.  That is appropriate for the legacy evidence
        workflow, but the thin flow treats an unresolvable/failed optional
        signal as unknown and simply leaves that name out of the five.
        """
        return await self._build_thin_recovery(batch_id, job_id=job_id)

    async def _build_thin_recovery(self, batch_id: str, *, job_id: str | None = None) -> str | None:
        """Run the bounded two-phase recovery enrichment.

        Every current confirmed name enters resolution first.  Only after that
        phase are unique properties admitted to the more expensive route and
        metro prescreen, so a 24-name batch cannot silently become a five-name
        provider input merely because the first worker used a per-candidate
        budget guard.
        """
        with self.lists.database.connect() as connection:
            batch = connection.execute(
                """SELECT b.status,b.query_context_json,b.query_context_hash,
                          b.name_confirmation_hash,b.enrichment_digest,b.enrichment_job_id,
                          b.strategy_kind,b.strategy_area_id,
                          s.config_snapshot,s.trip_version_id,t.current_version_id,
                          v.city,v.plan_json
                     FROM hotel_list_batches b
                     JOIN hotel_search_sessions s ON s.id=b.session_id
                     JOIN trips t ON t.id=s.trip_id
                     JOIN trip_versions v ON v.id=s.trip_version_id
                    WHERE b.id=? AND b.deleted_at IS NULL""", (batch_id,)
            ).fetchone()
        if batch is None:
            raise KeyError("hotel list batch not found")
        if batch["current_version_id"] != batch["trip_version_id"]:
            raise HotelListError("thin_enrichment_stale", "酒店流程绑定的行程版本已过期")
        if not batch["name_confirmation_hash"] or batch["enrichment_digest"] != batch["name_confirmation_hash"]:
            raise HotelListError("thin_names_not_confirmed", "酒店名称尚未确认")
        expected_digest = batch["enrichment_digest"]
        if job_id is None:
            job_id = batch["enrichment_job_id"]
        if batch["enrichment_job_id"] != job_id:
            raise HotelListError("thin_enrichment_stale", "酒店名称已变化，本次任务已过期")
        try:
            config = json.loads(batch["config_snapshot"] or "{}")
        except (TypeError, ValueError):
            config = {}
        if not config.get("thin_flow_compat"):
            raise HotelListError("hotel_name_list_not_thin", "该酒店列表不属于薄流程")

        force_resolve = bool(job_id and job_id.startswith("thin-retry-"))
        context = json.loads(batch["query_context_json"])
        context.update({"_city": batch["city"], "_plan_json": batch["plan_json"]})
        route_observation = {
            "route_peak_concurrency": None,
            "cache": {"hit": 0, "join": 0},
            "provider_safe_errors": {},
        }
        context["_hotel_route_observation"] = route_observation
        context_strategy_kind = context.get("strategy_kind")
        strategy_kind = batch["strategy_kind"] or context_strategy_kind
        strategy_area_id = batch["strategy_area_id"] or context.get("strategy_area_id")
        try:
            ranking_preference = effective_hotel_ranking_preference(context, strategy_kind)
        except ValueError as exc:
            raise HotelListError("hotel_ranking_preference_invalid", "酒店排序偏好无效") from exc
        if strategy_kind is not None and (
            not isinstance(strategy_kind, str) or strategy_kind not in THIN_STRATEGY_KINDS
        ):
            raise HotelListError("hotel_strategy_context_invalid", "酒店策略无效")
        if batch["strategy_kind"] is not None and context_strategy_kind != batch["strategy_kind"]:
            raise HotelListError("hotel_strategy_context_stale", "酒店策略上下文已变化")
        if batch["strategy_kind"] is not None and strategy_area_id != batch["strategy_area_id"]:
            raise HotelListError("hotel_strategy_context_stale", "酒店策略区域上下文已变化")
        days = len([day for day in json.loads(batch["plan_json"]).get("days", []) if day.get("attractions")])
        mode = context["transportation"]
        per_candidate_budget = 1 + (5 + 4 * days if mode == "public_transit" else 2 * days)
        candidates = sorted(
            [row for row in self.shortlists.latest_candidates(batch_id) if row["status"] == "usable"],
            key=lambda row: (int(row["data"].get("first_seen_order", 2**31)), row["id"]),
        )
        reason_counts: dict[str, int] = {
            "resolve_no_match": 0, "resolve_ambiguous": 0,
            "resolve_provider_failed": 0, "prescreen_provider_failed": 0,
            "route_incomplete": 0, "metro_over_1km": 0, "metro_unknown": 0,
            "budget_exhausted": 0,
        }
        funnel: dict[str, Any] = {
            "confirmed_names": len(candidates), "resolve_input": len(candidates),
            "resolve_attempted": 0, "resolve_succeeded": 0,
            "resolve_failed": 0, "resolve_ambiguous": 0,
            "unique_properties": 0, "prescreen_input": 0,
            "prescreen_attempted": 0, "prescreen_succeeded": 0,
            "route_rejected": 0, "metro_gate_rejected": 0,
            "eligible": 0, "selected": 0, "budget_limited": False,
            "reason_counts": reason_counts,
            "strategy_kind": strategy_kind,
            "strategy_area_id": strategy_area_id,
            "ranking_preference": ranking_preference,
        }
        provider_error: HotelAmapError | None = None
        calls = 0
        property_inputs: list[tuple[dict, str, str]] = []
        property_seen: set[str] = set()
        facts: list[PrescreenCandidate] = []
        method_counts = {"resolve": 0, "prescreen": 0}
        safe_errors: dict[str, int] = {}
        cache_counts = {"hit": 0, "join": 0}
        route_peak_concurrency: int | None = None
        resolve_wall_ms = 0
        prescreen_wall_ms = 0
        total_started = monotonic()

        async def run_provider_phases() -> object:
            nonlocal calls, provider_error, resolve_wall_ms, prescreen_wall_ms
            nonlocal route_peak_concurrency
            async with _optional_provider_discovery_scope(self.provider) as active_scope:
                resolve_started = monotonic()
                try:
                    for row in candidates:
                        candidate_id = row["id"]
                        property_id = row.get("property_id") if row["resolution_status"] == "resolved" else None
                        if property_id:
                            with self.lists.database.connect() as connection:
                                property_row = connection.execute(
                                    "SELECT city,resolution_status FROM hotel_properties WHERE id=?",
                                    (property_id,),
                                ).fetchone()
                            if (
                                property_row is None
                                or property_row["resolution_status"] != "resolved"
                                or property_row["city"] != batch["city"]
                            ):
                                property_id = None
                        should_resolve = force_resolve or not property_id
                        if should_resolve:
                            if calls >= self.max_external_calls:
                                funnel["budget_limited"] = True
                                reason_counts["budget_exhausted"] += 1
                                continue
                            funnel["resolve_attempted"] += 1
                            method_counts["resolve"] = min(
                                method_counts["resolve"] + 1, _PERFORMANCE_COUNT_LIMIT,
                            )
                            try:
                                matches = await self.provider.resolve(
                                    row["data"].get("hotel_name", ""), context
                                )
                            except HotelAmapError as exc:
                                _safe_error_counts(safe_errors, {exc.code: 1})
                                provider_error = provider_error or exc
                                reason_counts["resolve_provider_failed"] += 1
                                funnel["resolve_failed"] += 1
                                calls += 1
                                matches = []
                            else:
                                calls += 1
                                if len(matches) == 1:
                                    funnel["resolve_succeeded"] += 1
                                    resolved_id = matches[0]
                                    if property_id != resolved_id or row["resolution_status"] != "resolved":
                                        try:
                                            candidate_id = self.shortlists.append_resolution(candidate_id, resolved_id)
                                        except (KeyError, ValueError):
                                            resolved_id = None
                                            funnel["resolve_failed"] += 1
                                    property_id = resolved_id or property_id
                                elif len(matches) > 1:
                                    funnel["resolve_ambiguous"] += 1
                                    reason_counts["resolve_ambiguous"] += 1
                                else:
                                    funnel["resolve_failed"] += 1
                                    reason_counts["resolve_no_match"] += 1
                        else:
                            funnel["resolve_succeeded"] += 1
                        if property_id and property_id not in property_seen:
                            property_seen.add(property_id)
                            property_inputs.append((row, candidate_id, property_id))
                finally:
                    resolve_wall_ms = min(
                        _PERFORMANCE_COUNT_LIMIT,
                        max(0, int((monotonic() - resolve_started) * 1000)),
                    )

                funnel["unique_properties"] = len(property_inputs)
                funnel["prescreen_input"] = len(property_inputs)
                prescreen_started = monotonic()
                try:
                    for index, (row, candidate_id, property_id) in enumerate(property_inputs):
                        if calls + per_candidate_budget > self.max_external_calls:
                            funnel["budget_limited"] = True
                            reason_counts["budget_exhausted"] += len(property_inputs) - index
                            break
                        funnel["prescreen_attempted"] += 1
                        method_counts["prescreen"] = min(
                            method_counts["prescreen"] + 1, _PERFORMANCE_COUNT_LIMIT,
                        )
                        try:
                            metrics = await self.provider.prescreen(property_id, context)
                        except HotelAmapError as exc:
                            _safe_error_counts(safe_errors, {exc.code: 1})
                            provider_error = provider_error or exc
                            reason_counts["prescreen_provider_failed"] += 1
                            calls += 1
                            continue
                        metric_values = dict(metrics) if metrics else {}
                        internal_performance = metric_values.pop("_performance", None)
                        if isinstance(internal_performance, dict):
                            _safe_error_counts(safe_errors, internal_performance.get("safe_errors"))
                        calls += max(1, int(metric_values.get("external_calls", 1))) if metric_values else 1
                        if (
                            not metric_values
                            or not metric_values.get("route_complete")
                            or metric_values.get("total_commute_seconds") is None
                            or metric_values.get("worst_day_seconds") is None
                        ):
                            funnel["route_rejected"] += 1
                            reason_counts["route_incomplete"] += 1
                            continue
                        funnel["prescreen_succeeded"] += 1
                        metro = metric_values.get("metro_walk_meters")
                        if mode == "public_transit" and metro is None:
                            funnel["metro_gate_rejected"] += 1
                            reason_counts["metro_unknown"] += 1
                            continue
                        if mode == "public_transit" and metro > 1000:
                            funnel["metro_gate_rejected"] += 1
                            reason_counts["metro_over_1km"] += 1
                            continue
                        opening = self._opening_evidence(property_id)
                        brand = self._brand_evidence(property_id)
                        check_in = date.fromisoformat(context["check_in_date"])
                        evaluated = evaluate_candidate(
                            HotelCandidateFacts(
                                property_id=property_id, snapshot_id=None, pinned=True,
                                snapshot_confirmed=True, snapshot_expires_at=None,
                                context_matches=True, availability="available",
                                property_resolved=True, property_city=batch["city"], trip_city=batch["city"],
                                normalized_total_price_minor=None,
                                max_total_price_minor=context["max_total_price_minor"],
                                unresolved_core_issue=False, route_complete=True,
                                transportation=context["transportation"],
                                metro_entrance_walk_meters=metro,
                                total_commute_seconds=metric_values.get("total_commute_seconds"),
                                worst_day_commute_seconds=metric_values.get("worst_day_seconds"),
                                total_transfer_count=metric_values.get("transfer_count"),
                                area_id=metric_values.get("area_id"), price_comparable_group=None,
                                check_in_date=check_in, opening_value=opening.value,
                                opening_precision=opening.precision, opening_status=opening.status,
                                brand_id=brand.value, brand_confirmed=brand.status == "confirmed",
                            ),
                            run_created_at=datetime.now(timezone.utc),
                            config=HotelRuleConfig(
                                metro_walk_max_meters=1000, new_window_years=2,
                                chain_window_years=3, brand_allowlist=HotelRuleConfig().brand_allowlist,
                            ),
                        )
                        opening_verified_new = evaluated.newness_tier == 0
                        data = row["data"]
                        transfer_count = metric_values.get("transfer_count")
                        facts.append(PrescreenCandidate(
                            candidate_id, property_id, TransportPreference(context["transportation"]),
                            int(metric_values.get("total_commute_seconds", 2**31)),
                            int(metric_values.get("worst_day_seconds", 2**31)),
                            int(transfer_count) if transfer_count is not None else 2**31, metro,
                            int(data.get("first_seen_order", 2**31)), data.get("visible_start_price_minor"),
                            metric_values.get("area_id"), opening_verified_new, True, data.get("rating_text"),
                            int(str(opening.value)[:4]) if opening.value and str(opening.value)[:4].isdigit() else None,
                            evaluated.opening_status, evaluated.maturity_risk,
                        ))
                        self.shortlists.save_route_metric(
                            batch_id, candidate_id, property_id, batch["query_context_hash"],
                            dict(metric_values) | {"opening_status": evaluated.opening_status,
                                                   "opening_year": opening.value,
                                                   "opening_verified_new": opening_verified_new,
                                                   "strategy_kind": strategy_kind,
                                                   "strategy_area_id": strategy_area_id,
                                                   "ranking_preference": ranking_preference},
                            metric_values.get("source_refs", []),
                        )
                finally:
                    prescreen_wall_ms = min(
                        _PERFORMANCE_COUNT_LIMIT,
                        max(0, int((monotonic() - prescreen_started) * 1000)),
                    )
            return active_scope

        # Preserve the existing conservative no-start behavior for a budget
        # that cannot complete even one multi-day candidate.  With the normal
        # budget this phase still resolves every name before any prescreen.
        if self.max_external_calls < per_candidate_budget:
            funnel["budget_limited"] = True
            reason_counts["budget_exhausted"] = len(candidates)
            scope_http = {"available": False, "attempts": None, "methods": {}, "safe_errors": {}}
        else:
            active_scope = await run_provider_phases()
            scope_http = _safe_http_snapshot(active_scope)
            observed_cache = route_observation["cache"]
            for key in cache_counts:
                cache_counts[key] = _bounded_count(observed_cache.get(key))
            observed_peak = route_observation.get("route_peak_concurrency")
            if isinstance(observed_peak, int) and not isinstance(observed_peak, bool) and 0 < observed_peak <= 4:
                route_peak_concurrency = observed_peak
            _safe_error_counts(safe_errors, route_observation.get("provider_safe_errors"))

        eligible = order_thin_candidates(facts, ranking_preference)
        funnel["eligible"] = len(eligible)
        selected = eligible[:5]
        funnel["selected"] = len(selected)
        funnel["reasons"] = [
            {"code": code, "count": count}
            for code, count in reason_counts.items() if count
        ]
        budget_limited = bool(funnel["budget_limited"])
        if not selected:
            if provider_error is not None:
                setattr(provider_error, "funnel", funnel)
                if not getattr(provider_error, "retryable", False):
                    self.lists.mark_shortlist_failure(
                        batch_id, provider_error.code, str(provider_error), funnel=funnel,
                        expected_job_id=job_id,
                    )
                raise provider_error
            code = "thin_enrichment_budget_exhausted" if budget_limited else "hotel_shortlist_no_eligible_candidates"
            message = "酒店核查预算不足，未创建空短名单；确认名称后可重试" if budget_limited else "没有通过物业和交通硬门的酒店候选，未创建空短名单"
            self.lists.mark_shortlist_failure(
                batch_id, code, message, funnel=funnel, expected_job_id=job_id,
            )
            return None
        entries = tuple(
            ShortlistEntry(
                item.candidate_id, item.property_id,
                HotelShortlistSlot.CORE_1 if index == 0 else
                HotelShortlistSlot.CORE_2 if index == 1 else
                HotelShortlistSlot.CORE_3 if index == 2 else
                HotelShortlistSlot.DIVERSITY_PRICE if index == 3 else
                HotelShortlistSlot.DIVERSITY_AREA_OR_NEWNESS,
                _thin_entry_reason(item, index, ranking_preference),
                {"total_commute_seconds": item.total_commute_seconds,
                 "worst_day_seconds": item.worst_day_seconds,
                 "transfer_count": item.transfer_count, "metro_walk_meters": item.metro_walk_meters,
                 "opening_verified_new": item.opening_signal, "opening_year": item.opening_year,
                 "opening_status": item.opening_status, "maturity_risk": item.maturity_risk,
                 "list_starting_price_minor": item.visible_start_price_minor,
                 "first_seen_order": item.first_seen_order,
                 "strategy_kind": strategy_kind,
                 "strategy_area_id": strategy_area_id,
                 "ranking_preference": ranking_preference},
            ) for index, item in enumerate(selected)
        )
        config_snapshot = {
            "thin_flow": True, "max_candidates": 5, "external_calls": calls,
            "external_call_budget": self.max_external_calls,
            "external_calls_semantics": "legacy_conservative_logical",
            "budget_limited": budget_limited, "funnel": funnel,
            "strategy_kind": strategy_kind,
            "strategy_area_id": strategy_area_id,
            "ranking_preference": ranking_preference,
            "performance": {
                "schema_version": 1,
                "stage_wall_ms": {
                    "total": min(
                        _PERFORMANCE_COUNT_LIMIT,
                        max(0, int((monotonic() - total_started) * 1000)),
                    ),
                    "resolve": resolve_wall_ms,
                    "prescreen": prescreen_wall_ms,
                },
                "methods": method_counts,
                "http": {
                    "available": scope_http["available"],
                    "attempts": scope_http["attempts"],
                    "methods": scope_http["methods"],
                    "safe_errors": scope_http["safe_errors"],
                },
                "provider_safe_errors": safe_errors,
                "cache": cache_counts,
                "route_peak_concurrency": route_peak_concurrency,
            },
        }
        if force_resolve:
            config_snapshot.update({
                "thin_retry": True, "thin_retry_job_id": job_id,
            })
        return self.shortlists.create_thin_version(
            batch_id, entries, expected_digest=expected_digest, expected_job_id=job_id,
            expected_trip_version_id=batch["trip_version_id"], config=config_snapshot,
            expected_strategy_kind=strategy_kind,
            expected_ranking_preference=ranking_preference,
        )

    def _opening_evidence(self, property_id: str):
        from ..repositories.hotel_property_repository import HotelPropertyRepository
        return HotelPropertyRepository(self.lists.database).effective_evidence(property_id, EvidenceField.OPENING_DATE)

    def _brand_evidence(self, property_id: str):
        from ..repositories.hotel_property_repository import HotelPropertyRepository
        return HotelPropertyRepository(self.lists.database).effective_evidence(property_id, EvidenceField.BRAND_ID)
