"""Bounded, evidence-first multi-area hotel discovery."""

from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import asynccontextmanager
from contextvars import ContextVar
from copy import deepcopy
import inspect
import re
from time import monotonic_ns
from typing import Any, Callable

from ..adapters.hotel.amap import HotelAmapError, HotelPOI
from ..models.schemas import Location
from ..repositories.hotel_city_core_repository import HotelCityCoreRepository
from .hotel_area_rules import (
    ExternalCallBudget,
    HotelAreaLimits,
    area_limits_for_anchors,
    distance_meters,
    _normalize_name,
    known_city_core_name_hints,
    poi_categories,
    _coerce_poi,
    _route_metrics,
)


_SAFE_ERROR_CODE = re.compile(r"^[a-z0-9_]{1,64}$")
_PERFORMANCE_METHODS = frozenset({
    "search_city_core", "search_poi", "search_commercial_hubs",
    "nearby_metro_entrances", "nearby_commercial_supply",
    "nearby_hotels", "nearby_labels", "route",
})
_CACHE_MISS = object()


@asynccontextmanager
async def _provider_discovery_scope(provider: object):
    scope_factory = getattr(provider, "discovery_scope", None)
    if callable(scope_factory):
        async with scope_factory():
            yield
    else:
        yield


def _freeze_request_value(value: object) -> object:
    """Build an exact, in-memory key for the provider argument shapes we use."""

    if isinstance(value, Location):
        return (
            "location",
            float(value.longitude).hex(),
            float(value.latitude).hex(),
        )
    if value is None:
        return ("none",)
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, int):
        return ("int", value)
    if isinstance(value, float):
        return ("float", value.hex())
    if isinstance(value, str):
        return ("str", value)
    if isinstance(value, (tuple, list)):
        return ("sequence", tuple(_freeze_request_value(item) for item in value))
    if isinstance(value, dict):
        return (
            "mapping",
            tuple(sorted((str(key), _freeze_request_value(item)) for key, item in value.items())),
        )
    raise TypeError("provider request argument is not cache-key compatible")


def _provider_request_key(method_name: str, args: tuple, kwargs: dict) -> tuple | None:
    try:
        return (
            method_name,
            _freeze_request_value(args),
            _freeze_request_value(kwargs),
        )
    except (TypeError, ValueError):
        return None


def _copy_provider_result(value: object) -> object:
    try:
        return deepcopy(value)
    except Exception:
        return value


