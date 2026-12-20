import asyncio
from contextlib import asynccontextmanager
from datetime import date
import sys

import pytest

from app.adapters.hotel.amap import HotelAmapError, HotelPOI, HotelRouteFact
from app.db import Database
from app.models.jobs import JobStatus, JobType
from app.models.hotels import HotelSearchContext, TransportPreference
from app.models.schemas import Location
from app.repositories.hotel_city_core_repository import HotelCityCoreRepository
from app.repositories.hotel_session_repository import HotelSessionRepository
from app.repositories.trip_repository import TripRepository
from app.services.hotel_discovery_pipeline import HotelDiscoveryPipeline
from app.services.job_dispatcher import JobDispatcher
from app.services.hotel_thin_flow import HotelThinFlowService
from app.workers.job_worker import JobWorker
from scripts.validate_hotel_multi_area_chongqing import (
    DEFAULT_ATTRACTIONS,
    DEFAULT_CORE_NAME,
    parse_args,
    selection_outcome,
)
from app.services.hotel_multi_area import (
    ExternalCallBudget,
    HotelMultiAreaPlanner,
    _DiscoveryRun,
    _provider_request_key,
    area_limits_for_anchors,
)
from app.services.hotel_area_rules import poi_categories


def _plan():
    return {
        "city": "测试市",
        "start_date": "2026-09-01",
        "end_date": "2026-09-03",
        "overall_suggestions": "",
        "days": [
            {"date": "2026-09-01", "day_index": 0, "description": "", "transportation": "公共交通", "accommodation": "酒店", "meals": [], "attractions": [{"name": "甲景点", "address": "测试市", "visit_duration": 60, "description": "", "location": {"longitude": 106.58, "latitude": 29.56}}]},
            {"date": "2026-09-02", "day_index": 1, "description": "", "transportation": "公共交通", "accommodation": "酒店", "meals": [], "attractions": [{"name": "乙景点", "address": "测试市", "visit_duration": 60, "description": "", "location": {"longitude": 106.60, "latitude": 29.56}}]},
            {"date": "2026-09-03", "day_index": 2, "description": "", "transportation": "公共交通", "accommodation": "酒店", "meals": [], "attractions": [{"name": "丙景点", "address": "测试市", "visit_duration": 60, "description": "", "location": {"longitude": 106.62, "latitude": 29.56}}]},
        ],
    }


class MultiAreaAmap:
    def __init__(self, *, fail_anchor: float | None = None, fail_core: bool = False, mature: bool = True, ordinary_commercial: bool = False):
        self.fail_anchor = fail_anchor
        self.fail_core = fail_core
        self.mature = mature
        self.ordinary_commercial = ordinary_commercial
        self.calls: list[tuple] = []

    async def nearby_metro_entrances(self, location, **_kwargs):
        self.calls.append(("metro", location.longitude))
        return [
            HotelPOI("metro-central", "中心站", "测试市", 106.580, 29.560, "150500"),
            HotelPOI("metro-balanced", "均衡站", "测试市", 106.600, 29.560, "150500"),
            HotelPOI("metro-value", "次中心站", "测试市", 106.625, 29.560, "150500"),
        ]

    async def nearby_commercial_supply(self, location, **_kwargs):
        self.calls.append(("supply", round(location.longitude, 3)))
        if self.ordinary_commercial:
            suffix = f"{location.longitude:.4f}"
            return [
                HotelPOI(f"retail-{suffix}", "珠宝便利店", "测试市", location.longitude, location.latitude, "060000"),
                HotelPOI(f"food-{suffix}", "餐饮街", "测试市", location.longitude, location.latitude, "050000"),
                HotelPOI(f"hotel-{suffix}", "商务酒店", "测试市", location.longitude, location.latitude, "100000"),
            ]
        if not self.mature:
            return [HotelPOI("mall", "商业综合体", "测试市", location.longitude, location.latitude, "060100")]
        suffix = f"{location.longitude:.4f}"
        return [
            HotelPOI(f"mall-{suffix}", "商业综合体", "测试市", location.longitude, location.latitude, "060100"),
            HotelPOI(f"food-{suffix}", "餐饮街", "测试市", location.longitude, location.latitude, "050000"),
            HotelPOI(f"hotel-{suffix}", "商务酒店", "测试市", location.longitude, location.latitude, "100000"),
        ]

    async def search_commercial_hubs(self, _city, **_kwargs):
        return [
            HotelPOI("hub-remote", "远端大型购物中心", "测试市", 106.680, 29.560, "购物服务;商场;购物中心"),
            HotelPOI("hub-suburb", "郊区购物中心", "测试市", 106.900, 29.560, "购物服务;商场;购物中心"),
        ]

    async def route(self, origin, destination, *, city, mode):
        self.calls.append(("route", round(origin.longitude, 3), round(destination.longitude, 3), mode))
        if mode == "walking":
            return HotelRouteFact(200, 180, 200, 0, mode)
        if self.fail_core and abs(destination.longitude - 106.58) < 0.001:
            raise HotelAmapError("hotel_route_unavailable", "core unavailable", retryable=False)
        if self.fail_anchor is not None and abs(destination.longitude - self.fail_anchor) < 0.001:
            raise HotelAmapError("hotel_route_unavailable", "anchor unavailable", retryable=False)
        distance = abs(origin.longitude - destination.longitude)
        seconds = 600 + int(distance * 10000)
        return HotelRouteFact(1000, seconds, 100, 1 if distance > 0.015 else 0, mode)

    async def nearby_hotels(self, location, **_kwargs):
        return [HotelPOI(
            f"hotel-{location.longitude:.4f}", "候选酒店", "测试市",
            location.longitude, location.latitude, "100000",
        )]

    async def search_city_core(self, city, name, **_kwargs):
        return [HotelPOI("core-poi", name, city, 106.58, 29.56, "风景名胜")]


class ScopedMultiAreaAmap(MultiAreaAmap):
    def __init__(self):
        super().__init__()
        self.scope_entries = 0
        self.scope_exits = 0
        self.scope_depth = 0
        self.peak_scope_depth = 0

    @asynccontextmanager
    async def discovery_scope(self):
        self.scope_entries += 1
        self.scope_depth += 1
        self.peak_scope_depth = max(self.peak_scope_depth, self.scope_depth)
        try:
            yield
        finally:
            self.scope_depth -= 1
            self.scope_exits += 1


