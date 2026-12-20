"""Bounded hotel-area discovery and lifecycle integration.

Batch 3 evidence and strategy selection live in ``hotel_multi_area``.  This
module keeps the existing single-area helpers for old sessions and owns only
the worker-facing persistence flow.
"""

import asyncio
from time import monotonic_ns

from ..adapters.hotel.amap import HotelAmapError, HotelAmapProvider, HotelPOI
from ..models.jobs import JobTargetKind, JobType
from ..models.schemas import Location
from ..repositories.hotel_city_core_repository import HotelCityCoreRepository
from ..repositories.hotel_session_repository import HotelSessionRepository
from ..repositories.job_repository import Job
from .hotel_multi_area import (
    ExternalCallBudget,
    HotelMultiAreaPlanner,
    distance_meters as _distance_meters,
    record_performance_call,
    record_performance_stage,
)
from .knowledge_pipeline import PipelineError


def trip_anchor_locations(plan: dict) -> list[Location]:
    """Return the first and last located attraction of each day (legacy path)."""

    anchors: list[Location] = []
    seen: set[tuple[float, float]] = set()
    for day in plan.get("days", []):
        located = [item for item in day.get("attractions", []) if item.get("location")]
        for item in (located[:1] + located[-1:] if located else []):
            location = Location.model_validate(item["location"])
            key = (location.longitude, location.latitude)
            if key not in seen:
                seen.add(key)
                anchors.append(location)
    return anchors


def _prescore_stations(
    stations: list[HotelPOI], anchors: list[Location], limit: int, *, spacing_meters: int = 750
) -> list[HotelPOI]:
    """Choose a deterministic, spatially diverse legacy route shortlist."""

    ranked = sorted(
        stations,
        key=lambda station: (
            sum(_distance_meters(station.location, anchor) for anchor in anchors),
            max(_distance_meters(station.location, anchor) for anchor in anchors),
            station.poi_id,
        ),
    )
    selected: list[HotelPOI] = []
    deferred: list[HotelPOI] = []
    for station in ranked:
        if len(selected) >= limit:
            break
        if all(_distance_meters(station.location, other.location) >= spacing_meters for other in selected):
            selected.append(station)
        else:
            deferred.append(station)
    if len(selected) < limit:
        selected.extend(deferred[: limit - len(selected)])
    return selected


