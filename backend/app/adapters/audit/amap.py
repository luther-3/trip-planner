"""High-level Amap adapter for deterministic audit inputs."""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import math
import re
from typing import Any
import unicodedata

from ...models.audit import AuthorityLevel, EvidenceSourceKind, SourceAttemptStatus
from ...models.schemas import Attraction, Location
from ...services.amap_service import AmapService, AmapServiceError
from .base import FactCandidate, SourceFailure


@dataclass(frozen=True)
class RouteFact:
    distance_meters: float
    duration_seconds: int
    route_type: str


class AmapAuditProvider:
    def __init__(self, service: AmapService, *, poi_ttl_days: int = 180) -> None:
        self.service = service
        self.poi_ttl_days = poi_ttl_days

    async def lookup_poi(self, attraction: Attraction, city: str) -> list[FactCandidate] | SourceFailure:
        try:
            if attraction.poi_id:
                detail = await asyncio.to_thread(self.service.get_poi_detail, attraction.poi_id)
                candidates = [detail] if detail else []
            else:
                candidates = await asyncio.to_thread(self.service.search_poi, attraction.name, city, True)
            if not candidates:
                return SourceFailure(SourceAttemptStatus.NOT_FOUND, "poi_not_found", "高德未找到明确景点", False)
            valid = []
            for poi in candidates:
                name = self._value(poi, "name")
                address = self._value(poi, "address", "")
                location = self._location(self._value(poi, "location"))
                if name and location and (attraction.name in name or name in attraction.name):
                    valid.append({
                        "id": self._value(poi, "id"),
                        "name": name,
                        "address": address,
                        "location": location,
                    })
            selected = self._select_poi(valid, attraction)
            if selected is None:
                return SourceFailure(SourceAttemptStatus.FAILED, "poi_ambiguous", "高德返回多个或不匹配的景点", False)
            now = datetime.now(timezone.utc)
            fact = {
                "id": selected["id"],
                "name": selected["name"],
                "address": selected["address"],
                "longitude": selected["location"].longitude,
                "latitude": selected["location"].latitude,
            }
            return [FactCandidate(EvidenceSourceKind.AMAP_POI, AuthorityLevel.PROFESSIONAL, f"amap:poi:{selected['id']}", fact, now)]
        except (AmapServiceError, TimeoutError):
            return SourceFailure(SourceAttemptStatus.TIMEOUT, "amap_unavailable", "高德服务暂时不可用", True)

    @staticmethod
    def _value(item: object, key: str, default=None):
        if isinstance(item, dict):
            return item.get(key, default)
        return getattr(item, key, default)

    @staticmethod
    def _location(value: object) -> Location | None:
        if isinstance(value, Location):
            return value
        if isinstance(value, str) and "," in value:
            longitude, latitude = value.split(",", 1)
        elif isinstance(value, dict):
            longitude = value.get("longitude", value.get("lng"))
            latitude = value.get("latitude", value.get("lat"))
        elif isinstance(value, (list, tuple)) and len(value) >= 2:
            longitude, latitude = value[:2]
        else:
            return None
        try:
            return Location(longitude=float(longitude), latitude=float(latitude))
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _normalized_name(value: str) -> str:
        value = unicodedata.normalize("NFKC", value).casefold()
        return "".join(re.findall(r"[\w\u4e00-\u9fff]+", value))

    @staticmethod
    def _distance_meters(first: Location, second: Location) -> float:
        radius = 6_371_000
        lat1, lat2 = math.radians(first.latitude), math.radians(second.latitude)
        dlat = lat2 - lat1
        dlon = math.radians(second.longitude - first.longitude)
        value = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
        return 2 * radius * math.asin(math.sqrt(value))

    @classmethod
    def _select_poi(cls, candidates: list[dict], attraction: Attraction) -> dict | None:
        if not candidates:
            return None
        target = cls._normalized_name(attraction.name)
        exact = [item for item in candidates if cls._normalized_name(item["name"]) == target]
        pool = exact or candidates
        if len(pool) == 1:
            return pool[0]
        ranked = sorted(
            (
                cls._distance_meters(attraction.location, item["location"]),
                str(item["id"]),
                item,
            )
            for item in pool
        )
        # Planner POIs already carry coordinates. They are a stronger
        # disambiguator than first-page order, but a far-away result is not safe.
        return ranked[0][2] if ranked[0][0] <= 10_000 else None

    async def route(self, origin: Attraction, destination: Attraction, *, mode: str, city: str) -> RouteFact | SourceFailure:
        try:
            route_method = getattr(self.service, "plan_route_coordinates", None)
            if route_method:
                result = await asyncio.to_thread(route_method, origin.location, destination.location, city, mode)
            else:
                result = await asyncio.to_thread(self.service.plan_route, origin.address, destination.address, city, city, mode)
            return RouteFact(float(result["distance"]), int(result["duration"]), mode)
        except AmapServiceError as exc:
            code = "route_not_found" if "没有返回" in str(exc) or "无法解析" in str(exc) else "amap_unavailable"
            return SourceFailure(SourceAttemptStatus.NOT_FOUND if code == "route_not_found" else SourceAttemptStatus.TIMEOUT, code, "高德路线不可用", code != "route_not_found")
