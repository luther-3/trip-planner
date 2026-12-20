"""Opt-in real Chongqing AMap check for Batch 3 (never touches formal data).

Run from the repository root with the project virtualenv, for example::

    .venv\\Scripts\\python.exe backend\\scripts\\validate_hotel_multi_area_chongqing.py

The script creates a temporary SQLite database, resolves the supplied
attraction/core names through AMap, and runs only the bounded multi-area
planner.  It prints evidence counts and safe area metrics, never API keys,
raw provider payloads, or formal database paths.
"""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
import re
import sys
import tempfile

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.adapters.hotel.amap import HotelAmapError, HotelAmapProvider, HotelPOI
from app.config import Settings
from app.db import Database
from app.models.schemas import Location
from app.repositories.hotel_city_core_repository import HotelCityCoreRepository
from app.services.amap_service import AmapService
from app.services.hotel_area_rules import ExternalCallBudget, distance_meters
from app.services.hotel_multi_area import HotelMultiAreaPlanner


DEFAULT_CORE_NAME = "解放碑步行街"
DEFAULT_ATTRACTIONS = ("解放碑步行街", "洪崖洞民俗风貌区", "TESTBED2贰厂文创公园")


def selection_outcome(areas_or_count: int | list[dict], summary: dict) -> tuple[str, int, str | None]:
    """Fail the real check if fewer than two distinct areas pass all gates."""

    if isinstance(areas_or_count, int):
        distinct = areas_or_count >= 2
    else:
        points = [
            (item.get("longitude"), item.get("latitude"))
            for item in areas_or_count
            if item.get("longitude") is not None and item.get("latitude") is not None
        ]
        distinct = any(
            distance_meters(
                Location(longitude=first[0], latitude=first[1]),
                Location(longitude=second[0], latitude=second[1]),
            ) >= 1500
            for index, first in enumerate(points)
            for second in points[index + 1 :]
        )
    if not distinct:
        return (
            "failed",
            1,
            summary.get("selection_warning") or "fewer_than_two_geographically_distinct_areas",
        )
    return ("partial" if summary.get("route_partial") else "success", 0, None)


def _normalized(value: str) -> str:
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]", "", value.casefold())


async def _unique_poi(provider: HotelAmapProvider, city: str, name: str) -> HotelPOI:
    rows = await provider.search_city_core(city, name)
    wanted = _normalized(name)
    matches = [item for item in rows if _normalized(item.name) == wanted]
    if len(matches) != 1:
        raise HotelAmapError(
            "validation_poi_not_unique",
            f"名称未能唯一验证：{name}",
            retryable=False,
        )
    return matches[0]


async def run(args: argparse.Namespace) -> int:
    settings = Settings()
    if not settings.amap_api_key:
        print({"status": "skipped", "error_code": "amap_not_configured"})
        return 2
    service = AmapService(api_key=settings.amap_api_key)
    provider = HotelAmapProvider(service)
    try:
        core = await _unique_poi(provider, args.city, args.core_name)
        attractions: list[HotelPOI] = []
        for name in args.attraction:
            attractions.append(await _unique_poi(provider, args.city, name))
    except HotelAmapError as exc:
        print({
            "status": "failed", "error_code": exc.code, "message": str(exc),
            "selection_warning": "fewer_than_two_geographically_distinct_areas",
        })
        return 1

    # The temporary directory is intentionally outside backend/data.  The
    # core is provider-verified before being cached, so this also exercises the
    # known-city local-cache branch without trusting a hard-coded coordinate.
    with tempfile.TemporaryDirectory(prefix="trusted-hotel-area-") as directory:
        database = Database(Path(directory))
        database.initialize()
        cores = HotelCityCoreRepository(database)
        cores.save_verified(
            args.city,
            name=core.name,
            amap_poi_id=core.poi_id,
            longitude=core.longitude,
            latitude=core.latitude,
            source_kind="provider_verified",
            source_ref=f"amap:poi:{core.poi_id}",
        )
        plan = {
            "city": args.city,
            "days": [
                {
                    "date": f"2026-09-{index + 1:02d}",
                    "day_index": index,
                    "attractions": [{
                        "name": item.name,
                        "location": {
                            "longitude": item.longitude,
                            "latitude": item.latitude,
                        },
                    }],
                }
                for index, item in enumerate(attractions)
            ],
        }
        planner = HotelMultiAreaPlanner(
            provider,
            cores,
            metro_walk_max_meters=settings.hotel_metro_walk_max_meters,
        )
        try:
            areas, _partial, summary = await planner.discover(
                plan,
                args.city,
                ExternalCallBudget(args.max_calls),
            )
        except HotelAmapError as exc:
            print({
                "status": "failed", "error_code": exc.code, "message": str(exc),
                "selection_warning": "fewer_than_two_geographically_distinct_areas",
            })
            return 1
        safe_areas = [
            {
                "name": area["name"],
                "strategy_kind": area["metrics"].get("strategy_kind"),
                "source_kind": area["metrics"].get("source_kind"),
                "distance_to_city_core_meters": area["metrics"].get("distance_to_city_core_meters"),
                "city_core_transit_seconds": area["metrics"].get("city_core_transit_seconds"),
                "metro_walk_meters": area["metrics"].get("metro_walk_meters"),
                "anchor_coverage": area["metrics"].get("anchor_coverage"),
                "commercial_evidence": area["metrics"].get("commercial_evidence"),
            }
            for area in areas
        ]
        status, exit_code, selection_warning = selection_outcome(areas, summary)
        print({
            "status": status,
            "city": args.city,
            "core_source": summary["core"]["source"],
            "external_calls": summary.get("external_calls"),
            "selected_strategy_kinds": summary.get("selected_strategy_kinds", []),
            "selection_warning": selection_warning,
            "areas": safe_areas,
            "summary": summary,
        })
        return exit_code
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run isolated real Chongqing Batch 3 AMap validation")
    parser.add_argument("--city", default="重庆")
    parser.add_argument("--core-name", default=DEFAULT_CORE_NAME)
    parser.add_argument(
        "--attraction",
        action="append",
        default=None,
        help="Verified attraction name; repeat for multiple anchors",
    )
    parser.add_argument("--max-calls", type=int, default=180)
    args = parser.parse_args()
    if not args.attraction:
        args.attraction = list(DEFAULT_ATTRACTIONS)
    return args


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run(parse_args())))
