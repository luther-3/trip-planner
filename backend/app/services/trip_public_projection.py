"""Public TripPlan projection that removes internal orchestration language."""

from __future__ import annotations

from ..models.schemas import TripPlan


INTERNAL_MEAL_MARKERS = (
    "本餐核验候选不足",
    "跨餐次复用",
    "同名全程最多",
    "该高德POI也以其他名称候选出现",
    "共享全程最多两次",
    "为满足最低候选数",
    "保底类型",
    "fallback_reused",
)


def public_meal_risks(values: list[str] | tuple[str, ...]) -> list[str]:
    return [
        str(value).strip() for value in values
        if str(value).strip()
        and not any(marker in str(value) for marker in INTERNAL_MEAL_MARKERS)
    ]


def sanitize_meal_description(value: str | None) -> str | None:
    if not value:
        return value
    sections: list[str] = []
    for section in str(value).split("；"):
        pieces = [piece.strip() for piece in section.split("、") if piece.strip()]
        kept = public_meal_risks(pieces)
        if kept:
            sections.append("、".join(kept))
    return "；".join(sections)


def public_trip_plan(plan: TripPlan) -> TripPlan:
    days = []
    changed = False
    for day in plan.days:
        meals = []
        for meal in day.meals:
            description = sanitize_meal_description(meal.description)
            changed = changed or description != meal.description
            meals.append(meal.model_copy(update={"description": description}))
        days.append(day.model_copy(update={"meals": meals}))
    return plan.model_copy(update={"days": days}) if changed else plan