class DelayedRouteAmap(MultiAreaAmap):
    """Deterministic delayed provider for bounded-concurrency regression tests."""

    def __init__(self):
        super().__init__()
        self.active_routes = 0
        self.peak_routes = 0
        self.started_destinations: list[float] = []
        self.completed_destinations: list[float] = []

    async def route(self, origin, destination, *, city, mode):
        self.active_routes += 1
        self.peak_routes = max(self.peak_routes, self.active_routes)
        self.started_destinations.append(destination.longitude)
        try:
            # Deliberately complete a later anchor before an earlier one.
            delay = {106.58: 0.025, 106.60: 0.012, 106.62: 0.001}.get(
                round(destination.longitude, 3), 0.003
            )
            await asyncio.sleep(delay)
            return await super().route(origin, destination, city=city, mode=mode)
        finally:
            self.completed_destinations.append(destination.longitude)
            self.active_routes -= 1


class UnionWithoutHotels(MultiAreaAmap):
    def __init__(self, fallback_hotels):
        super().__init__()
        self.fallback_hotels = fallback_hotels
        self.hotel_calls = []

    async def nearby_commercial_supply(self, location, **_kwargs):
        suffix = f"{location.longitude:.4f}"
        return [
            HotelPOI(f"mall-{suffix}", "商业综合体", "测试市", location.longitude, location.latitude, "购物服务;商场;购物中心"),
            HotelPOI(f"food-{suffix}", "餐饮街", "测试市", location.longitude, location.latitude, "餐饮服务;中餐厅"),
        ]

    async def nearby_hotels(self, location, **kwargs):
        self.hotel_calls.append((location.longitude, kwargs))
        return self.fallback_hotels


def _core_repo(tmp_path):
    database = Database(tmp_path)
    database.initialize()
    repository = HotelCityCoreRepository(database)
    repository.save_verified(
        "测试市",
        name="城市核心",
        amap_poi_id="core-poi",
        longitude=106.58,
        latitude=29.56,
        source_kind="provider_verified",
        source_ref="fixture:core",
    )
    return repository


@pytest.mark.asyncio
async def test_multi_area_returns_distinct_strategies_with_common_evidence_gates(tmp_path):
    amap = MultiAreaAmap()
    planner = HotelMultiAreaPlanner(amap, _core_repo(tmp_path), core_proposer=lambda _city: pytest.fail("cache must win"))
    areas, partial, summary = await planner.discover(_plan(), "测试市", ExternalCallBudget(300))
    assert [item["metrics"]["strategy_kind"] for item in areas] == [
        "central_convenience", "balanced", "value_potential"
    ]
    assert not partial
    assert len({item["metrics"]["candidate_key"] for item in areas}) == 3
    assert len({round(item["longitude"], 3) for item in areas}) == 3
    for item in areas:
        metrics = item["metrics"]
        assert metrics["city_core_transit_seconds"] <= summary["limits"]["core_transit_seconds"]
        assert metrics["metro_walk_meters"] <= summary["limits"]["metro_walk_meters"]
        assert set(metrics["commercial_evidence"]) >= {"commercial_count", "dining_count", "hotel_count"}
        assert metrics["price_tendency_hypothesis"]["is_fact"] is False
    assert summary["core"]["source"] == "local_cache"


@pytest.mark.asyncio
async def test_multi_area_discovery_exposes_bounded_monotonic_performance(tmp_path):
    planner = HotelMultiAreaPlanner(MultiAreaAmap(), _core_repo(tmp_path))
    _areas, _partial, summary = await planner.discover(
        _plan(), "测试市", ExternalCallBudget(300)
    )

    performance = summary["performance"]
    assert performance["schema_version"] == 1
    assert performance["timing_source"] == "monotonic"
    assert set(performance["stage_wall_ms"]) >= {
        "core_verification", "candidate_discovery", "candidate_evaluation", "total"
    }
    assert performance["external_calls"] == summary["external_calls"]
    assert set(performance["cache"]) == {"hits", "inflight_joins"}
    assert performance["cache"]["hits"] >= 1
    assert performance["peak_in_flight_external"] >= 1
    assert performance["peak_in_flight_external"] <= 2
    assert "route" in performance["methods"]
    assert performance["methods"]["route"]["success_count"] >= 1
    assert performance["methods"]["route"]["total_wall_ms"] >= 0
    assert sum(item["call_count"] for item in performance["methods"].values()) == summary["external_calls"]
    serialized = str(performance).casefold()
    assert "api_key" not in serialized and "https://" not in serialized


@pytest.mark.asyncio
async def test_multi_area_route_concurrency_is_bounded_and_order_independent(tmp_path):
    parallel_amap = DelayedRouteAmap()
    parallel = HotelMultiAreaPlanner(
        parallel_amap, _core_repo(tmp_path / "parallel"), route_concurrency=2
    )
    parallel_areas, parallel_partial, parallel_summary = await parallel.discover(
        _plan(), "测试市", ExternalCallBudget(300)
    )
    assert HotelMultiAreaPlanner(MultiAreaAmap(), _core_repo(tmp_path / "default")).route_concurrency == 2
    assert parallel_summary["performance"]["peak_in_flight_external"] <= 2

    serial_amap = DelayedRouteAmap()
    serial = HotelMultiAreaPlanner(
        serial_amap, _core_repo(tmp_path / "serial"), route_concurrency=1
    )
    serial_areas, serial_partial, serial_summary = await serial.discover(
        _plan(), "测试市", ExternalCallBudget(300)
    )

    assert parallel_amap.peak_routes == 2
    assert parallel_amap.completed_destinations != parallel_amap.started_destinations
    assert parallel_areas == serial_areas
    assert parallel_partial == serial_partial
    for summary in (parallel_summary, serial_summary):
        summary.pop("performance", None)
        summary.pop("external_calls", None)
    assert parallel_summary == serial_summary


def test_pipeline_keeps_legacy_route_concurrency_and_bounds_area_routes_separately():
    pipeline = HotelDiscoveryPipeline(None, MultiAreaAmap(), route_concurrency=16)
    assert pipeline.route_concurrency == 16
    assert pipeline.area_route_concurrency == 2
    assert HotelDiscoveryPipeline(None, MultiAreaAmap()).route_concurrency == 4


