"""Pure meal-slot allocation and deterministic itinerary re-assignment.

The same bounded rules are used when restaurant research first chooses meal
slots and after a final hotel decision changes the attraction-to-day layout.
Neither path performs provider calls; coordinates are reused only when the
saved candidate snapshot already contains them.
"""

from __future__ import annotations

from collections import Counter
import math
from typing import Any

from ..models.schemas import Location, TripPlan
from .entity_resolution import normalize_name
from .restaurant_research_sources import build_day_contexts, distance


LOCATION_RISKS = {
    "门店位置未核实，不能保证顺路",
    "与餐次景点仅有粗直线距离参考，实际绕路尚未核查",
    "仅按行程酒店坐标作直线粗筛，未核查实际回程路线或具体分店",
    "仅按末个景点至行程酒店的直线回程走廊粗筛，实际道路/交通路线及具体分店未核查",
    "同品牌门店位置仅作粗筛，具体分店与路线待确认",
    "该高德POI也以其他名称候选出现，按同一店铺共享全程最多两次的复用上限",
    "本餐核验候选不足，跨餐次复用；同名全程最多两次",
    "候选原属其他餐次，当前餐次实际路线待确认",
}


def restaurant_identity_key(name: str, item: dict) -> str:
    poi_id = item.get("amap_poi_id")
    return f"poi:{poi_id}" if poi_id else f"name:{name}"


def point_to_segment_distance(point: dict, start: Location, end: Location) -> float:
    """Approximate point-to-finite-segment distance in local meters."""

    try:
        longitude = float(point.get("longitude", point.get("lng")))
        latitude = float(point.get("latitude", point.get("lat")))
    except (AttributeError, TypeError, ValueError):
        return math.inf

    earth_radius = 6_371_000.0
    reference_latitude = math.radians((start.latitude + end.latitude + latitude) / 3)
    x_scale = earth_radius * math.cos(reference_latitude) * math.pi / 180
    y_scale = earth_radius * math.pi / 180
    delta_lon = ((end.longitude - start.longitude + 180) % 360) - 180
    end_x, end_y = delta_lon * x_scale, (end.latitude - start.latitude) * y_scale
    point_lon = ((longitude - start.longitude + 180) % 360) - 180
    point_x, point_y = point_lon * x_scale, (latitude - start.latitude) * y_scale
    segment_length_sq = end_x * end_x + end_y * end_y
    if segment_length_sq <= 0:
        return math.hypot(point_x, point_y)
    projection = max(0.0, min(1.0, (point_x * end_x + point_y * end_y) / segment_length_sq))
    nearest_x, nearest_y = projection * end_x, projection * end_y
    return math.hypot(point_x - nearest_x, point_y - nearest_y)


def _hotel_location(plan: TripPlan) -> Location | None:
    hotels = [day.hotel for day in plan.days]
    if not hotels or any(hotel is None or hotel.location is None for hotel in hotels):
        return None
    first = hotels[0]
    if any(
        hotel.name != first.name
        or hotel.location != first.location
        for hotel in hotels[1:]
    ):
        return None
    return first.location


def itinerary_meal_slots(plan: TripPlan) -> list[tuple[str, str, Location]]:
    contexts, _issues = build_day_contexts(plan)
    slots: list[tuple[str, str, Location]] = []
    for context in contexts:
        slots.append((context.pointer, "lunch", context.lunch_destination))
        slots.append((
            context.pointer, "dinner",
            context.dinner_destination or context.lunch_destination,
        ))
    return slots


