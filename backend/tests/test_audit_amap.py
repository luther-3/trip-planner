import pytest

from app.adapters.audit.amap import AmapAuditProvider
from app.models.schemas import Attraction, Location, POIInfo


class FakeService:
    def __init__(self, rows):
        self.rows = rows

    def search_poi(self, *_args):
        return self.rows


def attraction() -> Attraction:
    return Attraction(
        name="西湖",
        address="杭州市西湖区",
        location=Location(longitude=120.15, latitude=30.25),
        visit_duration=120,
        description="test",
    )


@pytest.mark.asyncio
async def test_multiple_name_matches_use_nearest_existing_plan_coordinate() -> None:
    rows = [
        POIInfo(id="far", name="西湖公园", type="景点", address="远处", location=Location(longitude=121, latitude=31)),
        POIInfo(id="near", name="杭州西湖风景名胜区", type="景点", address="西湖区", location=Location(longitude=120.151, latitude=30.251)),
    ]
    result = await AmapAuditProvider(FakeService(rows)).lookup_poi(attraction(), "杭州")
    assert result[0].fact["id"] == "near"


@pytest.mark.asyncio
async def test_multiple_far_matches_remain_ambiguous() -> None:
    rows = [
        POIInfo(id="far1", name="西湖公园", type="景点", address="远处", location=Location(longitude=121, latitude=31)),
        POIInfo(id="far2", name="西湖景区", type="景点", address="远处", location=Location(longitude=122, latitude=32)),
    ]
    result = await AmapAuditProvider(FakeService(rows)).lookup_poi(attraction(), "杭州")
    assert result.error_code == "poi_ambiguous"


@pytest.mark.asyncio
async def test_poi_detail_dict_parses_amap_string_location() -> None:
    class DetailService:
        def get_poi_detail(self, _poi_id):
            return {
                "id": "detail",
                "name": "西湖",
                "address": "西湖区",
                "location": "120.15,30.25",
            }

    value = attraction().model_copy(update={"poi_id": "detail"})
    result = await AmapAuditProvider(DetailService()).lookup_poi(value, "杭州")
    assert result[0].fact["longitude"] == 120.15