@pytest.mark.parametrize("value", [0, 5, True, 2.5])
def test_area_route_concurrency_rejects_values_outside_integer_bound(value):
    with pytest.raises(ValueError, match="area route concurrency"):
        HotelDiscoveryPipeline(None, MultiAreaAmap(), area_route_concurrency=value)
    with pytest.raises(ValueError, match="route concurrency"):
        HotelMultiAreaPlanner(MultiAreaAmap(), object(), route_concurrency=value)


@pytest.mark.parametrize("value", [1, 4])
def test_area_route_concurrency_accepts_integer_bounds(value):
    pipeline = HotelDiscoveryPipeline(None, MultiAreaAmap(), area_route_concurrency=value)
    planner = HotelMultiAreaPlanner(MultiAreaAmap(), object(), route_concurrency=value)
    assert pipeline.area_route_concurrency == value
    assert planner.route_concurrency == value


def test_provider_cache_key_includes_method_city_direction_mode_exact_coordinates_and_limits():
    origin = Location(longitude=106.58, latitude=29.56)
    destination = Location(longitude=106.60, latitude=29.56)
    route = _provider_request_key(
        "route", (origin, destination), {"city": "测试市", "mode": "transit"}
    )
    assert route != _provider_request_key(
        "route", (origin, destination), {"city": "另一个市", "mode": "transit"}
    )
    assert route != _provider_request_key(
        "route", (origin, destination), {"city": "测试市", "mode": "walking"}
    )
    assert route != _provider_request_key(
        "route", (destination, origin), {"city": "测试市", "mode": "transit"}
    )
    assert route != _provider_request_key(
        "route",
        (Location(longitude=106.580000000001, latitude=29.56), destination),
        {"city": "测试市", "mode": "transit"},
    )
    metro = _provider_request_key(
        "nearby_metro_entrances", (origin,), {"radius_meters": 1500, "limit": 5}
    )
    assert metro != _provider_request_key(
        "nearby_metro_entrances", (origin,), {"radius_meters": 3000, "limit": 5}
    )
    assert metro != _provider_request_key(
        "nearby_metro_entrances", (origin,), {"radius_meters": 1500, "limit": 20}
    )
    assert metro != _provider_request_key(
        "nearby_commercial_supply", (origin,), {"radius_meters": 1500, "limit": 5}
    )


@pytest.mark.asyncio
async def test_provider_cache_deduplicates_inflight_and_returns_unshared_results(tmp_path):
    class CacheProbe:
        def __init__(self):
            self.calls = 0

        async def search_city_core(self, city, name, *, limit):
            self.calls += 1
            await asyncio.sleep(0.02)
            return [{"city": city, "name": name, "items": [limit]}]

    provider = CacheProbe()
    planner = HotelMultiAreaPlanner(provider, _core_repo(tmp_path))
    budget = ExternalCallBudget(1)
    run = _DiscoveryRun(budget, 2)
    token = planner._active_run.set(run)
    try:
        first, joined = await asyncio.gather(
            planner._call("search_city_core", "测试市", "城市核心", limit=20, _budget=budget),
            planner._call("search_city_core", "测试市", "城市核心", limit=20, _budget=budget),
        )
        first[0]["items"].append("caller mutation")
        cached = await planner._call(
            "search_city_core", "测试市", "城市核心", limit=20, _budget=budget
        )
    finally:
        await run.cancel_and_drain()
        planner._active_run.reset(token)

    assert provider.calls == 1
    assert budget.used == 1
    assert run.inflight_joins == 1
    assert run.cache_hits == 1
    assert joined[0]["items"] == [20]
    assert cached[0]["items"] == [20]


@pytest.mark.asyncio
async def test_provider_results_that_cannot_be_copied_keep_original_uncached_semantics(tmp_path):
    class UncopyableResult:
        def __deepcopy__(self, _memo):
            raise TypeError("not copyable")

    class UncopyableProvider:
        def __init__(self):
            self.calls = 0
            self.result = UncopyableResult()

        async def search_city_core(self, _city, _name, *, _limit=None, **_kwargs):
            self.calls += 1
            return self.result

    provider = UncopyableProvider()
    planner = HotelMultiAreaPlanner(provider, _core_repo(tmp_path))
    budget = ExternalCallBudget(2)
    run = _DiscoveryRun(budget, 2)
    token = planner._active_run.set(run)
    try:
        first = await planner._call(
            "search_city_core", "测试市", "核心", limit=20, _budget=budget
        )
        second = await planner._call(
            "search_city_core", "测试市", "核心", limit=20, _budget=budget
        )
    finally:
        await run.cancel_and_drain()
        planner._active_run.reset(token)

    assert first is provider.result and second is provider.result
    assert provider.calls == budget.used == 2
    assert not run.cache
    assert run.cache_hits == 0


@pytest.mark.asyncio
async def test_provider_cache_does_not_retain_failures_or_cancelled_calls(tmp_path):
    class FailOnce:
        def __init__(self):
            self.calls = 0
            self.started = asyncio.Event()
            self.cancelled = asyncio.Event()

        async def search_city_core(self, city, name, *, limit):
            self.calls += 1
            if self.calls == 1:
                raise HotelAmapError("amap_unavailable", "unavailable", retryable=True)
            if self.calls == 2:
                return [{"city": city, "name": name, "limit": limit}]
            self.started.set()
            try:
                await asyncio.Event().wait()
            finally:
                self.cancelled.set()

    provider = FailOnce()
    planner = HotelMultiAreaPlanner(provider, _core_repo(tmp_path))
    budget = ExternalCallBudget(3)
    run = _DiscoveryRun(budget, 2)
    token = planner._active_run.set(run)
    try:
        with pytest.raises(HotelAmapError, match="unavailable"):
            await planner._call("search_city_core", "测试市", "核心", limit=20, _budget=budget)
        success = await planner._call(
            "search_city_core", "测试市", "核心", limit=20, _budget=budget
        )
        assert success[0]["name"] == "核心"
        pending = asyncio.create_task(
            planner._call("search_city_core", "测试市", "另一个核心", limit=20, _budget=budget)
        )
        await provider.started.wait()
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        await run.cancel_and_drain()
        await provider.cancelled.wait()
    finally:
        planner._active_run.reset(token)

    assert provider.calls == 3
    assert budget.used == 3
    assert _provider_request_key(
        "search_city_core", ("测试市", "核心"), {"limit": 20}
    ) in run.cache
    assert _provider_request_key(
        "search_city_core", ("测试市", "另一个核心"), {"limit": 20}
    ) not in run.cache
    assert not run.in_flight
    assert run.methods["search_city_core"]["failure_counts"] == {
        "amap_unavailable": 1, "cancelled": 1
    }


