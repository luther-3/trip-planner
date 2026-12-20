"""Rules with no database, HTTP, or model dependencies."""

from dataclasses import dataclass


@dataclass(frozen=True)
class RuleResult:
    rule_code: str
    status: str
    severity: str
    message: str
    details: dict


def normalize_transport(value: str | None) -> str:
    text = (value or "").strip().casefold()
    if any(token in text for token in ("公共交通", "公交", "地铁", "transit")):
        return "transit"
    if any(token in text for token in ("自驾", "驾车", "开车", "driving")):
        return "driving"
    if any(token in text for token in ("打车", "出租车", "网约车", "taxi")):
        return "driving"
    if any(token in text for token in ("步行", "walking")):
        return "walking"
    return "unknown"


def evaluate_walk_threshold(distance_meters: float, *, max_meters: int = 2000) -> RuleResult:
    if distance_meters < 0:
        return RuleResult("leg.walk_threshold", "unknown", "warning", "步行距离数据无效", {"distance_meters": distance_meters})
    if distance_meters <= max_meters:
        return RuleResult("leg.walk_threshold", "confirmed", "info", "相邻地点可按步行估算", {"distance_meters": distance_meters, "max_meters": max_meters, "selected_mode": "walking"})
    return RuleResult("leg.walk_threshold", "risk", "warning", "步行距离超过宽松阈值，将采用主要交通方式", {"distance_meters": distance_meters, "max_meters": max_meters})


def evaluate_load(visit_minutes: int, route_minutes: int, *, normal: int = 480, blocking: int = 660, day_window: int = 600) -> RuleResult:
    total = visit_minutes + route_minutes
    details = {"visit_minutes": visit_minutes, "route_minutes": route_minutes, "estimated_minutes": total, "day_window_minutes": day_window}
    if total <= normal:
        return RuleResult("day.estimated_load", "confirmed", "info", "按默认日窗行程负荷正常", details)
    if total <= blocking:
        return RuleResult("day.estimated_load", "risk", "warning", "按默认日窗行程负荷偏高", details)
    return RuleResult("day.estimated_load", "conflict", "blocking", "按默认日窗行程负荷明显超限", details)
