"""Small provider-facing helpers for the restaurant research worker."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import math
from typing import Any, Callable

from ..adapters.restaurant.amap import RestaurantAmapError, RestaurantAmapProvider
from ..models.schemas import Location


@dataclass
class CallBudget:
    limit: int
    used: int = 0

    @property
    def remaining(self) -> int:
        return max(0, self.limit - self.used)

    def reserve(self, maximum: int) -> bool:
        if maximum < 1 or self.remaining < maximum:
            return False
        self.used += maximum
        return True

    def reconcile(self, reserved: int, actual: int | None) -> None:
        if actual is not None:
            self.used -= max(0, reserved - max(0, actual))


@dataclass(frozen=True)
class DayContext:
    pointer: str
    label: str
    mode: str
    lunch_origin: Location
    lunch_destination: Location
    dinner_origin: Location | None
    dinner_destination: Location | None

    def entries(self) -> tuple[tuple[str, Location, Location], ...]:
        result = [("lunch", self.lunch_origin, self.lunch_destination)]
        if self.dinner_origin is not None and self.dinner_destination is not None:
            result.append(("dinner", self.dinner_origin, self.dinner_destination))
        return tuple(result)


def build_day_contexts(plan: Any) -> tuple[list[DayContext], list[dict]]:
    contexts: list[DayContext] = []
    issues: list[dict] = []
    for index, day in enumerate(plan.days):
        points = [item.location for item in day.attractions if item.location]
        pointer = f"/days/{index}"
        if not points:
            issues.append({"code": "skeleton_missing", "target_ref": pointer})
            continue
        middle, last = points[len(points) // 2], points[-1]
        dinner_origin = middle if len(points) > 1 and middle != last else None
        contexts.append(DayContext(
            pointer=pointer,
            label=day.date,
            mode=("driving" if any(token in str(day.transportation or "").casefold() for token in ("taxi", "打车", "出租")) else "transit"),
            lunch_origin=points[0], lunch_destination=middle,
            dinner_origin=dinner_origin, dinner_destination=last if dinner_origin is not None else None,
        ))
    return contexts, issues


def route_entries(contexts: list[DayContext]):
    for context in contexts:
        for meal, origin, destination in context.entries():
            yield {
                "day_pointer": context.pointer,
                "meal_segment": meal,
                "origin": origin,
                "destination": destination,
                "origin_ref": f"{context.pointer}/{meal}/origin",
                "destination_ref": f"{context.pointer}/{meal}/destination",
                "mode": context.mode,
            }


def provider_has(provider: RestaurantAmapProvider, name: str) -> bool:
    return callable(getattr(provider, name, None))


def provider_configured(provider: RestaurantAmapProvider) -> bool:
    service = getattr(provider, "service", None)
    if service is None and hasattr(provider, "service"):
        return False
    return bool(getattr(service, "is_configured", True))


def invoke(provider: RestaurantAmapProvider, budget: CallBudget, maximum: int,
           callback: Callable[[], Any]) -> tuple[Any | None, str | None]:
    if not budget.reserve(maximum):
        return None, "budget_exhausted"
    before = getattr(provider, "calls", None)
    try:
        return callback(), None
    except RestaurantAmapError as exc:
        return None, error_code(exc)
    except (TimeoutError, ConnectionError) as exc:
        return None, error_code(exc)
    except Exception:
        return None, "provider_failed"
    finally:
        after = getattr(provider, "calls", None)
        actual = after - before if isinstance(before, int) and isinstance(after, int) and after >= before else None
        budget.reconcile(maximum, actual)


def resolve_candidate(provider: RestaurantAmapProvider, candidate: dict, city: str,
                      budget: CallBudget, attempts: list[dict]) -> tuple[str, list[Any], str | None]:
    started = datetime.now(timezone.utc).isoformat()
    result, failure = invoke(provider, budget, 1, lambda: provider.resolve(candidate["display_name"], city))
    if result is None:
        status = "not_configured" if failure == "amap_not_configured" else "rejected" if failure == "budget_exhausted" else "failed"
        append_attempt(attempts, "resolve", candidate, status, failure or "amap_unavailable", started=started)
        return "unresolved", [], failure or "amap_unavailable"
    try:
        resolution, rows = result
        resolution = str(getattr(resolution, "value", resolution))
        rows = list(rows or [])
    except (TypeError, ValueError):
        append_attempt(attempts, "resolve", candidate, "failed", "adapter_response_invalid", started=started)
        return "unresolved", [], "adapter_response_invalid"
    append_attempt(
        attempts, "resolve", candidate,
        "succeeded" if resolution == "resolved" else "rejected" if resolution == "review_required" else "not_found",
        None if resolution == "resolved" else "amap_name_ambiguous" if resolution == "review_required" else "amap_poi_not_found",
        started=started,
    )
    return resolution, rows, None


def collect_density(provider: RestaurantAmapProvider, contexts: list[DayContext], candidates: list[dict],
                    budget: CallBudget, attempts: list[dict], *, radius_meters: int,
                    min_pois: int, max_calls: int) -> tuple[dict[tuple[str, str], dict], list[dict]]:
    density: dict[tuple[str, str], dict] = {}
    issues: list[dict] = []
    for context in contexts:
        centers = [("midday", context.lunch_destination), ("evening", context.dinner_destination or context.lunch_destination)]
        for kind, center in centers:
            key = (context.pointer, kind)
            value = {"nearby_poi_count": 0, "radius_meters": radius_meters, "source_refs": [], "risks": []}
            if not provider_has(provider, "nearby_dining"):
                value["risks"].append("provider_capability_missing:nearby_dining")
                append_attempt(attempts, "density", {"id": key[0]}, "not_configured", "provider_capability_missing", key[0])
                density[key] = value
                continue
            if not provider_configured(provider):
                value["risks"].append("amap_not_configured")
                append_attempt(attempts, "density", {"id": key[0]}, "not_configured", "amap_not_configured", key[0])
                density[key] = value
                continue
            started = datetime.now(timezone.utc).isoformat()
            result, failure = invoke(
                provider, budget, max_calls,
                lambda: provider.nearby_dining(center, radius_meters=radius_meters, min_pois=min_pois),
            )
            if result is None:
                value["risks"].append(failure or "density_unavailable")
                status = "rejected" if failure == "budget_exhausted" else "failed"
                append_attempt(attempts, "density", {"id": key[0]}, status, failure or "density_unavailable", key[0], started)
                if failure == "budget_exhausted":
                    issues.append({"code": "budget_exhausted:density"})
                density[key] = value
                continue
            try:
                pois, radius = result
                pois = list(pois or [])
            except (TypeError, ValueError):
                pois, radius, failure = [], radius_meters, "adapter_response_invalid"
            pois = sorted(pois, key=lambda row: row.poi_id)
            value.update({
                "nearby_poi_count": len(pois),
                "radius_meters": int(radius or radius_meters),
                "source_refs": [f"amap:poi:{row.poi_id}" for row in pois[:20]],
                "anchor_poi": pois[0].name if pois else None,
                "knowledge_match_count": sum(
                    1 for candidate in candidates
                    if candidate.get("location") and distance(candidate["location"], center) <= int(radius or radius_meters)
                ),
            })
            if failure:
                value["risks"].append(failure)
                append_attempt(attempts, "density", {"id": key[0]}, "failed", failure, key[0], started)
            elif len(pois) >= min_pois:
                append_attempt(attempts, "density", {"id": key[0]}, "succeeded", None, key[0], started)
            else:
                value["risks"].append("density_below_minimum")
                append_attempt(attempts, "density", {"id": key[0]}, "failed", "density_below_minimum", key[0], started)
            density[key] = value
    return density, issues


def append_attempt(attempts: list[dict], purpose: str, target: dict, status: str,
                   error: str | None, target_suffix: str | None = None,
                   started: str | None = None) -> None:
    now = datetime.now(timezone.utc).isoformat()
    attempts.append({
        "provider": "amap", "purpose": purpose,
        "target_ref": f"candidate:{target.get('id')}" + (f":{target_suffix}" if target_suffix else ""),
        "status": status, "attempt_no": 1, "error_code": error,
        "started_at": started or now, "finished_at": now,
    })


def route_duration(route: Any) -> int | None:
    value = getattr(route, "duration_seconds", None)
    if value is None and isinstance(route, dict):
        value = route.get("duration_seconds", route.get("duration"))
    try:
        return max(0, int(value)) if value is not None else None
    except (TypeError, ValueError):
        return None


def route_distance(route: Any) -> int | None:
    value = getattr(route, "distance_meters", None)
    if value is None and isinstance(route, dict):
        value = route.get("distance_meters", route.get("distance"))
    try:
        return max(0, int(value)) if value is not None else None
    except (TypeError, ValueError):
        return None


def route_source(route: Any) -> str:
    value = getattr(route, "source_ref", None)
    if value is None and isinstance(route, dict):
        value = route.get("source_ref")
    return str(value or "amap:route")


def error_code(exc: Exception) -> str:
    if isinstance(exc, RestaurantAmapError):
        value = str(exc)
        if value and len(value) <= 80 and all(char.isalnum() or char in "_-" for char in value):
            return value
    if isinstance(exc, TimeoutError):
        return "provider_timeout"
    if isinstance(exc, ConnectionError):
        return "provider_unavailable"
    return "provider_failed"


def distance(left: dict, right: Location) -> float:
    try:
        lon1 = float(left.get("longitude", left.get("lng")))
        lat1 = float(left.get("latitude", left.get("lat")))
    except (AttributeError, TypeError, ValueError):
        return math.inf
    lat1_rad, lat2_rad = math.radians(lat1), math.radians(right.latitude)
    a = math.sin((lat2_rad - math.radians(lat1)) / 2) ** 2 + math.cos(lat1_rad) * math.cos(lat2_rad) * math.sin(math.radians(right.longitude - lon1) / 2) ** 2
    return 6_371_000 * 2 * math.asin(math.sqrt(a))