@pytest.mark.asyncio
async def test_concurrent_discovers_on_one_planner_keep_run_caches_and_budgets_isolated(tmp_path):
    repository = _core_repo(tmp_path)
    baseline_budget = ExternalCallBudget(300)
    baseline_areas, baseline_partial, baseline_summary = await HotelMultiAreaPlanner(
        DelayedRouteAmap(), repository
    ).discover(_plan(), "测试市", baseline_budget)

    planner = HotelMultiAreaPlanner(DelayedRouteAmap(), repository)
    first_budget = ExternalCallBudget(300)
    second_budget = ExternalCallBudget(300)
    first, second = await asyncio.gather(
        planner.discover(_plan(), "测试市", first_budget),
        planner.discover(_plan(), "测试市", second_budget),
    )

    assert first[0] == second[0] == baseline_areas
    assert first[1] == second[1] == baseline_partial
    assert first_budget.used == second_budget.used == baseline_budget.used
    assert first[2]["performance"]["cache"] == second[2]["performance"]["cache"]
    assert (
        first[2]["performance"]["external_calls"]
        == second[2]["performance"]["external_calls"]
        == baseline_summary["external_calls"]
    )


@pytest.mark.asyncio
async def test_nested_discover_restores_outer_task_local_run(tmp_path):
    planner = HotelMultiAreaPlanner(MultiAreaAmap(), _core_repo(tmp_path))
    outer_budget = ExternalCallBudget(5)
    outer_run = _DiscoveryRun(outer_budget, 2)
    token = planner._active_run.set(outer_run)
    try:
        areas, _partial, summary = await planner.discover(
            _plan(), "测试市", ExternalCallBudget(300)
        )
        assert areas and summary["performance"]["external_calls"] > 0
        assert planner._active_run.get() is outer_run
        await planner._call(
            "search_city_core", "测试市", "城市核心", limit=20, _budget=outer_budget
        )
    finally:
        await outer_run.cancel_and_drain()
        planner._active_run.reset(token)
    assert outer_run.external_calls == 1
    assert outer_budget.used == 1


@pytest.mark.asyncio
async def test_cancelled_discover_drains_parallel_route_tasks(tmp_path):
    class BlockingAttractionRouteAmap(MultiAreaAmap):
        def __init__(self):
            super().__init__()
            self.parallel_routes_started = asyncio.Event()
            self.routes_drained = asyncio.Event()
            self.active_attraction_routes = 0

        async def route(self, origin, destination, *, city, mode):
            if mode == "transit" and abs(destination.longitude - 106.58) > 0.0001:
                self.active_attraction_routes += 1
                if self.active_attraction_routes >= 2:
                    self.parallel_routes_started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    self.active_attraction_routes -= 1
                    if self.active_attraction_routes == 0:
                        self.routes_drained.set()
            return await super().route(origin, destination, city=city, mode=mode)

    provider = BlockingAttractionRouteAmap()
    planner = HotelMultiAreaPlanner(provider, _core_repo(tmp_path), route_concurrency=2)
    prior_tasks = set(asyncio.all_tasks())
    discovery = asyncio.create_task(
        planner.discover(_plan(), "测试市", ExternalCallBudget(300))
    )
    await asyncio.wait_for(provider.parallel_routes_started.wait(), timeout=5)
    discovery.cancel()
    with pytest.raises(asyncio.CancelledError):
        await discovery
    await asyncio.wait_for(provider.routes_drained.wait(), timeout=2)
    await asyncio.sleep(0)
    pending = [task for task in asyncio.all_tasks() - prior_tasks if not task.done()]
    assert provider.active_attraction_routes == 0
    assert not pending


@pytest.mark.asyncio
async def test_known_chongqing_hint_is_strictly_verified_and_cached(tmp_path):
    database = Database(tmp_path)
    database.initialize()
    repository = HotelCityCoreRepository(database)
    amap = MultiAreaAmap()
    proposer_called = False

    def proposer(_city):
        nonlocal proposer_called
        proposer_called = True
        return ["模型核心"]

    planner = HotelMultiAreaPlanner(amap, repository, core_proposer=proposer)
    budget = ExternalCallBudget(20)
    cores, summary = await planner._cores("重庆", budget)

    assert [item["name"] for item in cores] == ["解放碑步行街"]
    assert summary["source"] == "known_hint_verified"
    assert summary["failure_reasons"] == {}
    assert not proposer_called
    assert budget.used == 1
    assert [call for call in amap.calls if call[0] == "search_city_core"] == []
    cached = repository.list_verified("重庆")
    assert len(cached) == 1
    assert cached[0].name == "解放碑步行街"
    assert cached[0].source_kind == "provider_verified"
    assert "known-city-core-hint:重庆:解放碑步行街" in cached[0].source_ref


class CoreFallbackAmap(MultiAreaAmap):
    def __init__(self, *, verified_name: str | None = None, ambiguous: bool = False):
        super().__init__()
        self.verified_name = verified_name
        self.ambiguous = ambiguous
        self.core_searches: list[str] = []

    async def search_city_core(self, city, name, **_kwargs):
        self.core_searches.append(name)
        if name == "解放碑步行街":
            return []
        if self.ambiguous:
            return [
                HotelPOI("core-a", name, city, 106.58, 29.56, "风景名胜"),
                HotelPOI("core-b", name, city, 106.581, 29.56, "风景名胜"),
            ]
        if name == self.verified_name:
            return [HotelPOI("llm-core", name, city, 106.58, 29.56, "风景名胜")]
        return []


@pytest.mark.asyncio
async def test_failed_known_hint_falls_back_to_llm_and_records_reason(tmp_path):
    database = Database(tmp_path)
    database.initialize()
    repository = HotelCityCoreRepository(database)
    amap = CoreFallbackAmap(verified_name="模型核心")
    planner = HotelMultiAreaPlanner(amap, repository, core_proposer=lambda _city: ["模型核心"])

    cores, summary = await planner._cores("重庆", ExternalCallBudget(20))

    assert [item["name"] for item in cores] == ["模型核心"]
    assert summary["source"] == "llm_verified"
    assert summary["failure_reasons"] == {"city_core_not_found": 1}
    assert summary["known_hint_failures"] == [{"name": "解放碑步行街", "reason": "city_core_not_found"}]
    assert amap.core_searches == ["解放碑步行街", "模型核心"]
    assert repository.list_verified("重庆")[0].source_kind == "llm_verified"


