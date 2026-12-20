"""Orchestration boundary for restaurant planning.

The planning core is intentionally side-effect free. Adapters/repositories can
persist its result after all external calls have completed.
"""
from dataclasses import dataclass, field

from .restaurant_rules import AnchorDecision, derive_flexible_areas, select_anchors


@dataclass(frozen=True)
class RestaurantPlanResult:
    status: str
    anchors: tuple[AnchorDecision, ...] = ()
    areas: tuple[dict, ...] = ()
    issues: tuple[str, ...] = ()
    external_calls: int = 0


class RestaurantPipeline:
    RULES_VERSION = "restaurant-v1"

    def __init__(self, *, max_external_calls: int = 120, max_recall: int = 30):
        self.max_external_calls = max_external_calls
        self.max_recall = max_recall

    def plan(self, *, candidates: list[dict], route_metrics: list[dict], days: list[dict],
             density: dict[tuple[str, str], dict], preferences: dict | None = None,
             external_calls: int = 0, cancelled: bool = False, failed: bool = False) -> RestaurantPlanResult:
        if cancelled:
            return RestaurantPlanResult("cancelled")
        if failed:
            return RestaurantPlanResult("failed", issues=("provider_failed",), external_calls=external_calls)
        issues: list[str] = []
        if len(candidates) > self.max_recall:
            candidates = candidates[:self.max_recall]
            issues.append("recall_limit")
        if external_calls > self.max_external_calls:
            issues.append("external_call_budget")
        if not candidates:
            issues.append("offline_knowledge_insufficient")
        anchors = select_anchors(candidates, route_metrics, preferences=preferences)
        areas = derive_flexible_areas(days, density)
        if not route_metrics and candidates:
            issues.append("routes_unknown")
        if any(item.get("status") != "complete" for item in route_metrics):
            issues.append("partial_route_metrics")
        if any(item.get("nearby_poi_count", 0) < 3 for item in density.values()):
            issues.append("partial_density")
        return RestaurantPlanResult("partial" if issues else "ready", tuple(anchors), tuple(areas), tuple(dict.fromkeys(issues)), external_calls)
