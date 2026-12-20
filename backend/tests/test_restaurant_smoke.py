from app.repositories.effective_knowledge_repository import EffectiveRestaurant
from app.adapters.restaurant.amap import RestaurantAmapProvider, RestaurantPOI
from app.models.schemas import Location


def test_smoke_resolves_dataclass_profiles_instead_of_skipping_them():
    from scripts.smoke_restaurants import resolve_profiles

    class Fake:
        is_configured = True
        def search_poi(self, *args, **kwargs):
            from app.models.schemas import POIInfo
            return [POIInfo(id="poi", name="Good Place", type="050000", address="x", location=Location(longitude=106, latitude=29))]
    profile = EffectiveRestaurant("entity", "Good Place", "goodplace", "重庆", ())
    candidates, properties, counts = resolve_profiles([profile], RestaurantAmapProvider(Fake()))
    assert candidates[0]["resolution_status"] == "resolved"
    assert properties["entity"].poi_id == "poi"
    assert counts["resolved"] == 1


def test_smoke_reads_source_without_migration_or_writes(tmp_path, monkeypatch):
    from app.db import Database
    import scripts.smoke_restaurants as smoke
    db = Database(tmp_path); db.initialize()
    with db.transaction() as c:
        c.execute("INSERT INTO sessions(token_hash,created_at,expires_at,last_seen_at) VALUES('h','a','b','c')")
    before = db.path.read_bytes()
    monkeypatch.setattr(smoke, "get_settings", lambda: type("S", (), {"app_data_dir": tmp_path, "amap_api_key": "", "restaurant_max_recall": 30, "restaurant_area_radius_meters": 800, "restaurant_area_min_pois": 3, "restaurant_max_external_calls": 120, "restaurant_job_max_attempts": 2})())
    monkeypatch.setattr("sys.argv", ["smoke_restaurants.py", "--data-dir", str(tmp_path)])
    assert smoke.main() == 0
    assert db.path.read_bytes() == before


def test_nonempty_day_context_reaches_real_pipeline_rules():
    from app.services.restaurant_pipeline import RestaurantPipeline
    result = RestaurantPipeline().plan(
        candidates=[{"id": "c", "source_kind": "knowledge", "knowledge_entity_id": "e", "resolution_status": "resolved", "dynamic_status": "unknown", "reservation_status": "unknown", "knowledge_signals": {"atmosphere": ["quiet"]}}],
        route_metrics=[{"candidate_id": "c", "day_pointer": "/days/0", "meal_segment": "lunch", "status": "complete", "detour_seconds": 10}],
        days=[{"day_pointer": "/days/0", "midday_center": {"longitude": 106.5, "latitude": 29.5}}],
        density={("/days/0", "midday"): {"nearby_poi_count": 3}},
    )
    assert result.anchors and result.areas