class HotelDiscoveryPipeline:
    def __init__(
        self,
        repository: HotelSessionRepository,
        amap: HotelAmapProvider,
        *,
        core_repository: HotelCityCoreRepository | None = None,
        core_proposer=None,
        max_external_calls: int = 300,
        walk_fallback_max_meters: int = 2000,
        station_candidate_limit: int = 8,
        route_concurrency: int = 4,
        area_route_concurrency: int = 2,
    ) -> None:
        self.repository = repository
        self.amap = amap
        self.max_external_calls = max_external_calls
        self.walk_fallback_max_meters = walk_fallback_max_meters
        if not 1 <= station_candidate_limit <= 20:
            raise ValueError("station candidate limit is outside supported range")
        if not 1 <= route_concurrency <= 16:
            raise ValueError("route concurrency is outside supported range")
        if (
            isinstance(area_route_concurrency, bool)
            or not isinstance(area_route_concurrency, int)
            or not 1 <= area_route_concurrency <= 4
        ):
            raise ValueError("area route concurrency must be between 1 and 4")
        self.station_candidate_limit = station_candidate_limit
        self.route_concurrency = route_concurrency
        self.area_route_concurrency = area_route_concurrency
        self.core_repository = core_repository or (
            HotelCityCoreRepository(repository.database)
            if repository is not None and hasattr(repository, "database")
            else None
        )
        self.multi_area = (
            HotelMultiAreaPlanner(
                amap,
                self.core_repository,
                core_proposer=core_proposer,
                metro_walk_max_meters=min(1000, walk_fallback_max_meters),
                route_concurrency=area_route_concurrency,
            )
            if self.core_repository is not None and hasattr(amap, "nearby_commercial_supply")
            else None
        )

    async def process(self, job: Job) -> None:
        scope_factory = getattr(self.amap, "discovery_scope", None)
        if callable(scope_factory):
            async with scope_factory():
                await self._process(job)
            return
        await self._process(job)

    async def _process(self, job: Job) -> None:
        if job.target_kind != JobTargetKind.HOTEL_SEARCH_SESSION or job.job_type != JobType.HOTEL_DISCOVER:
            raise PipelineError("hotel_job_target_invalid", "酒店发现任务非法", retryable=False)
        process_started_ns = monotonic_ns()
        self.repository.mark_discovering(job.target_id)
        try:
            data = self.repository.load_discovery_input(job.target_id)
            anchors = trip_anchor_locations(data["plan"])
            if not anchors:
                raise HotelAmapError(
                    "hotel_anchor_missing", "行程没有可用于酒店区域计算的首尾坐标", retryable=False
                )
            budget = ExternalCallBudget(self.max_external_calls)
            multi_summary: dict = {}
            if self.multi_area is not None:
                areas, partial, multi_summary = await self.multi_area.discover(
                    data["plan"], data["city"], budget,
                    transportation=data["context"].transportation.value,
                )
            elif data["context"].transportation.value == "public_transit":
                areas, partial = await self._transit_areas(anchors, data["city"], budget)
            else:
                areas, partial = await self._taxi_areas(anchors, budget)
            if not areas:
                raise HotelAmapError("hotel_route_unavailable", "无法形成可信酒店区域", retryable=True)
            performance = multi_summary.get("performance")
            hotel_started_ns = monotonic_ns()
            try:
                hotels = await self._discover_hotels(areas, budget, performance=performance)
            finally:
                record_performance_stage(
                    performance, "hotel_lookup", monotonic_ns() - hotel_started_ns
                )
            if isinstance(performance, dict):
                performance["scope"] = "hotel_discovery"
                record_performance_stage(
                    performance, "pipeline_pre_persistence", monotonic_ns() - process_started_ns
                )
                performance["external_calls"] = budget.used
            self.repository.save_discovery(
                job.target_id,
                areas=areas,
                hotels=hotels,
                status="partial" if partial else "ready",
                summary={
                    "anchor_count": len(anchors),
                    "area_count": len(areas),
                    "discovered_hotel_count": len(hotels),
                    **multi_summary,
                    "external_calls": budget.used,
                },
            )
            self.repository.record_attempt(
                job.target_id,
                provider="amap",
                purpose="hotel_discovery",
                target_ref=f"session:{job.target_id}",
                status="succeeded",
                attempt_no=job.attempt_count,
                error_code="partial_routes" if partial else None,
            )
        except HotelAmapError as exc:
            self.repository.record_attempt(
                job.target_id,
                provider="amap",
                purpose="hotel_discovery",
                target_ref=f"session:{job.target_id}",
                status="not_configured" if exc.code == "amap_not_configured" else "failed",
                attempt_no=job.attempt_count,
                error_code=exc.code,
                error_message=str(exc),
            )
            self.repository.mark_failed(job.target_id, exc.code, str(exc))
            raise PipelineError(exc.code, str(exc), retryable=exc.retryable) from exc

    async def _transit_areas(
        self, anchors: list[Location], city: str, budget: ExternalCallBudget
    ) -> tuple[list[dict], bool]:
        centroid = Location(
            longitude=sum(item.longitude for item in anchors) / len(anchors),
            latitude=sum(item.latitude for item in anchors) / len(anchors),
        )
        stations: dict[str, HotelPOI] = {}
        for origin in [*anchors, centroid]:
            budget.consume()
            for station in await self.amap.nearby_metro_entrances(origin):
                stations.setdefault(station.poi_id, station)
                if len(stations) >= 20:
                    break
            if len(stations) >= 20:
                break
        prescored = _prescore_stations(list(stations.values()), anchors, self.station_candidate_limit)
        semaphore = asyncio.Semaphore(self.route_concurrency)

        async def call_route(station: HotelPOI, anchor: Location):
            async with semaphore:
                budget.consume()
                try:
                    return await self.amap.route(station.location, anchor, city=city, mode="transit")
                except HotelAmapError as exc:
                    if exc.code != "hotel_route_unavailable":
                        raise
                    if _distance_meters(station.location, anchor) > self.walk_fallback_max_meters:
                        raise
                    budget.consume()
                    walking = await self.amap.route(station.location, anchor, city=city, mode="walking")
                    if walking.distance_meters > self.walk_fallback_max_meters:
                        raise HotelAmapError(
                            "hotel_route_unavailable", "步行距离超过酒店区域硬门", retryable=False
                        )
                    return walking

        async def score_station(station: HotelPOI):
            results = await asyncio.gather(
                *(call_route(station, anchor) for anchor in anchors), return_exceptions=True
            )
            if any(isinstance(result, HotelAmapError) for result in results):
                return None
            if any(isinstance(result, Exception) for result in results):
                raise next(result for result in results if isinstance(result, Exception))
            durations = [route.duration_seconds for route in results]
            return ((sum(durations), max(durations), sum(route.transfer_count for route in results), station.poi_id), station)

        scored_results = await asyncio.gather(
            *(score_station(station) for station in prescored), return_exceptions=True
        )
        scored: list[tuple[tuple[int, int, int, str], HotelPOI]] = []
        partial = False
        for result in scored_results:
            if isinstance(result, HotelAmapError):
                partial = True
            elif isinstance(result, Exception):
                raise result
            elif result is None:
                partial = True
            else:
                scored.append(result)
        selected: list[tuple[tuple[int, int, int, str], HotelPOI]] = []
        for item in sorted(scored, key=lambda value: value[0]):
            if all(_distance_meters(item[1].location, chosen[1].location) >= 1500 for chosen in selected):
                selected.append(item)
            if len(selected) == 3:
                break
        return [
            {
                "key": station.poi_id,
                "name": station.name,
                "longitude": station.longitude,
                "latitude": station.latitude,
                "metrics": {
                    "total_transit_seconds": score[0],
                    "worst_leg_seconds": score[1],
                    "transfer_count": score[2],
                    "station_poi_id": station.poi_id,
                },
            }
            for score, station in selected
        ], partial

    async def _taxi_areas(
        self, anchors: list[Location], budget: ExternalCallBudget
    ) -> tuple[list[dict], bool]:
        first = min(
            range(len(anchors)),
            key=lambda index: (
                sum(_distance_meters(anchors[index], other) for other in anchors),
                anchors[index].longitude,
                anchors[index].latitude,
            ),
        )
        chosen = [first]
        while len(chosen) < min(3, len(anchors)):
            remaining = [index for index in range(len(anchors)) if index not in chosen]
            next_index = max(
                remaining,
                key=lambda index: (
                    min(_distance_meters(anchors[index], anchors[item]) for item in chosen),
                    -index,
                ),
            )
            if min(_distance_meters(anchors[next_index], anchors[item]) for item in chosen) < 1500:
                break
            chosen.append(next_index)
        areas: list[dict] = []
        partial = False
        for index in chosen:
            location = anchors[index]
            budget.consume()
            try:
                labels = await self.amap.nearby_labels(location)
            except HotelAmapError:
                labels = []
                partial = True
            label = labels[0] if labels else None
            key = label.poi_id if label else f"manual:{location.longitude:.6f},{location.latitude:.6f}"
            areas.append(
                {
                    "key": key,
                    "name": label.name if label else "行程锚点区域",
                    "longitude": location.longitude,
                    "latitude": location.latitude,
                    "metrics": {"medoid_anchor_index": index},
                }
            )
        return areas, partial

    async def _discover_hotels(
        self,
        areas: list[dict],
        budget: ExternalCallBudget,
        *,
        performance: dict | None = None,
    ) -> list[dict]:
        hotels: list[dict] = []
        seen: set[str] = set()
        for area in areas:
            budget.consume()
            started_ns = monotonic_ns()
            try:
                rows = await self.amap.nearby_hotels(
                    Location(longitude=area["longitude"], latitude=area["latitude"])
                )
            except asyncio.CancelledError:
                record_performance_call(
                    performance, "nearby_hotels", monotonic_ns() - started_ns,
                    error_code="cancelled",
                )
                raise
            except HotelAmapError as exc:
                record_performance_call(
                    performance, "nearby_hotels", monotonic_ns() - started_ns,
                    error_code=exc.code,
                )
                raise
            except Exception:
                record_performance_call(
                    performance, "nearby_hotels", monotonic_ns() - started_ns,
                    error_code="provider_error",
                )
                raise
            else:
                record_performance_call(
                    performance, "nearby_hotels", monotonic_ns() - started_ns
                )
            for hotel in rows:
                if hotel.poi_id in seen:
                    continue
                seen.add(hotel.poi_id)
                hotels.append(
                    {
                        "area_key": area["key"],
                        "poi_id": hotel.poi_id,
                        "name": hotel.name,
                        "address": hotel.address,
                        "longitude": hotel.longitude,
                        "latitude": hotel.latitude,
                    }
                )
        return hotels