@pytest.mark.asyncio
async def test_known_hint_and_llm_must_both_pass_strict_unique_gate(tmp_path):
    database = Database(tmp_path)
    database.initialize()
    repository = HotelCityCoreRepository(database)
    amap = CoreFallbackAmap(ambiguous=True)
    planner = HotelMultiAreaPlanner(amap, repository, core_proposer=lambda _city: ["模型核心"])

    with pytest.raises(HotelAmapError) as error:
        await planner._cores("重庆", ExternalCallBudget(20))

    assert error.value.code == "hotel_city_core_unavailable"
    assert "city_core_ambiguous" in str(error.value)
    assert amap.core_searches == ["解放碑步行街", "模型核心"]
    assert repository.list_verified("重庆") == []


@pytest.mark.asyncio
async def test_core_verifier_rejects_substring_match(tmp_path):
    database = Database(tmp_path)
    database.initialize()
    repository = HotelCityCoreRepository(database)

    class SubstringAmap(MultiAreaAmap):
        async def search_city_core(self, city, _name, **_kwargs):
            return [HotelPOI("core-poi", "解放碑步行街", city, 106.58, 29.56, "风景名胜")]

    planner = HotelMultiAreaPlanner(SubstringAmap(), repository)
    poi, reason = await planner._verify_core_name("重庆", "解放碑", ExternalCallBudget(2))

    assert poi is None
    assert reason == "city_core_not_found"


@pytest.mark.asyncio
async def test_retry_uses_known_core_cache_without_llm_or_core_search(tmp_path):
    database = Database(tmp_path)
    database.initialize()
    repository = HotelCityCoreRepository(database)
    first_amap = MultiAreaAmap()
    await HotelMultiAreaPlanner(first_amap, repository, core_proposer=lambda _city: pytest.fail("hint should win"))._cores(
        "重庆", ExternalCallBudget(20)
    )

    class NoCoreCallsAmap(MultiAreaAmap):
        async def search_city_core(self, *_args, **_kwargs):
            pytest.fail("cached core must avoid provider core search")

    second_amap = NoCoreCallsAmap()
    second = HotelMultiAreaPlanner(
        second_amap, repository, core_proposer=lambda _city: pytest.fail("cached core must avoid LLM")
    )
    cores, summary = await second._cores("重庆", ExternalCallBudget(20))

    assert [item["name"] for item in cores] == ["解放碑步行街"]
    assert summary["source"] == "local_cache"


@pytest.mark.asyncio
async def test_unknown_city_proposal_is_verified_and_cached(tmp_path):
    database = Database(tmp_path)
    database.initialize()
    repository = HotelCityCoreRepository(database)
    amap = MultiAreaAmap()
    planner = HotelMultiAreaPlanner(amap, repository, core_proposer=lambda _city: ["城市核心"])
    areas, _partial, summary = await planner.discover(_plan(), "测试市", ExternalCallBudget(300))
    assert areas and summary["core"]["source"] == "llm_verified"
    assert repository.list_verified("测试市")[0].amap_poi_id == "core-poi"


@pytest.mark.asyncio
async def test_partial_anchor_routes_keep_area_with_unknown_anchor(tmp_path):
    amap = MultiAreaAmap(fail_anchor=106.62)
    planner = HotelMultiAreaPlanner(amap, _core_repo(tmp_path))
    areas, partial, summary = await planner.discover(_plan(), "测试市", ExternalCallBudget(300))
    assert areas and partial
    assert summary["route_partial"] is True
    assert any(item["metrics"]["anchor_coverage"]["unknown_names"] for item in areas)
    assert all(item["metrics"]["route_status"] == "partial" for item in areas)


@pytest.mark.asyncio
async def test_city_core_route_is_hard_but_supply_degrades_to_partial(tmp_path):
    with pytest.raises(HotelAmapError) as core_error:
        await HotelMultiAreaPlanner(
            MultiAreaAmap(fail_core=True), _core_repo(tmp_path)
        ).discover(_plan(), "测试市", ExternalCallBudget(300))
    assert core_error.value.code == "hotel_route_unavailable"
    supply_areas, supply_partial, _supply_summary = await HotelMultiAreaPlanner(
        MultiAreaAmap(mature=False), _core_repo(tmp_path / "supply")
    ).discover(_plan(), "测试市", ExternalCallBudget(300))
    assert supply_areas and supply_partial
    assert all(item["metrics"]["commercial_evidence"]["risk"] == "partial" for item in supply_areas)
    ordinary_areas, ordinary_partial, ordinary_summary = await HotelMultiAreaPlanner(
        MultiAreaAmap(ordinary_commercial=True), _core_repo(tmp_path / "ordinary")
    ).discover(_plan(), "测试市", ExternalCallBudget(300))
    assert ordinary_areas and ordinary_partial
    assert any(item["metrics"]["commercial_evidence"]["risk"] == "partial" for item in ordinary_areas)


@pytest.mark.asyncio
async def test_hotel_supply_fallback_runs_only_after_union_has_commercial_and_dining(tmp_path):
    fallback_hotel = HotelPOI("fallback-hotel", "回查酒店", "测试市", 106.58, 29.56, "100000")
    amap = UnionWithoutHotels([fallback_hotel])
    areas, _partial, _summary = await HotelMultiAreaPlanner(
        amap, _core_repo(tmp_path)
    ).discover(_plan(), "测试市", ExternalCallBudget(300))
    assert areas
    assert amap.hotel_calls
    assert all(call[1] == {"radius_meters": 1800, "limit": 5} for call in amap.hotel_calls)
    assert all(item["metrics"]["commercial_evidence"]["hotel_fallback_used"] for item in areas)


@pytest.mark.asyncio
async def test_empty_hotel_supply_fallback_is_partial_risk_not_area_gate(tmp_path):
    areas, partial, _summary = await HotelMultiAreaPlanner(
        UnionWithoutHotels([]), _core_repo(tmp_path)
    ).discover(_plan(), "测试市", ExternalCallBudget(300))
    assert areas and partial
    assert all(item["metrics"]["commercial_evidence"]["hotel_count"] == 0 for item in areas)


