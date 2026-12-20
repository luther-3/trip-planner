from app.adapters.restaurant.amap import RestaurantAmapProvider
from app.models.schemas import Location, POIInfo


class FakeAmap:
    is_configured = True
    def __init__(self): self.route_calls = 0
    def search_poi(self, keywords, city, citylimit=True):
        return [POIInfo(id="2", name="Brand (Downtown)", type="050000", address="a", location=Location(longitude=106, latitude=29)), POIInfo(id="1", name="Brand (Airport)", type="050000", address="b", location=Location(longitude=106.1, latitude=29.1))]
    def search_poi_around(self, location, **kwargs):
        return [POIInfo(id=str(i), name=f"Food {i}", type="050000", address="a", location=location) for i in range(3)]
    def plan_route_coordinates(self, origin, destination, city, mode):
        self.route_calls += 1
        return {"duration": self.route_calls * 10, "distance": self.route_calls * 100}


def test_ambiguous_branch_never_picks_first_result():
    status, rows = RestaurantAmapProvider(FakeAmap()).resolve("Brand", "Chongqing")
    assert status == "review_required" and len(rows) == 2


def test_generic_brand_with_one_branch_is_not_auto_resolved():
    class OneBranch(FakeAmap):
        def search_poi(self, keywords, city, citylimit=True):
            return [POIInfo(id="2", name="Brand (Downtown)", type="050000", address="a", location=Location(longitude=106, latitude=29))]
    status, rows = RestaurantAmapProvider(OneBranch()).resolve("Brand", "Chongqing")
    assert status == "review_required" and len(rows) == 1


def test_unique_exact_name_resolves_even_with_fuzzy_branches():
    class ExactPlusBranches(FakeAmap):
        def search_poi(self, keywords, city, citylimit=True):
            return [
                POIInfo(id="exact", name="茶颜悦色", type="050000", address="exact", location=Location(longitude=106, latitude=29)),
                POIInfo(id="branch-1", name="茶颜悦色（解放碑店）", type="050000", address="branch-1", location=Location(longitude=106.1, latitude=29.1)),
                POIInfo(id="branch-2", name="茶颜悦色（观音桥店）", type="050000", address="branch-2", location=Location(longitude=106.2, latitude=29.2)),
            ]

    status, rows = RestaurantAmapProvider(ExactPlusBranches()).resolve("茶颜悦色", "重庆")
    assert status == "resolved"
    assert [row.poi_id for row in rows] == ["exact"]


def test_multiple_exact_names_remain_ambiguous():
    class MultipleExact(FakeAmap):
        def search_poi(self, keywords, city, citylimit=True):
            return [
                POIInfo(id="exact-1", name="茶颜悦色", type="050000", address="one", location=Location(longitude=106, latitude=29)),
                POIInfo(id="exact-2", name="茶颜悦色", type="050000", address="two", location=Location(longitude=106.1, latitude=29.1)),
                POIInfo(id="branch", name="茶颜悦色（解放碑店）", type="050000", address="branch", location=Location(longitude=106.2, latitude=29.2)),
            ]

    status, rows = RestaurantAmapProvider(MultipleExact()).resolve("茶颜悦色", "重庆")
    assert status == "review_required"
    assert {row.poi_id for row in rows} == {"exact-1", "exact-2", "branch"}


def test_zero_exact_name_never_guesses_single_fuzzy_branch():
    class OnlyFuzzy(FakeAmap):
        def search_poi(self, keywords, city, citylimit=True):
            return [POIInfo(id="branch", name="茶颜悦色（解放碑店）", type="050000", address="branch", location=Location(longitude=106, latitude=29))]

    status, rows = RestaurantAmapProvider(OnlyFuzzy()).resolve("茶颜悦色", "重庆")
    assert status == "review_required"
    assert len(rows) == 1 and rows[0].poi_id == "branch"


def test_route_uses_real_three_leg_metrics_and_density():
    provider = RestaurantAmapProvider(FakeAmap())
    route = provider.route(Location(longitude=106, latitude=29), Location(longitude=106.01, latitude=29.01), Location(longitude=106.02, latitude=29.02), city="Chongqing")
    assert route.duration_seconds >= 0 and provider.calls == 3
    pois, radius = provider.nearby_dining(Location(longitude=106, latitude=29))
    assert len(pois) == 3 and radius == 800