def record_performance_stage(
    performance: dict[str, Any] | None, name: str, elapsed_ns: int
) -> None:
    if not isinstance(performance, dict) or performance.get("schema_version") != 1:
        return
    performance.setdefault("stage_wall_ms", {})[name] = max(0, elapsed_ns // 1_000_000)


def record_performance_call(
    performance: dict[str, Any] | None,
    method_name: str,
    elapsed_ns: int,
    *,
    error_code: str | None = None,
) -> None:
    if not isinstance(performance, dict) or performance.get("schema_version") != 1:
        return
    method = method_name if method_name in _PERFORMANCE_METHODS else "other"
    metrics = performance.setdefault("methods", {}).setdefault(method, {
        "call_count": 0,
        "success_count": 0,
        "failure_counts": {},
        "total_wall_ms": 0,
        "max_wall_ms": 0,
    })
    elapsed_ms = max(0, elapsed_ns // 1_000_000)
    metrics["call_count"] += 1
    metrics["total_wall_ms"] += elapsed_ms
    metrics["max_wall_ms"] = max(metrics["max_wall_ms"], elapsed_ms)
    if error_code is None:
        metrics["success_count"] += 1
    else:
        safe_code = error_code if _SAFE_ERROR_CODE.fullmatch(error_code) else "provider_error"
        failures = metrics["failure_counts"]
        if safe_code not in failures and len(failures) >= 6:
            safe_code = "other"
        failures[safe_code] = failures.get(safe_code, 0) + 1
    performance["external_calls"] = int(performance.get("external_calls", 0)) + 1


class _DiscoveryRun:
    """Mutable counters and cache owned by exactly one discover invocation."""

    def __init__(self, budget: ExternalCallBudget, route_concurrency: int) -> None:
        self.budget = budget
        self.route_semaphore = asyncio.Semaphore(route_concurrency)
        self.cache: dict[tuple, object] = {}
        self.in_flight: dict[tuple, Any] = {}
        self.cache_hits = 0
        self.inflight_joins = 0
        self.external_calls = 0
        self.active_external_calls = 0
        self.peak_in_flight_external = 0
        self.stage_wall_ms: dict[str, int] = {}
        self.methods: dict[str, dict[str, Any]] = {}

    def begin_call(self, method_name: str) -> tuple[str, int]:
        method = method_name if method_name in _PERFORMANCE_METHODS else "other"
        result = self.methods.setdefault(method, {
            "call_count": 0,
            "success_count": 0,
            "failure_counts": {},
            "total_wall_ms": 0,
            "max_wall_ms": 0,
        })
        result["call_count"] += 1
        self.external_calls += 1
        self.active_external_calls += 1
        self.peak_in_flight_external = max(
            self.peak_in_flight_external, self.active_external_calls
        )
        return method, monotonic_ns()

    def finish_call(self, method: str, started_ns: int, error_code: str | None) -> None:
        elapsed_ms = max(0, (monotonic_ns() - started_ns) // 1_000_000)
        result = self.methods[method]
        result["total_wall_ms"] += elapsed_ms
        result["max_wall_ms"] = max(result["max_wall_ms"], elapsed_ms)
        if error_code is None:
            result["success_count"] += 1
        else:
            failures = result["failure_counts"]
            safe_code = error_code if _SAFE_ERROR_CODE.fullmatch(error_code) else "provider_error"
            if safe_code not in failures and len(failures) >= 6:
                safe_code = "other"
            failures[safe_code] = failures.get(safe_code, 0) + 1
        self.active_external_calls = max(0, self.active_external_calls - 1)

    def set_stage(self, name: str, started_ns: int) -> None:
        self.stage_wall_ms[name] = max(0, (monotonic_ns() - started_ns) // 1_000_000)

    def snapshot(self, *, scope: str = "multi_area_discover") -> dict[str, Any]:
        return {
            "schema_version": 1,
            "timing_source": "monotonic",
            "scope": scope,
            "stage_wall_ms": dict(sorted(self.stage_wall_ms.items())),
            "external_calls": self.external_calls,
            "methods": {
                name: {
                    **item,
                    "failure_counts": dict(sorted(item["failure_counts"].items())),
                }
                for name, item in sorted(self.methods.items())
            },
            "cache": {"hits": self.cache_hits, "inflight_joins": self.inflight_joins},
            "peak_in_flight_external": self.peak_in_flight_external,
        }

    async def cancel_and_drain(self) -> None:
        tasks = list(self.in_flight.values())
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.in_flight.clear()


class HotelMultiAreaPlanner:
    """Discover and select independent area strategies from verified evidence."""

    def __init__(
        self,
        amap: object,
        core_repository: HotelCityCoreRepository,
        *,
        core_proposer: Callable[[str], object] | None = None,
        metro_walk_max_meters: int = 1000,
        candidate_limit: int = 24,
        expensive_candidate_limit: int = 6,
        route_concurrency: int = 2,
    ) -> None:
        self.amap = amap
        self.core_repository = core_repository
        self.core_proposer = core_proposer
        self.metro_walk_max_meters = metro_walk_max_meters
        self.candidate_limit = max(6, min(int(candidate_limit), 24))
        # Candidate discovery may return a broad, cheap set.  Only a small,
        # deterministic role-aware slice is allowed to enter the expensive
        # route/supply checks.  Keeping this cap below ten is intentional: a
        # slow provider must not turn a recommendation into a ten-minute
        # audit run merely because twenty POIs were returned.
        self.expensive_candidate_limit = max(6, min(int(expensive_candidate_limit), 9))
        if (
            isinstance(route_concurrency, bool)
            or not isinstance(route_concurrency, int)
            or not 1 <= route_concurrency <= 4
        ):
            raise ValueError("route concurrency must be between 1 and 4")
        self.route_concurrency = route_concurrency
        self._active_run: ContextVar[_DiscoveryRun | None] = ContextVar(
            f"hotel_multi_area_run_{id(self)}", default=None
        )

    async def _invoke_provider(
        self,
        method_name: str,
        method: Callable,
        args: tuple,
        kwargs: dict,
        budget: ExternalCallBudget,
        run: _DiscoveryRun | None,
        cache_key: tuple | None,
    ):
        budget.consume()
        metric_key: str | None = None
        started_ns = 0
        if run is not None:
            metric_key, started_ns = run.begin_call(method_name)
        try:
            result = method(*args, **kwargs)
            if inspect.isawaitable(result):
                result = await result
        except asyncio.CancelledError:
            if run is not None and metric_key is not None:
                run.finish_call(metric_key, started_ns, "cancelled")
            raise
        except Exception as exc:
            if run is not None and metric_key is not None:
                code = getattr(exc, "code", None)
                run.finish_call(
                    metric_key,
                    started_ns,
                    code if isinstance(code, str) else "provider_error",
                )
            raise
        else:
            if run is not None and metric_key is not None:
                run.finish_call(metric_key, started_ns, None)
                if cache_key is not None:
                    try:
                        run.cache[cache_key] = deepcopy(result)
                    except Exception:
                        # A value that cannot be copied safely is returned but
                        # never shared through the task-local cache.
                        pass
            return result

    async def _call(self, method_name: str, *args, _budget: ExternalCallBudget | None = None, **kwargs):
        method = getattr(self.amap, method_name, None)
        if method is None:
            raise HotelAmapError("hotel_provider_capability_missing", "高德区域证据能力不可用", retryable=False)
        run = self._active_run.get()
        budget = _budget or (run.budget if run is not None else None)
        if budget is None:
            raise TypeError("provider call requires an external call budget")
        if run is not None:
            key = _provider_request_key(method_name, args, kwargs)
            if key is not None:
                cached = run.cache.get(key, _CACHE_MISS)
                if cached is not _CACHE_MISS:
                    run.cache_hits += 1
                    return _copy_provider_result(cached)
                existing = run.in_flight.get(key)
                if existing is not None and existing.done():
                    # Failed/cancelled results are not retained. A later call
                    # keeps the provider's ordinary retry semantics.
                    if existing.cancelled() or existing.exception() is not None or key not in run.cache:
                        run.in_flight.pop(key, None)
                        existing = None
                if existing is not None:
                    run.inflight_joins += 1
                    result = await asyncio.shield(existing)
                    return _copy_provider_result(result)
                task = asyncio.create_task(
                    self._invoke_provider(method_name, method, args, kwargs, budget, run, key)
                )
                run.in_flight[key] = task

                def clear_finished(completed) -> None:
                    if run.in_flight.get(key) is completed:
                        run.in_flight.pop(key, None)

                task.add_done_callback(clear_finished)
                result = await asyncio.shield(task)
                return _copy_provider_result(result)
        # Do not retry a provider call after TypeError: it may have already
        # performed external work before raising, which would duplicate an
        # uncounted call and hide a real adapter defect.
        return await self._invoke_provider(method_name, method, args, kwargs, budget, run, None)

    @staticmethod
    def _anchors(plan: dict) -> list[dict[str, Any]]:
        anchors: list[dict[str, Any]] = []
        seen: set[tuple[float, float]] = set()
        for day_index, day in enumerate(plan.get("days", [])):
            for attraction_index, item in enumerate(day.get("attractions", []) or []):
                location = item.get("location") if isinstance(item, dict) else None
                if not location:
                    continue
                try:
                    point = Location.model_validate(location)
                except (TypeError, ValueError):
                    continue
                if (point.longitude, point.latitude) in seen:
                    continue
                seen.add((point.longitude, point.latitude))
                anchors.append(
                    {
                        "name": str(item.get("name") or f"第{day_index + 1}天景点"),
                        "location": point,
                        "must": True,
                        "day_index": day_index,
                        "attraction_index": attraction_index,
                    }
                )
        return anchors[:8]

    async def _verify_core_name(
        self, city: str, name: str, budget: ExternalCallBudget
    ) -> tuple[HotelPOI | None, str | None]:
        """Verify one proposed name by one strict, unique provider lookup.

        Names are normalized only for harmless punctuation/whitespace
        differences.  A substring, fuzzy match, or first provider row is not
        an identity match.  Both known-city hints and LLM proposals use this
        same function so the model can never bypass the provider gate.
        """

        wanted = _normalize_name(name)
        if not wanted:
            return None, "city_core_name_invalid"
        try:
            if hasattr(self.amap, "search_city_core"):
                rows = await self._call("search_city_core", city, name, limit=20, _budget=budget)
            else:
                rows = await self._call("search_poi", name, city, True, _budget=budget)
        except HotelAmapError as exc:
            if exc.code == "hotel_external_budget_exhausted":
                raise
            return None, exc.code

        matches: dict[str, HotelPOI] = {}
        for row in rows or []:
            poi = _coerce_poi(row)
            if poi is None or not poi.poi_id:
                continue
            if _normalize_name(poi.name) == wanted:
                matches.setdefault(poi.poi_id, poi)
        if not matches:
            return None, "city_core_not_found"
        if len(matches) != 1:
            return None, "city_core_ambiguous"
        return next(iter(matches.values())), None

    @staticmethod
    def _proposal_names(proposed: object) -> list[str]:
        names: list[str] = []
        seen_names: set[str] = set()
        for raw_name in (proposed if isinstance(proposed, (list, tuple)) else [])[:3]:
            name = str(raw_name.get("name", "") if isinstance(raw_name, dict) else raw_name).strip()
            normalized = _normalize_name(name)
            if normalized and normalized not in seen_names:
                seen_names.add(normalized)
                names.append(name[:120])
        return names

    @staticmethod
    def _core_failure_summary(failures: list[dict]) -> dict[str, int]:
        counts: Counter[str] = Counter(item["reason"] for item in failures if item.get("reason"))
        return dict(sorted(counts.items()))

    async def _cores(self, city: str, budget: ExternalCallBudget) -> tuple[list[dict], dict]:
        cached = self.core_repository.list_verified(city, limit=3)
        if cached:
            return [
                {
                    "name": item.name,
                    "poi_id": item.amap_poi_id,
                    "longitude": item.longitude,
                    "latitude": item.latitude,
                    "source_kind": "local_cache",
                    "source_ref": item.source_ref,
                }
                for item in cached
            ], {
                "status": "success",
                "source": "local_cache",
                "candidate_count": len(cached),
                "verified_count": len(cached),
                "failure_reasons": {},
            }

        # Known city names are only lookup hints.  They deliberately carry no
        # coordinates, POI ids, or area decisions and must pass the same
        # strict provider verifier as model proposals.
        hint_names = known_city_core_name_hints(city)
        hint_failures: list[dict] = []
        hint_verified: list[dict] = []
        seen_ids: set[str] = set()
        for name in hint_names[:3]:
            poi, reason = await self._verify_core_name(city, name, budget)
            if poi is None:
                hint_failures.append({"name": name, "reason": reason or "city_core_not_found"})
                continue
            if poi.poi_id in seen_ids:
                continue
            seen_ids.add(poi.poi_id)
            hint_verified.append({
                "name": poi.name,
                "poi_id": poi.poi_id,
                "longitude": poi.longitude,
                "latitude": poi.latitude,
                "source_kind": "known_hint_verified",
                "source_ref": f"known-city-core-hint:{city}:{name};amap:poi:{poi.poi_id}",
            })
        if hint_verified:
            for core in hint_verified:
                self.core_repository.save_verified(
                    city,
                    name=core["name"],
                    amap_poi_id=core["poi_id"],
                    longitude=core["longitude"],
                    latitude=core["latitude"],
                    source_kind="provider_verified",
                    source_ref=core["source_ref"],
                )
            return hint_verified, {
                "status": "partial" if hint_failures else "success",
                "source": "known_hint_verified",
                "candidate_count": len(hint_names),
                "verified_count": len(hint_verified),
                "attempted_names": list(hint_names),
                "failure_reasons": self._core_failure_summary(hint_failures),
                "known_hint_failures": hint_failures,
            }

        if self.core_proposer is None:
            hint_detail = self._core_failure_summary(hint_failures)
            suffix = f"（已知提示失败：{hint_detail}）" if hint_detail else ""
            raise HotelAmapError(
                "hotel_city_core_unavailable",
                f"城市核心缓存为空，且没有核心提议入口{suffix}",
                retryable=True,
            )
        try:
            proposed = self.core_proposer(city)
            if inspect.isawaitable(proposed):
                proposed = await proposed
        except HotelAmapError:
            raise
        except Exception as exc:
            raise HotelAmapError("hotel_city_core_proposal_unavailable", "城市核心提议模型不可用", retryable=True) from exc
        names = self._proposal_names(proposed)
        if not names:
            raise HotelAmapError("hotel_city_core_proposal_empty", "城市核心提议为空", retryable=False)

        llm_failures: list[dict] = []
        verified: list[dict] = []
        for name in names:
            poi, reason = await self._verify_core_name(city, name, budget)
            if poi is None:
                llm_failures.append({"name": name, "reason": reason or "city_core_not_found"})
                continue
            if poi.poi_id in seen_ids:
                continue
            seen_ids.add(poi.poi_id)
            verified.append({
                "name": poi.name,
                "poi_id": poi.poi_id,
                "longitude": poi.longitude,
                "latitude": poi.latitude,
                "source_kind": "llm_verified",
                "source_ref": f"amap:poi:{poi.poi_id}",
            })
        if not verified:
            all_failures = hint_failures + llm_failures
            detail = self._core_failure_summary(all_failures)
            raise HotelAmapError(
                "hotel_city_core_unavailable",
                f"城市核心提议未通过高德唯一 POI 验证（{detail or 'no_verified_poi'}）",
                retryable=True,
            )
        for core in verified:
            self.core_repository.save_verified(
                city,
                name=core["name"],
                amap_poi_id=core["poi_id"],
                longitude=core["longitude"],
                latitude=core["latitude"],
                source_kind="llm_verified",
                source_ref=core["source_ref"],
            )
        all_failures = hint_failures + llm_failures
        return verified, {
            "status": "partial" if all_failures else "success",
            "source": "llm_verified",
            "candidate_count": len(names),
            "verified_count": len(verified),
            "failure_reasons": self._core_failure_summary(all_failures),
            "known_hint_failures": hint_failures,
            "llm_failures": llm_failures,
        }

    @staticmethod
    def _candidate_distance(first: dict, second: dict) -> float:
        return distance_meters(
            Location(longitude=first["longitude"], latitude=first["latitude"]),
            Location(longitude=second["longitude"], latitude=second["latitude"]),
        )

    @staticmethod
    def _has_commercial_source(candidate: dict) -> bool:
        """Whether the candidate itself carries a verified commercial signal.

        A station or attraction coordinate is not a value-area signal merely
        because it happens to be near shops.  Citywide/nearby commercial POIs
        are already filtered by ``poi_categories`` when candidates are built;
        preserve that provenance through the later expensive evaluation.
        """

        return candidate.get("source_kind") == "commercial_poi" or "commercial_poi" in set(
            candidate.get("source_kinds") or []
        )

    async def _attraction_route(
        self,
        point: Location,
        anchor: Location,
        *,
        city: str,
        mode: str,
        budget: ExternalCallBudget,
    ):
        run = self._active_run.get()
        if run is None:
            return await self._call(
                "route", point, anchor, city=city, mode=mode, _budget=budget
            )
        async with run.route_semaphore:
            return await self._call(
                "route", point, anchor, city=city, mode=mode, _budget=budget
            )

    def _cheap_preselect(
        self,
        candidates: list[dict],
        *,
        core: dict,
        anchors: list[dict] | None = None,
        centroid: Location,
        limits: HotelAreaLimits,
        limit: int | None = None,
    ) -> tuple[list[dict], dict[str, Any]]:
        """Select a small role-aware set before any expensive provider calls.

        This stage intentionally uses only coordinates, source provenance and
        spatial de-duplication.  It applies the two cheap geography hard gates
        and keeps a few primary/back-up candidates for each role.  Route,
        metro-walk and supply evidence remain the responsibility of
        ``_evaluate``.
        """

        cap = self.expensive_candidate_limit if limit is None else max(1, min(int(limit), 9))
        core_point = Location(longitude=core["longitude"], latitude=core["latitude"])
        source_rank = {"city_core": 0, "commercial_poi": 1, "metro_station": 2, "attraction_anchor": 3}
        cheap_anchors = anchors or []
        eligible: list[dict] = []
        cheap_rejections: Counter[str] = Counter()
        for candidate in candidates:
            point = Location(longitude=candidate["longitude"], latitude=candidate["latitude"])
            core_distance = distance_meters(point, core_point)
            centroid_distance = distance_meters(point, centroid)
            if core_distance > limits.core_distance_meters:
                cheap_rejections["city_core_distance_gate"] += 1
                continue
            if centroid_distance > limits.centroid_distance_meters:
                cheap_rejections["attraction_centroid_distance_gate"] += 1
                continue
            eligible.append({
                **candidate,
                "_cheap_core_distance": core_distance,
                "_cheap_centroid_distance": centroid_distance,
                "_cheap_anchor_distance": max(
                    distance_meters(point, anchor["location"])
                    for anchor in cheap_anchors
                ) if cheap_anchors else 0,
            })

        # Callers that use this helper directly still get deterministic
        # core/centroid ranking and no provider calls when anchors are omitted.
        roles: dict[str, list[dict]] = {"central_convenience": [], "balanced": [], "value_potential": []}
        for candidate in eligible:
            roles["central_convenience"].append(candidate)
            roles["balanced"].append(candidate)
            roles["value_potential"].append(candidate)
        roles["central_convenience"].sort(key=lambda item: (
            item["_cheap_core_distance"], item["_cheap_centroid_distance"],
            source_rank.get(item.get("source_kind", ""), 9), item["key"],
        ))
        roles["balanced"].sort(key=lambda item: (
            item["_cheap_centroid_distance"], item["_cheap_anchor_distance"],
            item["_cheap_core_distance"], source_rank.get(item.get("source_kind", ""), 9), item["key"],
        ))
        roles["value_potential"].sort(key=lambda item: (
            0 if self._has_commercial_source(item) else 1,
            -item["_cheap_core_distance"], item["_cheap_centroid_distance"],
            item["_cheap_anchor_distance"], item["key"],
        ))

        # Keep three roles x primary/backups, while de-duplicating nearby
        # coordinates.  The first item of each role is its primary; subsequent
        # items are backups.  A candidate may serve more than one role, but it
        # is sent to the provider only once.
        selected: list[dict] = []
        role_slots: dict[str, list[str]] = {role: [] for role in roles}
        for index in range(3):
            for role in ("central_convenience", "balanced", "value_potential"):
                if index >= len(roles[role]):
                    continue
                candidate = roles[role][index]
                if any(self._candidate_distance(candidate, old) < 500 for old in selected):
                    continue
                enriched = dict(candidate)
                enriched.pop("_cheap_anchor_distance", None)
                enriched.pop("_cheap_core_distance", None)
                enriched.pop("_cheap_centroid_distance", None)
                enriched["cheap_roles"] = {role: "primary" if index == 0 else "backup"}
                selected.append(enriched)
                role_slots[role].append(candidate["key"])
                if len(selected) >= cap:
                    break
            if len(selected) >= cap:
                break

        # A narrow source/role pool can leave the round-robin slice short. Fill
        # remaining slots from the best eligible candidates, still preserving
        # the same cheap geometry and spacing rules.
        if len(selected) < cap:
            fallback = sorted(eligible, key=lambda item: (
                item["_cheap_centroid_distance"], item["_cheap_core_distance"], item["key"]
            ))
            for candidate in fallback:
                if any(candidate["key"] == old["key"] for old in selected):
                    continue
                if any(self._candidate_distance(candidate, old) < 500 for old in selected):
                    continue
                enriched = dict(candidate)
                enriched.pop("_cheap_anchor_distance", None)
                enriched.pop("_cheap_core_distance", None)
                enriched.pop("_cheap_centroid_distance", None)
                enriched["cheap_roles"] = {}
                selected.append(enriched)
                if len(selected) >= cap:
                    break

        return selected, {
            "generated_count": len(candidates),
            "geometry_eligible_count": len(eligible),
            "preselected_count": len(selected),
            "cheap_rejected_count": sum(cheap_rejections.values()),
            "cheap_rejection_reasons": dict(sorted(cheap_rejections.items())),
            "skipped_count": max(0, len(candidates) - len(selected)),
            "limit": cap,
            "role_candidate_keys": role_slots,
        }

    @staticmethod
    def _origins(
        cores: list[dict], anchors: list[dict], centroid: Location
    ) -> list[Location]:
        """Keep the core/centroid, then cover far anchor directions first."""

        origins: list[Location] = []

        def add(point: Location) -> None:
            if all(distance_meters(point, old) >= 250 for old in origins):
                origins.append(point)

        if cores:
            add(Location(longitude=cores[0]["longitude"], latitude=cores[0]["latitude"]))
        add(centroid)
        remaining = list(anchors)
        # Two farthest-first anchor origins are enough to discover a remote
        # direction without spending a broad grid of provider calls.
        while remaining and len(origins) < 4:
            anchor = max(
                remaining,
                key=lambda item: (
                    min(distance_meters(item["location"], old) for old in origins),
                    -item["day_index"],
                    -item["attraction_index"],
                    item["name"],
                ),
            )
            add(anchor["location"])
            remaining.remove(anchor)
        return origins

    async def _candidate_set(
        self,
        city: str,
        cores: list[dict],
        anchors: list[dict],
        centroid: Location,
        budget: ExternalCallBudget,
    ) -> tuple[list[dict], bool, bool, dict[str, Any]]:
        candidates: dict[str, dict] = {}
        priority = {"city_core": 0, "metro_station": 1, "commercial_poi": 2, "attraction_anchor": 3}

        def add(key: str, name: str, point: Location, source: str, poi_id: str | None = None, poi_type: str = "") -> None:
            if not str(name or "").strip():
                return
            current = candidates.get(key)
            if current is None:
                candidates[key] = {
                    "key": key,
                    "name": str(name).strip(),
                    "longitude": point.longitude,
                    "latitude": point.latitude,
                    "source_kind": source,
                    "source_kinds": [source],
                    "poi_id": poi_id,
                    "poi_type": poi_type,
                }
            elif source not in current["source_kinds"]:
                current["source_kinds"].append(source)

        for core in cores:
            add(
                f"core:{core['poi_id']}", core["name"],
                Location(longitude=core["longitude"], latitude=core["latitude"]),
                "city_core", core["poi_id"],
            )
        for index, anchor in enumerate(anchors):
            add(f"anchor:{index}", anchor["name"], anchor["location"], "attraction_anchor", f"anchor:{index}", "景点")
        origins = self._origins(cores, anchors, centroid)
        partial = False
        budget_limited = False
        citywide_status: dict[str, Any] = {"status": "capability_missing", "count": 0}
        # Keep two origin snapshots per origin (metro + supply), reserve up to
        # three final hotel lookups, and reserve one worst-case non-metro
        # candidate.  The latter lets a low-budget run still evaluate one
        # real candidate while higher budgets add farthest anchor origins.
        minimum_candidate_calls = len(anchors) + 5
        for origin in origins[:4]:
            if budget.used + 2 + minimum_candidate_calls + 3 > budget.maximum:
                budget_limited = True
                partial = True
                break
            try:
                rows = await self._call(
                    "nearby_metro_entrances", origin, radius_meters=3000, limit=20, _budget=budget
                )
                for raw in rows or []:
                    poi = _coerce_poi(raw)
                    if poi and poi.poi_id:
                        add(f"metro:{poi.poi_id}", poi.name, poi.location, "metro_station", poi.poi_id, poi.poi_type)
            except HotelAmapError as exc:
                if exc.code == "hotel_external_budget_exhausted":
                    budget_limited = True
                    partial = True
                    break
                partial = True

            if budget.used >= budget.maximum:
                budget_limited = True
                partial = True
                break
            try:
                rows = await self._call(
                    "nearby_commercial_supply", origin, radius_meters=1800, limit=30, _budget=budget
                )
                for raw in rows or []:
                    poi = _coerce_poi(raw)
                    if poi and poi.poi_id and "commercial" in poi_categories(poi):
                        add(f"commercial:{poi.poi_id}", poi.name, poi.location, "commercial_poi", poi.poi_id, poi.poi_type)
            except HotelAmapError as exc:
                if exc.code == "hotel_external_budget_exhausted":
                    budget_limited = True
                    partial = True
                    break
                partial = True

        # Nearby queries cannot jump across a city.  One bounded city-wide
        # commercial-hub search supplies independent subcenter candidates;
        # every returned POI still goes through the exact same area gates.
        if hasattr(self.amap, "search_commercial_hubs"):
            if budget.used + 1 + minimum_candidate_calls + 3 > budget.maximum:
                citywide_status = {"status": "budget_limited", "count": 0}
                budget_limited = True
                partial = True
            else:
                try:
                    rows = await self._call(
                        "search_commercial_hubs", city, limit=20, _budget=budget
                    )
                    kept = 0
                    for raw in rows or []:
                        poi = _coerce_poi(raw)
                        if poi and poi.poi_id and "commercial" in poi_categories(poi):
                            add(f"commercial:{poi.poi_id}", poi.name, poi.location, "commercial_poi", poi.poi_id, poi.poi_type)
                            kept += 1
                    citywide_status = {"status": "success", "count": kept}
                    if not kept:
                        partial = True
                except HotelAmapError as exc:
                    if exc.code == "hotel_external_budget_exhausted":
                        citywide_status = {"status": "budget_limited", "count": 0}
                        budget_limited = True
                    else:
                        citywide_status = {"status": "failed", "error_code": exc.code, "count": 0}
                    partial = True
                except Exception:
                    # Older test/local adapters may expose a stub that cannot
                    # perform the optional city-wide query.  Keep the nearby
                    # candidates and expose the missing source as partial.
                    citywide_status = {"status": "failed", "error_code": "citywide_search_failed", "count": 0}
                    partial = True
        else:
            # Compatibility fakes/older adapters may not know this optional
            # city-wide capability; keep nearby evidence but expose the
            # missing source through partial status and the summary.
            partial = True
        # Round-robin source strata before the geometric de-duplication.  A
        # dense metro response must not consume all 24 slots and hide remote
        # commercial or attraction-origin evidence.
        grouped = {
            source: sorted(
                (item for item in candidates.values() if item["source_kind"] == source),
                key=lambda item: item["key"],
            )
            for source in priority
        }
        ordered: list[dict] = []
        for index in range(max((len(items) for items in grouped.values()), default=0)):
            for source in ("city_core", "commercial_poi", "metro_station", "attraction_anchor"):
                if index < len(grouped[source]):
                    ordered.append(grouped[source][index])
        result: list[dict] = []
        for item in ordered:
            if any(self._candidate_distance(item, existing) < 500 for existing in result):
                continue
            result.append(item)
            if len(result) >= self.candidate_limit:
                break
        return result, partial, budget_limited, citywide_status

    async def _evaluate(
        self,
        candidate: dict,
        *,
        city: str,
        core: dict,
        anchors: list[dict],
        centroid: Location,
        limits: HotelAreaLimits,
        budget: ExternalCallBudget,
        transportation: str = "public_transit",
    ) -> tuple[dict | None, str | None, bool]:
        point = Location(longitude=candidate["longitude"], latitude=candidate["latitude"])
        core_point = Location(longitude=core["longitude"], latitude=core["latitude"])
        core_distance = distance_meters(point, core_point)
        centroid_distance = distance_meters(point, centroid)
        metrics: dict[str, Any] = {
            "candidate_key": candidate["key"],
            "source_kind": candidate["source_kind"],
            "source_poi_id": candidate.get("poi_id"),
            "source_kinds": candidate.get("source_kinds", []),
            "city_core_name": core["name"],
            "city_core_poi_id": core["poi_id"],
            "distance_to_city_core_meters": round(core_distance),
            "distance_to_attraction_centroid_meters": round(centroid_distance),
            "provenance": "verified_multi_area",
        }
        if core_distance > limits.core_distance_meters:
            return None, "city_core_distance_gate", False
        if centroid_distance > limits.centroid_distance_meters:
            return None, "attraction_centroid_distance_gate", False
        partial = False
        metro_walk: int | None = None
        station_id: str | None = None
        metro_status = "not_required"
        # Public-transit preference has one genuine local hard gate: actual
        # walking distance to a metro entrance.  A provider failure is an
        # explicit unknown/partial risk, not an excuse to discard the whole
        # area; a measured distance over 1km remains a hard rejection.
        if transportation == "public_transit":
            metro_status = "unknown"
            if candidate["source_kind"] == "metro_station" and candidate.get("poi_id"):
                metro_walk, station_id, metro_status = 0, candidate["poi_id"], "verified"
            else:
                try:
                    rows = await self._call(
                        "nearby_metro_entrances", point, radius_meters=1500, limit=5, _budget=budget
                    )
                    entrances = [_coerce_poi(item) for item in rows or []]
                    entrances = [item for item in entrances if item is not None]
                    nearest = min(
                        entrances,
                        key=lambda item: (distance_meters(point, item.location), item.poi_id),
                        default=None,
                    )
                    if nearest is not None:
                        station_id = nearest.poi_id
                        route = await self._call(
                            "route", point, nearest.location, city=city, mode="walking", _budget=budget
                        )
                        distance, _duration, walking, _transfers = _route_metrics(route)
                        metro_walk, metro_status = walking or distance, "verified"
                    else:
                        partial = True
                except HotelAmapError as exc:
                    if exc.code == "hotel_external_budget_exhausted":
                        raise
                    partial = True
                except (TypeError, ValueError):
                    partial = True
            if metro_walk is not None and metro_walk > min(limits.metro_walk_meters, self.metro_walk_max_meters):
                return None, "metro_walk_gate", partial
        metrics.update(metro_walk_meters=metro_walk, station_poi_id=station_id, metro_status=metro_status)

        # Check the remaining route hard gate before spending a supply lookup.
        # This matters for citywide candidates that are geometrically inside
        # the envelope but still have an over-limit/failed transit connection
        # to the verified core.
        try:
            route = await self._call(
                "route", point, core_point, city=city,
                mode="transit" if transportation == "public_transit" else "driving",
                _budget=budget,
            )
            _distance, core_seconds, _walking, core_transfers = _route_metrics(route)
        except HotelAmapError as exc:
            if exc.code == "hotel_external_budget_exhausted":
                raise
            return None, "city_core_route_failed", partial
        if core_seconds > limits.core_transit_seconds:
            return None, "city_core_transit_gate", partial
        metrics.update(city_core_transit_seconds=core_seconds, city_core_transfer_count=core_transfers)

        # Supply is useful evidence and a risk flag, not a universal central /
        # balanced hard gate.  Value selection below additionally requires a
        # verified commercial source/evidence, so a residential metro station
        # cannot become a value card simply because its other routes are good.
        supply: list[HotelPOI] = []
        supply_status = "unknown"
        try:
            rows = await self._call(
                "nearby_commercial_supply", point, radius_meters=1800, limit=30, _budget=budget
            )
        except HotelAmapError as exc:
            if exc.code == "hotel_external_budget_exhausted":
                raise
            rows = []
            partial = True
            supply_status = "failed"
        except Exception:
            rows = []
            partial = True
            supply_status = "failed"
        if supply_status != "failed":
            supply = [_coerce_poi(item) for item in rows or []]
            supply = [item for item in supply if item is not None]
            supply_status = "success" if supply else "partial"
            partial = partial or not supply
        counts = Counter(category for item in supply for category in poi_categories(item))
        source_commercial = self._has_commercial_source(candidate)
        if source_commercial:
            # The candidate's own filtered commercial POI is evidence even
            # when the union snapshot is dominated by another category.
            counts["commercial"] = max(1, counts.get("commercial", 0))
        fallback_used = False
        fallback_names: list[str] = []
        # A type-union snapshot can be dominated by mall-internal POIs.  Keep
        # the bounded hotel backfill when commercial+dining are present, but a
        # missing/failed backfill is only a partial supply risk now.
        if counts.get("commercial", 0) >= 1 and counts.get("dining", 0) >= 1 and counts.get("hotel", 0) == 0:
            try:
                fallback_rows = await self._call(
                    "nearby_hotels", point, radius_meters=1800, limit=5, _budget=budget
                )
            except HotelAmapError as exc:
                if exc.code == "hotel_external_budget_exhausted":
                    raise
                fallback_rows = []
                partial = True
            except Exception:
                fallback_rows = []
                partial = True
            fallback = [_coerce_poi(item) for item in fallback_rows or []]
            fallback = [item for item in fallback if item is not None]
            if fallback:
                fallback_used = True
                fallback_names = [item.name for item in fallback[:5]]
                supply.extend(fallback)
                # nearby_hotels is a hotel-only provider method; count every
                # valid returned POI even if a small fake omitted poi_type.
                counts["hotel"] += len(fallback)
        metrics["commercial_evidence"] = {
            "commercial_count": counts["commercial"],
            "dining_count": counts["dining"],
            "hotel_count": counts["hotel"],
            "poi_names": [item.name for item in supply if poi_categories(item)][:6],
            "hotel_fallback_used": fallback_used,
            "hotel_fallback_poi_names": fallback_names,
            "status": supply_status,
            "risk": "partial" if supply_status != "success" or any(counts.get(category, 0) < 1 for category in ("commercial", "dining", "hotel")) else None,
            "source_verified": source_commercial,
            "source_ref": f"amap:commercial-supply:{candidate['key']}",
        }
        if metrics["commercial_evidence"]["risk"]:
            partial = True

        # Attraction routes are decision evidence rather than hard gates.  A
        # candidate with a trusted core route can still be kept when all (or
        # most) individual attraction routes are unknown.
        durations: list[int] = []
        transfers = 0
        covered: list[str] = []
        missing: list[str] = []
        route_failures: list[str] = []
        route_mode = "transit" if transportation == "public_transit" else "driving"
        route_results = await asyncio.gather(
            *(
                self._attraction_route(
                    point,
                    anchor["location"],
                    city=city,
                    mode=route_mode,
                    budget=budget,
                )
                for anchor in anchors
            ),
            return_exceptions=True,
        )
        for anchor, result in zip(anchors, route_results):
            if isinstance(result, HotelAmapError):
                if result.code == "hotel_external_budget_exhausted":
                    raise result
                missing.append(anchor["name"])
                route_failures.append(anchor["name"])
                partial = True
                continue
            if isinstance(result, BaseException):
                raise result
            _distance, duration, _walking, transfer_count = _route_metrics(result)
            if duration > limits.anchor_transit_seconds:
                missing.append(anchor["name"])
                route_failures.append(anchor["name"])
                partial = True
                continue
            durations.append(duration)
            transfers += transfer_count
            covered.append(anchor["name"])
        total_weight = sum(2 if item.get("must") else 1 for item in anchors)
        covered_weight = sum(2 if item.get("must") else 1 for item in anchors if item["name"] in covered)
        must_total = sum(1 for item in anchors if item.get("must"))
        must_covered = sum(1 for item in anchors if item.get("must") and item["name"] in covered)
        coverage = covered_weight / total_weight if total_weight else 0
        must_coverage = must_covered / must_total if must_total else 0
        route_status = "complete" if not missing else "partial" if covered else "unknown"
        metrics.update(
            total_transit_seconds=sum(durations) if durations else None,
            worst_leg_seconds=max(durations, default=None),
            transfer_count=transfers if durations else None,
            anchor_coverage={
                "covered": len(covered),
                "total": len(anchors),
                "ratio": round(coverage, 3),
                "must_covered": must_covered,
                "must_total": must_total,
                "must_ratio": round(must_coverage, 3),
                "covered_names": covered[:8],
                "unknown_names": missing[:8],
                "slow_names": route_failures[:8],
            },
            benefit_attractions=covered[:3],
            route_status=route_status,
            price_tendency_hypothesis={"kind": "potentially_lower", "is_fact": False},
        )
        return {
            "key": candidate["key"],
            "name": candidate["name"],
            "longitude": candidate["longitude"],
            "latitude": candidate["latitude"],
            "radius_meters": 1500,
            "source_kind": "derived",
            "metrics": metrics,
        }, None, partial

    @staticmethod
    def _select(evaluated: list[dict], limits: HotelAreaLimits) -> list[tuple[str, dict]]:
        if not evaluated:
            return []

        def route_quality(item: dict) -> int:
            status = (item.get("metrics") or {}).get("route_status")
            return {"complete": 0, "partial": 1, "unknown": 2}.get(status, 2)

        def metric(item: dict, name: str, default: float = 2**31) -> float:
            value = (item.get("metrics") or {}).get(name)
            return default if value is None else float(value)

        central = min(
            evaluated,
            key=lambda item: (
                route_quality(item),
                metric(item, "total_transit_seconds"),
                metric(item, "city_core_transit_seconds"),
                metric(item, "distance_to_city_core_meters"),
                item["key"],
            ),
        )
        selected = [("central_convenience", central)]
        central_point = Location(longitude=central["longitude"], latitude=central["latitude"])
        distinct = [
            item for item in evaluated if item["key"] != central["key"] and distance_meters(
                Location(longitude=item["longitude"], latitude=item["latitude"]), central_point
            ) >= limits.min_area_separation_meters
        ]
        if not distinct:
            return selected
        balanced = min(
            distinct,
            key=lambda item: (
                route_quality(item),
                metric(item, "worst_leg_seconds"),
                metric(item, "transfer_count"),
                metric(item, "distance_to_attraction_centroid_meters"),
                item["key"],
            ),
        )
        selected.append(("balanced", balanced))
        remaining = [item for item in distinct if item["key"] != balanced["key"]]
        # A value card must be backed by the commercial candidate's own
        # verified hub/street signal or by an equivalent supply snapshot.  In
        # particular, do not relabel an ordinary residential metro station as
        # a value area merely because it is farther from the core.
        value = [
            item for item in remaining
            if (
                bool((item.get("metrics") or {}).get("commercial_evidence", {}).get("source_verified"))
                or bool((item.get("metrics") or {}).get("commercial_evidence", {}).get("commercial_count"))
            )
            and all(distance_meters(
                Location(longitude=item["longitude"], latitude=item["latitude"]),
                Location(longitude=chosen[1]["longitude"], latitude=chosen[1]["latitude"]),
            ) >= limits.min_area_separation_meters for chosen in selected)
        ]
        # A third card should explain a real trade-off.  It needs at least one
        # known attraction route in addition to the commercial evidence; an
        # all-unknown attraction matrix remains available as a central or
        # balanced fallback but is too weak to advertise as value.
        value = [
            item for item in value
            if ((item.get("metrics") or {}).get("anchor_coverage") or {}).get("covered", 0) >= 1
        ]
        if value:
            selected.append(("value_potential", max(value, key=lambda item: (
                metric(item, "distance_to_city_core_meters", 0),
                (item.get("metrics") or {}).get("commercial_evidence", {}).get("commercial_count", 0),
                -metric(item, "total_transit_seconds", 2**31),
                item["key"],
            ))))
        return selected

    @staticmethod
    def _candidate_call_upper_bound(
        candidate: dict, anchor_count: int, transportation: str = "public_transit"
    ) -> int:
        """Worst-case calls for one candidate, excluding final hotels."""

        # metro-origin candidates already carry a verified entrance; all other
        # sources need a nearby-entrance search plus one walking route when
        # public transit is actually requested. Taxi-only discovery skips that
        # evidence entirely.
        entrance_calls = 0 if transportation != "public_transit" or candidate["source_kind"] == "metro_station" else 2
        # Reserve one conditional hotel-supply fallback in the worst case.
        return entrance_calls + 1 + 1 + anchor_count + 1

    async def discover(
        self,
        plan: dict,
        city: str,
        budget: ExternalCallBudget,
        *,
        transportation: str = "public_transit",
    ) -> tuple[list[dict], bool, dict[str, Any]]:
        run = _DiscoveryRun(budget, self.route_concurrency)
        token = self._active_run.set(run)
        started_ns = monotonic_ns()
        try:
            async with _provider_discovery_scope(self.amap):
                try:
                    result = await self._discover(
                        plan, city, budget, transportation=transportation
                    )
                    run.set_stage("total", started_ns)
                    areas, partial, summary = result
                    summary["performance"] = run.snapshot()
                    return areas, partial, summary
                finally:
                    await run.cancel_and_drain()
        finally:
            self._active_run.reset(token)

    async def _discover(
        self,
        plan: dict,
        city: str,
        budget: ExternalCallBudget,
        *,
        transportation: str = "public_transit",
    ) -> tuple[list[dict], bool, dict[str, Any]]:
        run = self._active_run.get()
        if run is None:
            raise RuntimeError("multi-area discover must run inside its request scope")
        anchors = self._anchors(plan)
        if not anchors:
            raise HotelAmapError("hotel_anchor_missing", "行程没有可用于酒店区域计算的景点坐标", retryable=False)
        points = [item["location"] for item in anchors]
        centroid = Location(
            longitude=sum(point.longitude for point in points) / len(points),
            latitude=sum(point.latitude for point in points) / len(points),
        )
        limits = area_limits_for_anchors(points)
        stage_started = monotonic_ns()
        cores, core_summary = await self._cores(city, budget)
        run.set_stage("core_verification", stage_started)
        stage_started = monotonic_ns()
        candidates, source_partial, candidate_budget_limited, citywide_status = await self._candidate_set(
            city,
            cores, anchors, centroid, budget
        )
        run.set_stage("candidate_discovery", stage_started)
        if not candidates:
            if candidate_budget_limited:
                raise HotelAmapError(
                    "hotel_external_budget_exhausted",
                    "酒店区域外部调用预算不足，无法保留酒店核查调用",
                    retryable=False,
                )
            raise HotelAmapError("hotel_area_candidates_missing", "没有形成可核查的主城区区域候选", retryable=True)
        stage_started = monotonic_ns()
        preselected, preselection = self._cheap_preselect(
            candidates,
            core=cores[0],
            anchors=anchors,
            centroid=centroid,
            limits=limits,
        )
        run.set_stage("candidate_preselection", stage_started)
        if not preselected:
            reasons = ",".join(
                f"{key}:{value}" for key, value in preselection["cheap_rejection_reasons"].items()
            ) or "no_geometry_eligible_candidate"
            raise HotelAmapError(
                "hotel_area_candidates_missing",
                f"没有形成可核查的主城区区域候选（{reasons}）",
                retryable=True,
            )
        evaluated: list[dict] = []
        failures: Counter[str] = Counter()
        # Preserve the cheap hard-gate failures in the funnel, while keeping
        # provider/route failure reasons separate for the cards' warning text.
        failures.update(preselection["cheap_rejection_reasons"])
        source_or_core_partial = source_partial or core_summary.get("status") == "partial"
        budget_limited = candidate_budget_limited
        accepted_route_partial = False
        expensive_checks = 0
        # Leave room for the final nearby-hotel calls; a budget exhaustion is
        # explicit rather than silently returning an unverified card.
        stage_started = monotonic_ns()
        for candidate in preselected:
            required = self._candidate_call_upper_bound(candidate, len(anchors), transportation)
            if budget.used + required + 3 > budget.maximum:
                budget_limited = True
                break
            try:
                accepted, reason, candidate_partial = await self._evaluate(
                    candidate,
                    city=city,
                    core=cores[0],
                    anchors=anchors,
                    centroid=centroid,
                    limits=limits,
                    budget=budget,
                    transportation=transportation,
                )
                expensive_checks += 1
            except HotelAmapError as exc:
                if exc.code == "hotel_external_budget_exhausted":
                    budget_limited = True
                    break
                raise
            if accepted is not None:
                evaluated.append(accepted)
                # A rejected candidate's unknown route is retained below as a
                # failure reason, but must not contaminate the final status.
                accepted_route_partial = accepted_route_partial or candidate_partial
            elif reason:
                failures[reason] += 1
        run.set_stage("candidate_evaluation", stage_started)
        stage_started = monotonic_ns()
        selected = self._select(evaluated, limits)
        run.set_stage("selection", stage_started)
        if not selected:
            if budget_limited:
                raise HotelAmapError(
                    "hotel_external_budget_exhausted",
                    "酒店区域外部调用预算不足，无法保留已验证区域",
                    retryable=False,
                )
            reasons = ",".join(f"{key}:{value}" for key, value in sorted(failures.items())) or "no_eligible_candidate"
            raise HotelAmapError("hotel_route_unavailable", f"无法形成可信酒店区域（{reasons}）", retryable=True)
        areas: list[dict] = []
        labels = {
            "central_convenience": "中心便利",
            "balanced": "均衡",
            "value_potential": "主城区价值型次中心",
        }
        for strategy, area in selected:
            metrics = dict(area["metrics"])
            metrics.update(strategy_kind=strategy, strategy_label=labels[strategy])
            areas.append({**area, "metrics": metrics})
        summary = {
            "area_discovery": "multi_area",
            "core": core_summary,
            "limits": {
                "core_distance_meters": limits.core_distance_meters,
                "centroid_distance_meters": limits.centroid_distance_meters,
                "core_transit_seconds": limits.core_transit_seconds,
                "anchor_transit_seconds": limits.anchor_transit_seconds,
                "metro_walk_meters": limits.metro_walk_meters,
                "min_anchor_coverage": limits.min_anchor_coverage,
            },
            "candidate_count": len(candidates),
            "candidate_source_counts": dict(sorted(Counter(item["source_kind"] for item in candidates).items())),
            "candidate_preselection_count": preselection["preselected_count"],
            "preselected_candidate_count": preselection["preselected_count"],
            "expensive_check_count": expensive_checks,
            "expensive_candidate_count": expensive_checks,
            "skipped_candidate_count": max(0, len(candidates) - expensive_checks),
            "candidate_preselection": preselection,
            "citywide_commercial_hubs": citywide_status,
            "eligible_candidate_count": len(evaluated),
            "selected_strategy_kinds": [strategy for strategy, _area in selected],
            "failure_reasons": dict(sorted(failures.items())),
            "route_partial": source_or_core_partial or budget_limited or accepted_route_partial,
            "budget_limited": budget_limited,
            "selection_warning": "fewer_than_two_geographically_distinct_areas" if len(selected) < 2 else None,
            "anchor_count": len(anchors),
            "attraction_centroid": centroid.model_dump(mode="json"),
            "external_calls": budget.used,
        }
        final_partial = source_or_core_partial or budget_limited or accepted_route_partial
        return areas, final_partial or len(selected) < 2, summary