@pytest.mark.asyncio
async def test_cheap_preselection_caps_expensive_checks_and_records_funnel(tmp_path):
    amap = MultiAreaAmap()
    areas, _partial, summary = await HotelMultiAreaPlanner(
        amap, _core_repo(tmp_path)
    ).discover(_plan(), "测试市", ExternalCallBudget(300))
    assert areas
    assert summary["candidate_preselection_count"] <= 6
    assert summary["expensive_check_count"] <= 6
    assert summary["skipped_candidate_count"] == summary["candidate_count"] - summary["expensive_check_count"]
    assert summary["candidate_preselection"]["limit"] == 6
    assert summary["candidate_preselection"]["preselected_count"] == summary["candidate_preselection_count"]


@pytest.mark.asyncio
async def test_partial_anchor_routes_are_kept_even_below_sixty_percent(tmp_path):
    class MostlyUnavailableAnchors(MultiAreaAmap):
        async def route(self, origin, destination, *, city, mode):
            if mode == "transit" and round(destination.longitude, 3) in {106.600, 106.620}:
                raise HotelAmapError("amap_unavailable", "anchor route unavailable", retryable=True)
            return await super().route(origin, destination, city=city, mode=mode)

    areas, partial, summary = await HotelMultiAreaPlanner(
        MostlyUnavailableAnchors(), _core_repo(tmp_path)
    ).discover(_plan(), "测试市", ExternalCallBudget(300))
    assert areas and partial
    assert all(item["metrics"]["anchor_coverage"]["ratio"] < 0.6 for item in areas)
    assert all(item["metrics"]["route_status"] == "partial" for item in areas)
    assert summary["failure_reasons"].get("anchor_coverage_gate") is None


@pytest.mark.asyncio
async def test_metro_walk_over_one_kilometre_remains_a_hard_gate(tmp_path):
    class LongWalk(MultiAreaAmap):
        async def nearby_metro_entrances(self, location, **kwargs):
            # Keep station-origin candidates intact; this affects only the
            # commercial/anchor coordinates that need a real walking check.
            return [HotelPOI("far-station", "远站", "测试市", location.longitude + 0.02, location.latitude, "150500")]

        async def route(self, origin, destination, *, city, mode):
            if mode == "walking":
                return HotelRouteFact(1800, 1800, 1800, 0, mode)
            return await super().route(origin, destination, city=city, mode=mode)

    planner = HotelMultiAreaPlanner(LongWalk(), _core_repo(tmp_path))
    candidate = {
        "key": "commercial:far",
        "name": "商业街",
        "longitude": 106.60,
        "latitude": 29.56,
        "source_kind": "commercial_poi",
        "source_kinds": ["commercial_poi"],
        "poi_id": "commercial:far",
    }
    accepted, reason, _partial = await planner._evaluate(
        candidate,
        city="测试市",
        core={"name": "城市核心", "poi_id": "core-poi", "longitude": 106.58, "latitude": 29.56},
        anchors=HotelMultiAreaPlanner._anchors(_plan()),
        centroid=Location(longitude=106.60, latitude=29.56),
        limits=area_limits_for_anchors([item["location"] for item in HotelMultiAreaPlanner._anchors(_plan())]),
        budget=ExternalCallBudget(100),
    )
    assert accepted is None and reason == "metro_walk_gate"


@pytest.mark.asyncio
async def test_value_role_requires_commercial_evidence_and_never_station_only(tmp_path):
    class StationOnly(MultiAreaAmap):
        async def search_commercial_hubs(self, _city, **_kwargs):
            return []

        async def nearby_commercial_supply(self, location, **_kwargs):
            return [HotelPOI("food", "餐饮街", "测试市", location.longitude, location.latitude, "050000"), HotelPOI("hotel", "商务酒店", "测试市", location.longitude, location.latitude, "100000")]

    areas, _partial, summary = await HotelMultiAreaPlanner(
        StationOnly(), _core_repo(tmp_path)
    ).discover(_plan(), "测试市", ExternalCallBudget(300))
    assert areas
    assert "value_potential" not in summary["selected_strategy_kinds"]


def test_candidate_budget_upper_bound_includes_conditional_hotel_fallback(tmp_path):
    planner = HotelMultiAreaPlanner(MultiAreaAmap(), _core_repo(tmp_path))
    assert planner._candidate_call_upper_bound({"source_kind": "commercial_poi"}, 3) == 8
    assert planner._candidate_call_upper_bound({"source_kind": "metro_station"}, 3) == 6


@pytest.mark.asyncio
async def test_pipeline_persists_multi_area_evidence_and_summary(tmp_path, monkeypatch):
    from app.services import hotel_discovery_pipeline as pipeline_module

    created_budgets = []

    class TrackingBudget(ExternalCallBudget):
        def __init__(self, maximum):
            super().__init__(maximum)
            created_budgets.append(self)

    monkeypatch.setattr(pipeline_module, "ExternalCallBudget", TrackingBudget)
    database = Database(tmp_path)
    database.initialize()
    cores = HotelCityCoreRepository(database)
    cores.save_verified(
        "测试市", name="城市核心", amap_poi_id="core-poi",
        longitude=106.58, latitude=29.56, source_kind="provider_verified", source_ref="fixture:core",
    )
    plan = {
        **_plan(),
        "start_date": "2026-09-01",
        "end_date": "2026-09-03",
        "overall_suggestions": "",
    }
    from app.models.schemas import TripPlan
    trip_id = TripRepository(database).save(TripPlan.model_validate(plan))
    sessions = HotelSessionRepository(database, TripRepository(database))
    session = sessions.create(
        trip_id,
        HotelSearchContext(
            check_in_date=date(2026, 9, 1), check_out_date=date(2026, 9, 3),
            adults=1, children=0, rooms=1, currency="CNY", max_total_price_minor=1,
            transportation=TransportPreference.PUBLIC_TRANSIT, center_preference=False,
        ),
        idempotency_key="multi-process",
    )
    job = sessions.jobs.lease_next("test-worker", lease_seconds=60)
    assert job is not None
    amap = ScopedMultiAreaAmap()
    await HotelDiscoveryPipeline(sessions, amap).process(job)
    with database.connect() as connection:
        saved = connection.execute(
            "SELECT status,summary_json FROM hotel_search_sessions WHERE id=?", (session.session_id,)
        ).fetchone()
        areas = connection.execute(
            "SELECT metrics_json FROM hotel_recommended_areas WHERE session_id=? ORDER BY created_at,id",
            (session.session_id,),
        ).fetchall()
        hotels = connection.execute(
            "SELECT COUNT(*) FROM hotel_discovered_properties WHERE session_id=?", (session.session_id,)
        ).fetchone()[0]
    import json
    summary = json.loads(saved["summary_json"])
    metrics = [json.loads(item["metrics_json"]) for item in areas]
    assert saved["status"] in {"ready", "partial"}
    assert summary["area_discovery"] == "multi_area"
    assert summary["performance"]["scope"] == "hotel_discovery"
    assert summary["performance"]["external_calls"] == summary["external_calls"]
    assert summary["performance"]["stage_wall_ms"]["hotel_lookup"] >= 0
    assert summary["performance"]["stage_wall_ms"]["pipeline_pre_persistence"] >= 0
    assert summary["performance"]["methods"]["nearby_hotels"]["success_count"] >= 2
    assert sum(
        item["call_count"] for item in summary["performance"]["methods"].values()
    ) == summary["external_calls"]
    assert len(created_budgets) == 1
    assert created_budgets[0].used == summary["external_calls"]
    assert summary["selected_strategy_kinds"][:2] == ["central_convenience", "balanced"]
    assert len(metrics) >= 2 and all(item["commercial_evidence"] for item in metrics)
    assert hotels >= 2
    assert amap.scope_entries == amap.scope_exits == 2
    assert amap.peak_scope_depth == 2 and amap.scope_depth == 0
    projection = HotelThinFlowService(database, TripRepository(database), sessions).detail(session.session_id)
    assert projection is not None
    assert projection["recommended_areas"][0]["metrics"]["provenance"] == "verified_multi_area"
    assert all("relative_to_central" in item["metrics"] for item in projection["recommended_areas"])


