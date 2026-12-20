"""Redacted restaurant smoke over local knowledge and optional real Amap.

The script prints only aggregate counts and timings. It never emits restaurant
names, user notes, source text, URLs, coordinates or credentials.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sys
import time
import json
import tempfile
import sqlite3

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import Database
from app.repositories.restaurant_repository import RestaurantRepository
from app.repositories.effective_knowledge_repository import EffectiveRestaurant
from app.repositories.job_repository import JobRepository
from app.models.jobs import JobTargetKind, JobType
from app.adapters.restaurant.amap import RestaurantAmapProvider
from app.services.amap_service import AmapService
from app.services.restaurant_pipeline import RestaurantPipeline
from app.models.schemas import Location


def resolve_profiles(profiles: list[EffectiveRestaurant], provider: RestaurantAmapProvider, city: str = "重庆"):
    """Resolve grouped dataclass profiles without leaking their contents."""
    candidates = []; properties = {}; statuses = {"resolved": 0, "ambiguous": 0, "unresolved": 0}
    for profile in profiles:
        try:
            status, rows = provider.resolve(profile.name, city)
        except Exception:
            status, rows = "unresolved", []
        statuses[status] = statuses.get(status, 0) + 1
        candidate = {"id": profile.entity_id, "source_kind": "knowledge", "knowledge_entity_id": profile.entity_id,
                     "resolution_status": status, "knowledge_signals": profile.signals,
                     "source_count": profile.source_count, "dynamic_status": "unknown", "reservation_status": "unknown"}
        if status == "resolved" and rows:
            poi = rows[0]; candidate.update({"property_id": poi.poi_id, "amap_poi_id": poi.poi_id})
            properties[profile.entity_id] = poi
        candidates.append(candidate)
    return candidates, properties, statuses
from app.config import get_settings


def main() -> int:
    parser = argparse.ArgumentParser(); parser.add_argument("--data-dir", type=Path, default=None)
    args = parser.parse_args(); settings = get_settings(); started = time.monotonic()
    source_dir = args.data_dir or settings.app_data_dir
    source_db = Database(source_dir)
    # Use a copy for any run/job writes; the user's source DB is read-only for smoke.
    with tempfile.TemporaryDirectory(prefix="restaurant-smoke-", ignore_cleanup_errors=True) as isolated:
        isolated_path = Path(isolated) / "trip_planner.sqlite3"
        # SQLite backup from a read-only connection gives a WAL-consistent
        # snapshot without applying migrations or writing the user's source.
        source_uri = f"file:{source_db.path.resolve().as_posix()}?mode=ro"
        source_connection = sqlite3.connect(source_uri, uri=True)
        isolated_connection = sqlite3.connect(isolated_path)
        try: source_connection.backup(isolated_connection)
        finally:
            isolated_connection.close(); source_connection.close()
        database = Database(Path(isolated)); database.path = isolated_path
        repository = RestaurantRepository(database)
        knowledge = repository.recall(city="重庆", limit=settings.restaurant_max_recall)
        profiles = [item for item in knowledge if isinstance(item, EffectiveRestaurant)]
        provider = RestaurantAmapProvider(AmapService(api_key=settings.amap_api_key) if settings.amap_api_key else None)
        candidates, properties, statuses = resolve_profiles(profiles, provider)
        # Select one current Chongqing trip version and derive real day contexts.
        with database.connect() as connection:
            version = connection.execute("SELECT v.id,v.trip_id,v.version_no,v.plan_hash,v.plan_json FROM trip_versions v WHERE v.city=? ORDER BY v.version_no DESC LIMIT 1", ("重庆",)).fetchone()
        plan = json.loads(version["plan_json"]) if version else {}
        days = []; route_metrics = []; route_attempt = route_success = 0
        for index, day in enumerate(plan.get("days", [])):
            attractions = day.get("attractions") or []
            points = [item.get("location") for item in attractions if item.get("location")]
            if not points: continue
            midday = points[len(points) // 2]; evening = points[-1]
            day_pointer = f"/days/{index}"
            days.append({"day_pointer": day_pointer, "midday_center": midday, "evening_center": evening, "label": day.get("date", "当日")})
            for candidate in candidates:
                poi = properties.get(candidate["id"])
                if not poi: continue
                for segment, origin, destination in (("lunch", points[max(0, len(points)//2-1)], midday), ("dinner", evening, points[-1])):
                    try:
                        route_attempt += 1
                        route = provider.route(Location(**origin), poi.location, Location(**destination), city="重庆")
                        route_success += 1
                        route_metrics.append({"candidate_id": candidate["id"], "day_pointer": day_pointer, "meal_segment": segment, "status": "complete", "detour_seconds": route.duration_seconds})
                    except Exception:
                        route_metrics.append({"candidate_id": candidate["id"], "day_pointer": day_pointer, "meal_segment": segment, "status": "failed"})
        density = {}; density_attempt = density_success = 0
        for day in days:
            for kind in ("midday", "evening"):
                center = day.get(f"{kind}_center")
                try:
                    density_attempt += 1
                    pois, radius = provider.nearby_dining(Location(**center), radius_meters=settings.restaurant_area_radius_meters, min_pois=settings.restaurant_area_min_pois)
                    density_success += 1
                    density[(day["day_pointer"], kind)] = {"nearby_poi_count": len(pois), "radius_meters": radius}
                except Exception:
                    density[(day["day_pointer"], kind)] = {"nearby_poi_count": 0}
        result = RestaurantPipeline(max_external_calls=settings.restaurant_max_external_calls).plan(candidates=candidates, route_metrics=route_metrics, days=days, density=density, external_calls=provider.calls)
        run_created = job_created = False
        if version:
            run_id, run_created = repository.create_run(trip_id=version["trip_id"], trip_version_id=version["id"], trip_version_no=version["version_no"], plan_hash=version["plan_hash"], idempotency_key="restaurant-smoke")
            _, job_created = JobRepository(database).enqueue(JobTargetKind.RESTAURANT_RUN, run_id, JobType.RESTAURANT_RESEARCH, max_attempts=settings.restaurant_job_max_attempts)
        print({"city": "重庆", "entities": len(profiles), "candidates": len(candidates), **statuses, "route_attempt": route_attempt, "route_success": route_success, "density_attempt": density_attempt, "density_success": density_success, "anchors": len(result.anchors), "areas": len(result.areas), "external_calls": provider.calls, "isolated_run_created": run_created, "isolated_job_created": job_created, "elapsed_ms": int((time.monotonic()-started)*1000), "status": result.status})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
