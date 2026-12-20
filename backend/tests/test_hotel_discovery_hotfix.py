import asyncio

import pytest

from app.adapters.hotel.amap import HotelAmapError, HotelPOI, HotelRouteFact
from app.models.schemas import Location
from app.services.hotel_discovery_pipeline import ExternalCallBudget, HotelDiscoveryPipeline


def _anchors():
    return [Location(longitude=106.55 + index * 0.01, latitude=29.56) for index in range(3)]


class MetroAmap:
    def __init__(self, count=20, *, unavailable=False):
        self.count = count
        self.unavailable = unavailable
        self.calls = []
        self.active = 0
        self.max_active = 0

    async def route(self, origin, destination, *, city, mode):
        self.calls.append((origin.longitude, destination.longitude, mode))
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        await asyncio.sleep(0)
        self.active -= 1
        if self.unavailable and mode == "transit":
            raise HotelAmapError("hotel_route_unavailable", "none", retryable=False)
        return HotelRouteFact(500, 100 + int(abs(origin.longitude - destination.longitude) * 100), 100, 1, mode)

    async def nearby_metro_entrances(self, location):
        del location
        return [HotelPOI(f"m{index}", f"地铁{index}", "测试", 106.55 + index * 0.003, 29.56) for index in range(self.count)]


@pytest.mark.asyncio
async def test_transit_matrix_prescreens_to_eight_and_is_bounded_and_deterministic():
    first = MetroAmap()
    pipeline = HotelDiscoveryPipeline(None, first, station_candidate_limit=8, route_concurrency=4)
    areas, partial = await pipeline._transit_areas(_anchors(), "测试", ExternalCallBudget(100))
    assert not partial
    assert len(areas) == 3
    assert len(first.calls) == 24
    assert first.max_active <= 4
    second = MetroAmap()
    areas_again, _ = await HotelDiscoveryPipeline(None, second, station_candidate_limit=8, route_concurrency=4)._transit_areas(_anchors(), "测试", ExternalCallBudget(100))
    assert areas_again == areas


@pytest.mark.asyncio
async def test_transit_walk_fallback_is_pruned_for_long_straight_line_legs():
    amap = MetroAmap(unavailable=True)
    pipeline = HotelDiscoveryPipeline(None, amap, station_candidate_limit=1, route_concurrency=4, walk_fallback_max_meters=100)
    areas, partial = await pipeline._transit_areas(
        [Location(longitude=106.80, latitude=29.56)], "测试", ExternalCallBudget(10)
    )
    assert areas == [] and partial
    assert [mode for *_coords, mode in amap.calls] == ["transit"]


@pytest.mark.asyncio
async def test_transit_partial_keeps_successful_stations_isolated():
    class Partial(MetroAmap):
        async def route(self, origin, destination, *, city, mode):
            if origin.longitude > 106.556 and mode == "transit":
                raise HotelAmapError("amap_unavailable", "failed", retryable=True)
            return await super().route(origin, destination, city=city, mode=mode)

    amap = Partial()
    areas, partial = await HotelDiscoveryPipeline(None, amap, station_candidate_limit=8)._transit_areas(
        _anchors(), "测试", ExternalCallBudget(100)
    )
    assert partial
    assert areas


@pytest.mark.asyncio
async def test_prescreen_does_not_spend_all_route_slots_on_one_station_exits():
    class Entrances(MetroAmap):
        async def nearby_metro_entrances(self, location):
            del location
            # The first 18 rows are exits around one station.  Two later rows
            # represent distinct areas and must survive geometric pre-screening.
            return [
                *[HotelPOI(f"exit-{index}", "同站出口", "测试", 106.5500 + index * 0.0001, 29.5600) for index in range(18)],
                HotelPOI("area-b", "远端 B", "测试", 106.5700, 29.5600),
                HotelPOI("area-c", "远端 C", "测试", 106.5900, 29.5600),
            ]

    amap = Entrances()
    areas, partial = await HotelDiscoveryPipeline(None, amap, station_candidate_limit=8)._transit_areas(
        _anchors(), "测试", ExternalCallBudget(100)
    )
    assert not partial
    assert len(amap.calls) == 24
    assert {call[0] for call in amap.calls} >= {106.57, 106.59}
    assert len(areas) >= 2
