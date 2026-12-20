"""Pure deterministic restaurant anchor and area selection rules."""
from dataclasses import dataclass


SIGNAL_PREDICATES = {"recommendation_reason", "recommended_dish", "suitable_scene", "taste", "atmosphere", "queue_experience", "pitfall_tip"}


@dataclass(frozen=True)
class AnchorDecision:
    candidate_id: str
    day_pointer: str
    meal_segment: str
    slot: str
    detour_seconds: int
    reason: str
    risks: tuple[str, ...]


def _values(candidate: dict, key: str) -> set[str]:
    raw = candidate.get(key) or candidate.get("knowledge_signals", {}).get(key) or []
    if isinstance(raw, dict):
        flattened = set()
        for name, values in raw.items():
            flattened.add(str(name).casefold())
            flattened.update(str(value).casefold() for value in (values if isinstance(values, list) else [values]))
        return flattened
    if not isinstance(raw, list): raw = [raw]
    return {str(item).casefold() for item in raw}


def _dietary_conflict(candidate: dict, avoid: set[str]) -> bool:
    tags = _values(candidate, "dietary_tags") | _values(candidate, "dietary_restrictions")
    return bool(tags & avoid)


def _preference_key(candidate: dict, preferences: dict) -> tuple[int, int, int, int, int, int, str]:
    preferred = {str(item).casefold() for item in preferences.get("preferred_tags", [])}
    tags = _values(candidate, "tags") | _values(candidate, "suitable_scene") | _values(candidate, "knowledge_signals")
    hard = 1 if preferred & tags else 0
    confirmed = 1 if candidate.get("user_confirmed") else 0
    source_count = int(candidate.get("source_count", 0) or 0)
    detour = int(candidate.get("detour_seconds", 10**9))
    segment = 1 if candidate.get("scene_matches") else 0
    planner = 1 if candidate.get("planner_same_name") else 0
    return (-hard, -confirmed, detour, -segment, -source_count, -planner, str(candidate.get("property_id") or candidate.get("id", "")))


def select_anchors(candidates: list[dict], route_metrics: list[dict], *, preferences: dict | None = None,
                   max_anchors: int = 3, max_per_day: int = 1) -> list[AnchorDecision]:
    """Select at most three eligible anchors using a lexicographic order.

    This function only consumes already-resolved snapshots and route metrics;
    it has no imports that can perform network, DB or model calls.
    """
    preferences = preferences or {}
    avoid = {str(item).casefold() for item in preferences.get("dietary_restrictions", []) + preferences.get("avoid_tags", [])}
    routes = {(item.get("candidate_id"), item.get("day_pointer"), item.get("meal_segment", "unspecified")): item for item in route_metrics}
    eligible = []
    for candidate in candidates:
        if candidate.get("source_kind") == "planner_meal" and not candidate.get("knowledge_entity_id"):
            continue
        if candidate.get("resolution_status") != "resolved" or candidate.get("dynamic_status") in {"confirmed_closed", "conflict"}:
            continue
        signals = set(candidate.get("knowledge_signals", {}))
        if not signals & SIGNAL_PREDICATES:
            continue
        if _dietary_conflict(candidate, avoid):
            continue
        for key, metric in routes.items():
            if key[0] != candidate.get("id") or metric.get("status") != "complete" or metric.get("detour_seconds") is None:
                continue
            enriched = {**candidate, "detour_seconds": metric["detour_seconds"], "scene_matches": metric.get("scene_matches"), "planner_same_name": metric.get("planner_same_name")}
            eligible.append((enriched, key[1], key[2], metric))
    eligible.sort(key=lambda item: (_preference_key(item[0], preferences), item[1], item[2]))
    decisions: list[AnchorDecision] = []; used_days: set[str] = set(); used_candidates: set[str] = set()
    for candidate, day, segment, metric in eligible:
        if len(decisions) >= min(3, max_anchors) or day in used_days or candidate["id"] in used_candidates:
            continue
        risks = []
        if candidate.get("dynamic_status") == "unknown": risks.append("dynamic_status_unknown")
        if candidate.get("reservation_status") in {None, "unknown"}: risks.append("reservation_status_unknown")
        decisions.append(AnchorDecision(candidate["id"], day, segment, f"anchor_{len(decisions)+1}", int(metric["detour_seconds"]), "基于有效知识、物业和可行路线的确定性建议", tuple(risks)))
        used_days.add(day); used_candidates.add(candidate["id"])
    return decisions


def derive_flexible_areas(days: list[dict], density: dict[tuple[str, str], dict], *, min_pois: int = 3,
                          radius_meters: int = 800, max_per_day: int = 2) -> list[dict]:
    areas = []
    for day in days:
        day_pointer = str(day.get("day_pointer"))
        centers = []
        for kind, point in (("midday", day.get("midday_center")), ("evening", day.get("evening_center"))):
            if point: centers.append((kind, point))
        if len(centers) == 2 and _distance_meters(centers[0][1], centers[1][1]) < 1000:
            first, second = centers
            left, right = density.get((day_pointer, first[0]), {}), density.get((day_pointer, second[0]), {})
            merged = {**left, **right, "nearby_poi_count": max(int(left.get("nearby_poi_count", 0)), int(right.get("nearby_poi_count", 0))), "radius_meters": max(int(left.get("radius_meters", radius_meters)), int(right.get("radius_meters", radius_meters)))}
            centers = [("fallback", {"longitude": (first[1].get("longitude", first[1].get("lng", 0)) + second[1].get("longitude", second[1].get("lng", 0))) / 2, "latitude": (first[1].get("latitude", first[1].get("lat", 0)) + second[1].get("latitude", second[1].get("lat", 0))) / 2})]
            density = {**density, (day_pointer, "fallback"): merged}
        for kind, center in centers[:max_per_day]:
            item = density.get((day_pointer, kind)) or {}
            count = int(item.get("nearby_poi_count", 0))
            if count < min_pois:
                continue
            areas.append({"day_pointer": day_pointer, "kind": kind, "center": center,
                          "radius_meters": int(item.get("radius_meters", radius_meters)),
                          "label": f"{day.get('label', '当日')}附近", "anchor_poi": item.get("anchor_poi"),
                          "nearby_poi_count": count, "knowledge_match_count": int(item.get("knowledge_match_count", 0)),
                          "applies_to": kind, "risks": ["当天实时选择"]})
    return areas


def _distance_meters(left: dict, right: dict) -> float:
    import math
    lon1, lat1 = left.get("longitude", left.get("lng", 0)), left.get("latitude", left.get("lat", 0))
    lon2, lat2 = right.get("longitude", right.get("lng", 0)), right.get("latitude", right.get("lat", 0))
    lat1, lat2 = math.radians(float(lat1)), math.radians(float(lat2))
    a = math.sin((lat2-lat1)/2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(math.radians(float(lon2-lon1))/2) ** 2
    return 6_371_000 * 2 * math.asin(math.sqrt(a))
