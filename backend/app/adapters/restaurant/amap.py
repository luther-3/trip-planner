from dataclasses import dataclass
import math
import re
import unicodedata

from ...models.schemas import Location, POIInfo
from ...services.amap_service import AmapService, AmapServiceError


class RestaurantAmapError(RuntimeError):
    pass


@dataclass(frozen=True)
class RestaurantPOI:
    poi_id: str
    name: str
    address: str
    location: Location
    tel: str | None = None
    category: str = ""


@dataclass(frozen=True)
class RestaurantRoute:
    duration_seconds: int
    distance_meters: int
    source_ref: str


class RestaurantAmapProvider:
    """A bounded, deterministic adapter; it never selects the first POI."""

    def __init__(self, service: AmapService | None = None):
        self.service = service
        self.calls = 0

    @staticmethod
    def _name(value: str) -> str:
        value = unicodedata.normalize("NFKC", value or "").casefold()
        return "".join(re.findall(r"[0-9a-z\u4e00-\u9fff]+", value))

    @classmethod
    def _matches(cls, requested: str, found: str) -> bool:
        left, right = cls._name(requested), cls._name(found)
        if left == right:
            return True
        # Do not merge a brand with a conflicting branch suffix.
        branch = re.findall(r"[（(]([^）)]+)[）)]", requested)
        found_branch = re.findall(r"[（(]([^）)]+)[）)]", found)
        if branch and found_branch and cls._name(branch[-1]) != cls._name(found_branch[-1]):
            return False
        return bool(left and (left in right or right in left) and (min(len(left), len(right)) / max(len(left), len(right)) >= .75 or len(left) >= 3 and left in right))

    @classmethod
    def _strict_name_match(cls, requested: str, found: str) -> bool:
        return cls._name(requested) == cls._name(found)

    @staticmethod
    def _poi(row: POIInfo) -> RestaurantPOI:
        return RestaurantPOI(row.id, row.name, row.address, row.location, row.tel, row.type)

    @staticmethod
    def _is_dining(row: RestaurantPOI) -> bool:
        """Keep the existence check scoped to AMap's餐饮 category."""

        category = str(row.category or "").casefold()
        return category.startswith("05") or "餐饮" in category or "food" in category

    def resolve(self, name: str, city: str) -> tuple[str, list[RestaurantPOI]]:
        if self.service is None or not self.service.is_configured:
            return "unresolved", []
        try:
            self.calls += 1
            rows = [
                poi for poi in (self._poi(row) for row in self.service.search_poi(name, city, True))
                if self._matches(name, poi.name) and self._is_dining(poi)
            ]
        except AmapServiceError as exc:
            raise RestaurantAmapError("amap_unavailable") from exc
        # Amap commonly returns the exact canonical POI together with many
        # branch-suffixed fuzzy matches.  Identity is decided by the strict
        # normalized name, not by the total fuzzy result count.  Deduplicate
        # by POI id while preferring an exact-name representation when the
        # provider repeats the same property under multiple names.
        unique: dict[str, RestaurantPOI] = {}
        for row in rows:
            prior = unique.get(row.poi_id)
            if prior is None or (
                self._strict_name_match(name, row.name)
                and not self._strict_name_match(name, prior.name)
            ):
                unique[row.poi_id] = row
        rows = sorted(unique.values(), key=lambda row: row.poi_id)
        exact = [row for row in rows if self._strict_name_match(name, row.name)]
        if len(exact) == 1:
            return "resolved", exact
        return ("review_required" if rows else "unresolved"), rows

    def route(self, origin: Location, restaurant: Location, destination: Location, *, city: str, mode: str = "walking") -> RestaurantRoute:
        if self.service is None or not self.service.is_configured:
            raise RestaurantAmapError("amap_not_configured")
        try:
            self.calls += 3
            first = self.service.plan_route_coordinates(origin, restaurant, city, mode)
            second = self.service.plan_route_coordinates(restaurant, destination, city, mode)
            direct = self.service.plan_route_coordinates(origin, destination, city, mode)
        except AmapServiceError as exc:
            raise RestaurantAmapError("route_unavailable") from exc
        return RestaurantRoute(
            max(0, int(first["duration"]) + int(second["duration"]) - int(direct["duration"])),
            int(first["distance"]) + int(second["distance"]),
            f"amap:route:{mode}",
        )

    def nearby_dining(self, center: Location, *, radius_meters: int = 800, min_pois: int = 3, max_radius_meters: int = 2000) -> tuple[list[RestaurantPOI], int]:
        if self.service is None or not self.service.is_configured:
            return [], radius_meters
        radius = max(300, min(radius_meters, max_radius_meters))
        for attempt in range(2):
            try:
                self.calls += 1
                rows = [self._poi(row) for row in self.service.search_poi_around(center, types="050000", radius=radius, offset=20)]
            except AmapServiceError as exc:
                raise RestaurantAmapError("density_unavailable") from exc
            if len(rows) >= min_pois or radius >= max_radius_meters or attempt == 1:
                return sorted({row.poi_id: row for row in rows}.values(), key=lambda row: row.poi_id), radius
            radius = max(radius + 1, min(max_radius_meters, radius * 2))
        return [], radius

    @staticmethod
    def distance_meters(left: Location, right: Location) -> float:
        lat1, lat2 = math.radians(left.latitude), math.radians(right.latitude)
        dlat = lat2 - lat1; dlon = math.radians(right.longitude - left.longitude)
        a = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
        return 6_371_000 * 2 * math.asin(math.sqrt(a))

    @classmethod
    def merge_area_centers(cls, centers: list[Location]) -> list[Location]:
        if len(centers) == 2 and cls.distance_meters(centers[0], centers[1]) < 1000:
            return [Location(longitude=(centers[0].longitude + centers[1].longitude) / 2, latitude=(centers[0].latitude + centers[1].latitude) / 2)]
        return centers[:2]