@pytest.mark.asyncio
async def test_partial_discovery_worker_persists_legal_attempt_and_succeeds_once(
    tmp_path, monkeypatch
):
    import json
    from app.models.schemas import TripPlan
    from app.services import hotel_discovery_pipeline as pipeline_module

    created_budgets = []

    class TrackingBudget(ExternalCallBudget):
        def __init__(self, maximum):
            super().__init__(maximum)
            created_budgets.append(self)

    class CountingPartialAmap(MultiAreaAmap):
        async def search_commercial_hubs(self, city, **kwargs):
            self.calls.append(("citywide", city))
            return await super().search_commercial_hubs(city, **kwargs)

        async def nearby_hotels(self, location, **kwargs):
            self.calls.append(("hotels", round(location.longitude, 3)))
            return await super().nearby_hotels(location, **kwargs)

    monkeypatch.setattr(pipeline_module, "ExternalCallBudget", TrackingBudget)
    database = Database(tmp_path)
    database.initialize()
    trips = TripRepository(database)
    cores = HotelCityCoreRepository(database)
    cores.save_verified(
        "测试市", name="城市核心", amap_poi_id="core-poi",
        longitude=106.58, latitude=29.56, source_kind="provider_verified", source_ref="fixture:core",
    )
    trip_id = trips.save(TripPlan.model_validate(_plan()))
    sessions = HotelSessionRepository(database, trips)
    session = sessions.create(
        trip_id,
        HotelSearchContext(
            check_in_date=date(2026, 9, 1), check_out_date=date(2026, 9, 3),
            adults=1, children=0, rooms=1, currency="CNY", max_total_price_minor=1,
            transportation=TransportPreference.PUBLIC_TRANSIT, center_preference=False,
        ),
        idempotency_key="partial-worker-session",
    )
    amap = CountingPartialAmap(fail_anchor=106.62)
    pipeline = HotelDiscoveryPipeline(sessions, amap)
    dispatcher = JobDispatcher({JobType.HOTEL_DISCOVER: pipeline.process})
    worker = JobWorker(sessions.jobs, dispatcher, poll_seconds=0, lease_seconds=60)

    assert await worker.run_once() is True
    calls_after_first = list(amap.calls)
    with database.connect() as connection:
        session_row = connection.execute(
            "SELECT status,summary_json FROM hotel_search_sessions WHERE id=?",
            (session.session_id,),
        ).fetchone()
        job_row = connection.execute(
            "SELECT status,attempt_count,error_code FROM jobs WHERE target_kind='hotel_search_session' AND target_id=?",
            (session.session_id,),
        ).fetchone()
        attempt_rows = connection.execute(
            "SELECT status,error_code FROM hotel_source_attempts WHERE session_id=?",
            (session.session_id,),
        ).fetchall()
        area_rows = connection.execute(
            "SELECT metrics_json FROM hotel_recommended_areas WHERE session_id=?",
            (session.session_id,),
        ).fetchall()

    summary = json.loads(session_row["summary_json"])
    areas = [json.loads(row["metrics_json"]) for row in area_rows]
    snapshot = {
        "session_status": session_row["status"],
        "job_status": job_row["status"],
        "job_error_code": job_row["error_code"],
        "source_attempts": [dict(row) for row in attempt_rows],
        "provider_call_count": len(calls_after_first),
    }
    assert job_row["status"] == JobStatus.SUCCEEDED.value, snapshot
    assert job_row["attempt_count"] == 1
    assert session_row["status"] == "partial"
    assert len(attempt_rows) == 1
    assert attempt_rows[0]["status"] == "succeeded"
    assert attempt_rows[0]["error_code"] == "partial_routes"
    assert summary["route_partial"] is True
    assert any(
        "丙景点" in item["anchor_coverage"]["unknown_names"] for item in areas
    )
    assert summary["performance"]["external_calls"] == summary["external_calls"]
    assert sum(
        item["call_count"] for item in summary["performance"]["methods"].values()
    ) == summary["external_calls"]
    assert len(created_budgets) == 1
    assert created_budgets[0].used == summary["external_calls"]
    assert await worker.run_once() is False
    assert amap.calls == calls_after_first


@pytest.mark.asyncio
async def test_low_budget_stops_before_candidate_overrun_and_keeps_area(tmp_path):
    budget = ExternalCallBudget(20)
    areas, partial, summary = await HotelMultiAreaPlanner(
        MultiAreaAmap(), _core_repo(tmp_path)
    ).discover(_plan(), "测试市", budget)
    assert areas
    assert partial is True
    assert summary["budget_limited"] is True
    assert summary["citywide_commercial_hubs"]["status"] == "success"
    assert summary["external_calls"] == budget.used
    assert budget.used + 3 <= budget.maximum


