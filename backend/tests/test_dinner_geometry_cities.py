import pytest

from app.models.schemas import Location
from app.services.restaurant_research import RestaurantResearchPipeline


@pytest.mark.parametrize('longitude,latitude', [(106.55, 29.55), (104.06, 30.67), (120.16, 30.25)])
def test_corridor_is_city_independent_and_clamped_to_endpoints(longitude, latitude):
    attraction = Location(longitude=longitude, latitude=latitude)
    hotel = Location(longitude=longitude + .08, latitude=latitude)
    midpoint = {'longitude': longitude + .04, 'latitude': latitude}
    behind_attraction = {'longitude': longitude - .08, 'latitude': latitude}
    assert RestaurantResearchPipeline._point_to_segment_distance(midpoint, attraction, hotel) < 1
    assert RestaurantResearchPipeline._point_to_segment_distance(behind_attraction, attraction, hotel) > 5000
