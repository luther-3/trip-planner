"""Pure rules and provider normalization for trusted hotel area discovery."""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
import re
from typing import Sequence

from ..adapters.hotel.amap import (
    HotelAmapError,
    HotelPOI,
    is_commercial_complex_or_street,
)
from ..models.schemas import Location


# Auditable, provider-verified lookup hints for cities whose canonical core
# name is already known.  These are names only: coordinates, POI ids, and
# hotel-area decisions must still come from the provider at runtime.
KNOWN_CITY_CORE_NAME_HINTS: dict[str, tuple[str, ...]] = {
    "重庆": ("解放碑步行街",),
}


def known_city_core_name_hints(city: object) -> tuple[str, ...]:
    """Return bounded canonical-name hints for a known city."""

    return KNOWN_CITY_CORE_NAME_HINTS.get(str(city or "").strip(), ())


@dataclass
class ExternalCallBudget:
    """One counter shared by core, evidence, route, and hotel calls."""

    maximum: int
    used: int = 0

    def consume(self) -> None:
        if self.used >= self.maximum:
            raise HotelAmapError(
                "hotel_external_budget_exhausted", "酒店外部调用预算已耗尽", retryable=False
            )
        self.used += 1


@dataclass(frozen=True)
class HotelAreaLimits:
    """Shared hard gates; scale adjustment is bounded by absolute maxima."""

    core_distance_meters: int
    centroid_distance_meters: int
    core_transit_seconds: int
    anchor_transit_seconds: int
    metro_walk_meters: int = 1000
    # Kept in the persisted limits contract as a comparison threshold.  The
    # multi-area planner reports coverage below this value as partial evidence
    # but does not use it as a candidate hard gate.
    min_anchor_coverage: float = 0.6
    min_area_separation_meters: int = 1500


def distance_meters(first: Location, second: Location) -> float:
    radius = 6_371_000
    lat1, lat2 = math.radians(first.latitude), math.radians(second.latitude)
    dlat = lat2 - lat1
    dlon = math.radians(second.longitude - first.longitude)
    value = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * radius * math.asin(math.sqrt(value))


def area_limits_for_anchors(anchors: Sequence[Location]) -> HotelAreaLimits:
    """Use a modest anchor-spread correction with an unbreakable upper bound."""

    spread = 0.0
    for index, first in enumerate(anchors):
        for second in anchors[index + 1 :]:
            spread = max(spread, distance_meters(first, second))
    correction = min(4000.0, max(0.0, spread * 0.20))
    return HotelAreaLimits(
        core_distance_meters=min(18_000, round(12_000 + correction)),
        centroid_distance_meters=min(14_000, round(9_000 + correction)),
        core_transit_seconds=min(3600, round(2700 + correction / 8)),
        anchor_transit_seconds=min(3600, round(3000 + correction / 8)),
    )


def _normalize_name(value: object) -> str:
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]", "", str(value or "").casefold())


def poi_categories(value: object) -> set[str]:
    """Classify only provider POI type/name evidence."""

    if isinstance(value, HotelPOI):
        name, poi_type = value.name, value.poi_type
    elif isinstance(value, dict):
        name = value.get("name", "")
        poi_type = value.get("poi_type", value.get("type", ""))
    else:
        name = getattr(value, "name", "")
        poi_type = getattr(value, "poi_type", getattr(value, "type", ""))
    text = f"{name} {poi_type}"
    result: set[str] = set()
    if is_commercial_complex_or_street(name, poi_type):
        result.add("commercial")
    if str(poi_type).startswith("050") or any(
        token in text for token in ("餐饮", "餐厅", "美食", "火锅", "咖啡", "饭店")
    ):
        result.add("dining")
    if str(poi_type).startswith("100") or any(
        token in text for token in ("酒店", "宾馆", "旅馆", "民宿", "住宿")
    ):
        result.add("hotel")
    return result


def _coerce_poi(value: object) -> HotelPOI | None:
    if isinstance(value, HotelPOI):
        return value
    if isinstance(value, dict):
        location = value.get("location") or {}
        try:
            return HotelPOI(
                str(value.get("poi_id", value.get("id", ""))),
                str(value.get("name", "")),
                str(value.get("address", "")),
                float(value.get("longitude", location.get("longitude", location.get("lng")))),
                float(value.get("latitude", location.get("latitude", location.get("lat")))),
                str(value.get("poi_type", value.get("type", ""))),
            )
        except (AttributeError, TypeError, ValueError):
            return None
    try:
        location = getattr(value, "location")
        return HotelPOI(
            str(getattr(value, "poi_id", getattr(value, "id", ""))),
            str(getattr(value, "name", "")),
            str(getattr(value, "address", "")),
            float(getattr(value, "longitude", location.longitude)),
            float(getattr(value, "latitude", location.latitude)),
            str(getattr(value, "poi_type", getattr(value, "type", ""))),
        )
    except (AttributeError, TypeError, ValueError):
        return None


def _route_field(route: object, name: str, fallback: str, default: object = 0) -> object:
    if isinstance(route, dict):
        return route.get(name, route.get(fallback, default))
    return getattr(route, name, getattr(route, fallback, default))


def _route_metrics(route: object) -> tuple[int, int, int, int]:
    try:
        return (
            max(0, int(float(_route_field(route, "distance_meters", "distance") or 0))),
            max(0, int(float(_route_field(route, "duration_seconds", "duration") or 0))),
            max(0, int(float(_route_field(route, "walking_distance_meters", "walking_distance") or 0))),
            max(0, int(float(_route_field(route, "transfer_count", "transfers") or 0))),
        )
    except (TypeError, ValueError):
        raise HotelAmapError("hotel_route_unavailable", "高德路线结果缺少可用数值", retryable=False)


def propose_city_core_names(llm: object, city: str) -> list[str]:
    """Return bounded LLM name hints; coordinates and facts are never trusted."""

    if llm is None:
        raise HotelAmapError(
            "hotel_city_core_proposal_unavailable", "城市核心提议模型不可用", retryable=True
        )
    messages = [
        {
            "role": "system",
            "content": (
                "只为指定城市提出最多三个公认城市核心地标名称。"
                "名称仅作高德搜索提示，禁止返回坐标、距离、路线或商业事实。"
                "只返回 JSON 对象：{\"names\":[\"…\"]}。"
            ),
        },
        {"role": "user", "content": json.dumps({"city": str(city or "")[:80]}, ensure_ascii=False)},
    ]
    try:
        raw = llm.invoke(messages)
    except Exception as exc:
        raise HotelAmapError(
            "hotel_city_core_proposal_unavailable", "城市核心提议模型不可用", retryable=True
        ) from exc
    decoder = json.JSONDecoder()
    parsed: object = None
    for index, char in enumerate(str(raw or "")):
        if char not in "[{":
            continue
        try:
            parsed, _ = decoder.raw_decode(str(raw)[index:])
            break
        except json.JSONDecodeError:
            continue
    if isinstance(parsed, dict):
        parsed = parsed.get("names", parsed.get("cores", parsed.get("city_cores", [])))
    if not isinstance(parsed, list):
        raise HotelAmapError("hotel_city_core_proposal_invalid", "城市核心提议格式无效", retryable=False)
    result: list[str] = []
    seen: set[str] = set()
    for item in parsed[:3]:
        name = str(item.get("name", "") if isinstance(item, dict) else item).strip()
        normalized = _normalize_name(name)
        if normalized and normalized not in seen:
            seen.add(normalized)
            result.append(name[:120])
    if not result:
        raise HotelAmapError("hotel_city_core_proposal_empty", "城市核心提议为空", retryable=False)
    return result