@pytest.mark.asyncio
async def test_rejected_route_failure_does_not_mark_complete_selected_areas_partial(tmp_path):
    planner = HotelMultiAreaPlanner(MultiAreaAmap(), _core_repo(tmp_path))
    candidates = [
        {"key": "ok-a", "name": "中心", "longitude": 106.58, "latitude": 29.56, "source_kind": "metro_station"},
        {"key": "ok-b", "name": "次中心", "longitude": 106.62, "latitude": 29.56, "source_kind": "metro_station"},
        {"key": "rejected", "name": "失败候选", "longitude": 106.60, "latitude": 29.56, "source_kind": "metro_station"},
    ]

    async def candidate_set(_city, _cores, _anchors, _centroid, _budget):
        return candidates, False, False, {"status": "success", "count": 0}

    async def evaluate(candidate, **_kwargs):
        if candidate["key"] == "rejected":
            return None, "city_core_route_failed", True
        return {
            **candidate,
            "radius_meters": 1500,
            "source_kind": "derived",
            "metrics": {
                "candidate_key": candidate["key"],
                "total_transit_seconds": 100,
                "city_core_transit_seconds": 100,
                "worst_leg_seconds": 100,
                "transfer_count": 0,
                "distance_to_city_core_meters": 500,
                "commercial_evidence": {"commercial_count": 1},
                "route_status": "complete",
            },
        }, None, False

    planner._candidate_set = candidate_set
    planner._evaluate = evaluate
    areas, partial, summary = await planner.discover(
        _plan(), "测试市", ExternalCallBudget(300)
    )
    assert len(areas) == 2
    assert partial is False
    assert summary["route_partial"] is False
    assert summary["failure_reasons"]["city_core_route_failed"] == 1


def test_scale_adjustment_is_bounded_and_deterministic():
    anchors = [Location(longitude=106.58, latitude=29.56), Location(longitude=106.90, latitude=29.56)]
    first = area_limits_for_anchors(anchors)
    second = area_limits_for_anchors(anchors)
    assert first == second
    assert first.core_distance_meters <= 18_000
    assert first.centroid_distance_meters <= 14_000
    assert first.core_transit_seconds <= 3600


def test_real_validation_defaults_are_unique_provider_names_without_network(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["validate_hotel_multi_area_chongqing.py"])
    args = parse_args()
    assert args.core_name == "解放碑步行街"
    assert tuple(args.attraction) == (
        "解放碑步行街", "洪崖洞民俗风貌区", "TESTBED2贰厂文创公园"
    )
    assert args.core_name == DEFAULT_CORE_NAME
    assert tuple(args.attraction) == DEFAULT_ATTRACTIONS
    assert "洪崖洞" != args.attraction[1]
    assert "鹅岭二厂" not in args.attraction


def test_real_validation_requires_two_geographically_distinct_areas_without_network():
    status, exit_code, warning = selection_outcome(1, {"route_partial": True})
    assert (status, exit_code) == ("failed", 1)
    assert warning == "fewer_than_two_geographically_distinct_areas"
    status, exit_code, warning = selection_outcome(2, {"route_partial": True})
    assert (status, exit_code, warning) == ("partial", 0, None)
    status, exit_code, warning = selection_outcome(
        [
            {"longitude": 106.58, "latitude": 29.56},
            {"longitude": 106.581, "latitude": 29.56},
        ],
        {},
    )
    assert (status, exit_code) == ("failed", 1)
    assert warning == "fewer_than_two_geographically_distinct_areas"


@pytest.mark.asyncio
async def test_origin_selection_covers_farthest_anchor_and_source_strata(tmp_path):
    planner = HotelMultiAreaPlanner(MultiAreaAmap(), _core_repo(tmp_path))
    anchors = planner._anchors(_plan())
    centroid = Location(
        longitude=sum(item["location"].longitude for item in anchors) / len(anchors),
        latitude=sum(item["location"].latitude for item in anchors) / len(anchors),
    )
    origins = planner._origins(
        [{"longitude": 106.58, "latitude": 29.56}], anchors, centroid
    )
    assert any(round(item.longitude, 3) == 106.62 for item in origins)
    candidates, _partial, _limited, _citywide = await planner._candidate_set(
        "测试市",
        [{"name": "城市核心", "poi_id": "core-poi", "longitude": 106.58, "latitude": 29.56}],
        anchors,
        centroid,
        ExternalCallBudget(300),
    )
    sources = {item["source_kind"] for item in candidates}
    assert "metro_station" in sources and "commercial_poi" in sources


@pytest.mark.asyncio
async def test_citywide_hub_outside_nearby_origins_survives_until_distance_gate(tmp_path):
    planner = HotelMultiAreaPlanner(MultiAreaAmap(), _core_repo(tmp_path))
    anchors = planner._anchors(_plan())
    centroid = Location(
        longitude=sum(item["location"].longitude for item in anchors) / len(anchors),
        latitude=sum(item["location"].latitude for item in anchors) / len(anchors),
    )
    candidates, _partial, _limited, citywide = await planner._candidate_set(
        "测试市",
        [{"name": "城市核心", "poi_id": "core-poi", "longitude": 106.58, "latitude": 29.56}],
        anchors,
        centroid,
        ExternalCallBudget(300),
    )
    keys = {item["key"] for item in candidates}
    assert citywide == {"status": "success", "count": 2}
    assert "commercial:hub-remote" in keys and "commercial:hub-suburb" in keys
    areas, _partial, summary = await planner.discover(_plan(), "测试市", ExternalCallBudget(300))
    assert any(item["metrics"]["candidate_key"] == "commercial:hub-remote" for item in areas)
    assert summary["failure_reasons"].get("city_core_distance_gate", 0) >= 1


def test_commercial_gate_rejects_first_level_retail_and_accepts_mall_or_street():
    ordinary = HotelPOI("retail", "珠宝便利店", "测试市", 106.58, 29.56, "060000")
    assert "commercial" not in poi_categories(ordinary)
    mall = HotelPOI("mall", "购物中心", "测试市", 106.58, 29.56, "购物服务;商场;购物中心")
    street = HotelPOI("street", "解放碑商业街", "测试市", 106.58, 29.56, "购物服务;特色商业街")
    assert "commercial" in poi_categories(mall)
    assert "commercial" in poi_categories(street)