def allocate_meal_options(
    slot_candidates: dict[tuple[str, str], list[dict]],
    verified_pool: dict[str, dict],
    slots: list[tuple],
    *,
    hotel_location: Location | None = None,
    near_meters: int = 2_000,
    max_straight_meters: int = 5_000,
    max_reuse: int = 2,
) -> list[dict]:
    """Fill all meals fairly before granting optional third choices.

    Reuse is bounded by restaurant identity (POI when available, normalized
    name otherwise), and one identity never appears twice on the same day.
    """

    keys = [(pointer, segment) for pointer, segment, _ in slots]
    centers = {(pointer, segment): center for pointer, segment, center in slots}
    original = {
        key: {
            normalize_name(item.get("display_name", "")): item
            for item in slot_candidates.get(key, [])
            if normalize_name(item.get("display_name", ""))
        }
        for key in keys
    }
    choices = {key: {**verified_pool, **original[key]} for key in keys}
    assigned: dict[tuple[str, str], list[dict]] = {key: [] for key in keys}
    usage: Counter[str] = Counter()
    day_names: dict[str, set[str]] = {}
    name_days: dict[str, set[str]] = {}
    day_order = {
        pointer: index
        for index, pointer in enumerate(dict.fromkeys(row[0] for row in slots))
    }

    def location_fit(key: tuple[str, str], item: dict) -> tuple[int, float | None, str] | None:
        points = item.get("_poi_points") or []
        if not points:
            return (2, None, "not_verified")
        basis_order = {"meal_anchor": 0, "trip_hotel": 1, "dinner_return_corridor": 2}
        best = min(
            (distance(point, centers[key]), basis_order["meal_anchor"], "meal_anchor")
            for point in points
        )
        if key[1] == "dinner" and hotel_location is not None:
            for point in points:
                best = min(best, (
                    distance(point, hotel_location), basis_order["trip_hotel"], "trip_hotel",
                ))
                best = min(best, (
                    point_to_segment_distance(point, centers[key], hotel_location),
                    basis_order["dinner_return_corridor"], "dinner_return_corridor",
                ))
        meters, _order, basis = best
        if meters > max_straight_meters:
            return None
        return (0 if meters <= near_meters else 1, meters, basis)

    def available(key: tuple[str, str], target_count: int) -> list[tuple[str, dict]]:
        pointer, segment = key
        return [
            (name, item) for name, item in choices[key].items()
            if usage[restaurant_identity_key(name, item)] < max_reuse
            and restaurant_identity_key(name, item) not in day_names.get(pointer, set())
            and (item.get("allowed_meal_segment") in (None, segment))
            and (target_count < 3 or name in original[key])
            and location_fit(key, item) is not None
        ]

    def candidate_rank(key: tuple[str, str], pair: tuple[str, dict]) -> tuple:
        name, item = pair
        identity = restaurant_identity_key(name, item)
        pointer, _segment = key
        cuisine = str(item.get("cuisine_type") or "本地特色").strip().casefold()
        used_cuisines = {
            str(row.get("cuisine_type") or "本地特色").strip().casefold()
            for row in assigned[key]
        }
        adjacent = any(
            abs(day_order.get(pointer, 0) - day_order.get(day, 0)) == 1
            for day in name_days.get(identity, set())
        )
        fit = location_fit(key, item)
        assert fit is not None
        return (
            fit[0], name not in original[key], usage[identity] > 0,
            adjacent, item.get("source_kind") != "local_knowledge",
            cuisine in used_cuisines,
            fit[1] if fit[1] is not None else float("inf"), name,
        )

    for target_count in (1, 2, 3):
        if target_count == 3 and any(len(rows) < 2 for rows in assigned.values()):
            break
        while True:
            pending = [
                key for key in keys
                if len(assigned[key]) < target_count and available(key, target_count)
            ]
            if not pending:
                break
            key = min(
                pending,
                key=lambda value: (
                    len(original[value]), len(available(value, target_count)),
                    len(assigned[value]), keys.index(value),
                ),
            )
            name, item = min(
                available(key, target_count), key=lambda pair: candidate_rank(key, pair)
            )
            pointer, segment = key
            copy = dict(item)
            copy.update({"day_pointer": pointer, "meal_segment": segment})
            copy.pop("_poi_points", None)
            risks = list(copy.get("risks") or [])
            fit = location_fit(key, item)
            assert fit is not None
            level, meters, basis = fit
            rounded_meters = round(meters) if meters is not None else None
            explanations = {
                "meal_anchor": f"距当餐景点直线约{rounded_meters}米，仅作粗略位置适配，未核查道路或公共交通路线。",
                "trip_hotel": f"距行程酒店坐标直线约{rounded_meters}米，仅作粗略位置适配，未核查道路或公共交通路线。",
                "dinner_return_corridor": f"距末个景点至行程酒店的直线回程走廊约{rounded_meters}米，仅作粗略位置适配，未核查实际路线。",
                "not_verified": "没有可用门店坐标，不能判断是否靠近景点、酒店或回程方向。",
            }
            copy["location_fit"] = {
                "status": ("near", "possible", "unknown")[level],
                "basis": {
                    "meal_anchor": "straight_line_to_meal_anchor",
                    "trip_hotel": "straight_line_to_trip_hotel",
                    "dinner_return_corridor": "straight_line_to_dinner_return_corridor",
                    "not_verified": "not_verified",
                }[basis],
                "meters": rounded_meters,
                "explanation": explanations[basis],
                "route_verified": False,
            }
            if level == 2:
                risks.append("门店位置未核实，不能保证顺路")
            elif level == 1 and basis == "meal_anchor":
                risks.append("与餐次景点仅有粗直线距离参考，实际绕路尚未核查")
            elif basis == "trip_hotel":
                risks.append("仅按行程酒店坐标作直线粗筛，未核查实际回程路线或具体分店")
            elif basis == "dinner_return_corridor":
                risks.append("仅按末个景点至行程酒店的直线回程走廊粗筛，实际道路/交通路线及具体分店未核查")
            if copy.get("verification_status") == "brand_area":
                area_by_basis = {
                    "meal_anchor": "当日景点周边有同品牌候选点位（具体分店待确认）",
                    "trip_hotel": "行程酒店周边有同品牌候选点位（具体分店待确认）",
                    "dinner_return_corridor": "末个景点至行程酒店回程走廊周边有同品牌候选点位（具体分店待确认）",
                }
                copy["area_label"] = area_by_basis.get(basis, "区域待确认") if level == 0 else "区域待确认"
                risks.append("同品牌门店位置仅作粗筛，具体分店与路线待确认")
            identity = restaurant_identity_key(name, item)
            if usage[identity] > 0:
                copy["fallback_reused"] = True
                if item.get("amap_poi_id"):
                    risks.append("该高德POI也以其他名称候选出现，按同一店铺共享全程最多两次的复用上限")
                else:
                    risks.append("本餐核验候选不足，跨餐次复用；同名全程最多两次")
            if name not in original[key]:
                copy["fallback_reused"] = True
                risks.append("候选原属其他餐次，当前餐次实际路线待确认")
            copy["risks"] = list(dict.fromkeys(risks))
            assigned[key].append(copy)
            usage[identity] += 1
            day_names.setdefault(pointer, set()).add(identity)
            name_days.setdefault(identity, set()).add(pointer)

    return [item for key in keys for item in assigned[key]]


def reallocate_meal_options(
    plan: TripPlan, options: Any,
) -> tuple[list[dict], list[dict]]:
    """Reassign persisted options to the final itinerary without reusing stale fit.

    The only coordinate evidence reused here is an option's saved exact POI
    location. Brand/area candidates without an exact location remain unknown.
    """

    slots = itinerary_meal_slots(plan)
    candidates: dict[str, dict] = {}
    source_by_name: dict[str, dict] = {}
    for raw in options or ():
        if not isinstance(raw, dict):
            continue
        if raw.get("meal_segment") not in {"lunch", "dinner"}:
            # Reallocation may move a legitimate lunch/dinner to fit the final
            # attraction layout, but it must never promote breakfast, snacks,
            # or malformed source entries into a main meal.
            continue
        name = str(raw.get("display_name") or "").strip()
        normalized = normalize_name(name)
        if not normalized:
            continue
        item = dict(raw)
        previous_pointer = item.get("day_pointer")
        if previous_pointer is not None:
            item["previous_day_pointer"] = previous_pointer
        item.pop("location_fit", None)
        item.pop("fallback_reused", None)
        if item.get("verification_status") == "brand_area":
            item["area_label"] = "区域待确认"
        item["risks"] = [risk for risk in item.get("risks", []) if risk not in LOCATION_RISKS]
        location = item.get("location")
        # Only an exact saved POI snapshot is positional evidence.  Brand
        # matches and unverified/model candidates may carry stale or guessed
        # coordinates; never turn those into final-itinerary proximity.
        item["_poi_points"] = (
            [location]
            if item.get("verification_status") == "exact_poi"
            and isinstance(location, dict)
            else []
        )
        if item.get("verification_status") != "exact_poi":
            # Old branch guesses and model-supplied coordinates can never be
            # promoted into the final public Meal as an exact store location.
            item.pop("location", None)
            item.pop("address", None)
            item.pop("amap_poi_id", None)
        source_by_name.setdefault(normalized, dict(raw))
        candidates.setdefault(normalized, item)
    if not candidates:
        return [], []
    if not slots:
        return [], [
            {
                "status": "omitted", "kind": "meal_option",
                "display_name": item.get("display_name"),
                "source_kind": item.get("source_kind") or "unknown",
                "reason": "final_itinerary_meal_anchor_missing",
            }
            for item in source_by_name.values()
        ]
    all_candidates = list(candidates.values())
    per_slot = {(pointer, segment): all_candidates for pointer, segment, _ in slots}
    allocated = allocate_meal_options(
        per_slot, candidates, slots, hotel_location=_hotel_location(plan),
    )
    area_by_basis = {
        "straight_line_to_meal_anchor": "最终行程当日景点附近",
        "straight_line_to_trip_hotel": "最终行程酒店附近",
        "straight_line_to_dinner_return_corridor": "最终末景点至酒店回程方向",
        "not_verified": "区域待确认",
    }
    for item in allocated:
        fit = item.get("location_fit") or {}
        if item.get("verification_status") == "exact_poi":
            item["area_label"] = area_by_basis.get(fit.get("basis"), "区域待确认")
        else:
            # Do not leak a previous slot's location description into the
            # final itinerary.  Keep source evidence separately on the item.
            item["area_label"] = "区域待确认"
    assigned_names = {
        normalize_name(item.get("display_name", "")) for item in allocated
    }
    omitted = [
        {
            "status": "omitted", "kind": "meal_option",
            "display_name": source_by_name[name].get("display_name"),
            "source_kind": source_by_name[name].get("source_kind") or "unknown",
            "previous_day_pointer": source_by_name[name].get("day_pointer"),
            "reason": "final_itinerary_location_or_reuse_limit",
        }
        for name in candidates if name not in assigned_names
    ]
    return allocated, omitted
