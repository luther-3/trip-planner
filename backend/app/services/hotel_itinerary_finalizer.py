"""Strict, fact-preserving finalization of a thin hotel itinerary.

The model is deliberately only allowed to choose dates and order opaque
attraction tokens.  Attractions and hotel identity are reconstructed from the
server-owned inputs after validation; model text can never replace facts.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import hashlib
import json
from typing import Any, Callable, Mapping

from hello_agents import HelloAgentsException

from pydantic import BaseModel, ConfigDict, Field, StrictStr, ValidationError

from ..models.schemas import Attraction, Hotel, Location, Meal, TripPlan
from .restaurant_meal_allocation import reallocate_meal_options
from .trip_public_projection import public_meal_risks


class FinalizationError(RuntimeError):
    """A non-retryable finalizer contract or identity failure."""

    retryable = False

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class FinalizationProviderError(FinalizationError):
    """A known transient provider failure, safe for JobWorker retry."""

    retryable = True


class FinalizerDayOutput(BaseModel):
    """The only per-day data accepted from the model."""

    model_config = ConfigDict(extra="forbid", strict=True)

    date: StrictStr
    attraction_tokens: list[StrictStr] = Field(default_factory=list)
    explanation: StrictStr = ""


class FinalizerOutput(BaseModel):
    """Strict model response; no attraction or hotel objects are accepted."""

    model_config = ConfigDict(extra="forbid", strict=True)

    days: list[FinalizerDayOutput]
    change_summary: StrictStr = ""
    hotel_return_explanation: StrictStr = ""


@dataclass(frozen=True)
class FinalizationResult:
    plan: TripPlan
    output: FinalizerOutput
    tokens_by_token: dict[str, Attraction]
    restaurant_report: tuple[dict[str, Any], ...] = ()


def _canonical_attraction(attraction: Attraction) -> str:
    return json.dumps(
        attraction.model_dump(mode="json"),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def build_attraction_tokens(plan: TripPlan) -> dict[str, Attraction]:
    """Return deterministic opaque tokens for every fixed attraction.

    The occurrence number disambiguates duplicate attraction objects while the
    complete serialized server object makes the token stable for one immutable
    TripVersion.  Names and other facts are intentionally absent from tokens.
    """

    result: dict[str, Attraction] = {}
    for token, attraction in _token_items(plan):
        # A cryptographic collision is not a reason to silently replace a
        # fact.  Make it an explicit server error instead.
        if token in result:
            raise FinalizationError("finalization_token_collision", "景点 token 生成冲突")
        result[token] = attraction
    return result


def _token_items(plan: TripPlan) -> list[tuple[str, Attraction]]:
    """Tokenize in source traversal order, including repeated object identity."""
    result: list[tuple[str, Attraction]] = []
    occurrences: dict[str, int] = {}
    for day in plan.days:
        for attraction in day.attractions:
            fingerprint = hashlib.sha256(_canonical_attraction(attraction).encode("utf-8")).hexdigest()
            ordinal = occurrences.get(fingerprint, 0)
            occurrences[fingerprint] = ordinal + 1
            token = "at_" + hashlib.sha256(f"{fingerprint}:{ordinal}".encode("ascii")).hexdigest()[:32]
            result.append((token, attraction))
    return result


def _restaurant_input(restaurant_anchors: Any) -> list[dict[str, Any]]:
    result = []
    for anchor in restaurant_anchors or ():
        candidate = anchor.get("candidate") if isinstance(anchor, Mapping) else None
        if not isinstance(anchor, Mapping) or not isinstance(candidate, Mapping):
            continue
        location = candidate.get("location")
        evidence = candidate.get("evidence") or []
        result.append({
            "anchor_id": anchor.get("id"),
            "candidate_id": anchor.get("candidate_id"),
            "day_pointer": anchor.get("day_pointer"),
            "meal_segment": anchor.get("meal_segment"),
            "display_name": candidate.get("display_name"),
            "address": candidate.get("address") or "",
            "location": location,
            "source_kind": candidate.get("source_kind") or "unknown",
            "source_ref": candidate.get("source_ref"),
            "dynamic_status": candidate.get("dynamic_status") or "unknown",
            "price_status": candidate.get("price_status") or "unknown",
            "reservation_status": candidate.get("reservation_status") or "unknown",
            "detour_seconds": anchor.get("detour_seconds"),
            "final_hotel_route_status": anchor.get("final_hotel_route_status", "unknown"),
            "final_hotel_route_reason": anchor.get("final_hotel_route_reason"),
            "risk": list(anchor.get("risk") or []),
            "evidence_refs": [
                {
                    "predicate": item.get("predicate"),
                    "source_kind": item.get("source_kind"),
                    "captured_at": item.get("captured_at"),
                    "valid_until": item.get("valid_until"),
                }
                for item in evidence[:10] if isinstance(item, Mapping)
            ],
        })
    return result


def finalizer_input(
    plan: TripPlan,
    hotel_property: Mapping[str, Any] | Hotel,
    *,
    restaurant_anchors: Any = (),
    restaurant_options: Any = (),
) -> dict[str, Any]:
    """Build the model input without exposing mutable identity to the model."""

    token_items = _token_items(plan)
    token_by_position = iter(token_items)
    days = []
    for day in plan.days:
        days.append({
            "date": day.date,
            "attraction_tokens": [next(token_by_position)[0] for item in day.attractions],
        })
    attraction_facts = [
        {
            "token": token,
            "name": attraction.name,
            "address": attraction.address,
            "location": attraction.location.model_dump(mode="json"),
            "visit_duration": attraction.visit_duration,
        }
        for token, attraction in token_items
    ]
    hotel = _server_hotel(hotel_property)
    return {
        "dates": [day.date for day in plan.days],
        "days": days,
        # Facts are read-only context for scheduling decisions.  The response
        # schema has no field into which the model could write them back.
        "attraction_facts": attraction_facts,
        "hotel": {
            "name": hotel.name,
            "address": hotel.address,
            "location": hotel.location.model_dump(mode="json") if hotel.location else None,
        },
        "restaurant_anchors": _restaurant_input(restaurant_anchors),
        # Meal options are server-owned read-only suggestions.  The model is
        # not allowed to edit or invent them; they are applied after token
        # validation just like the selected hotel facts.
        "restaurant_options": [
            {
                "display_name": item.get("display_name"),
                "cuisine_type": item.get("cuisine_type"),
                "verification_status": item.get("verification_status"),
            }
            for item in (restaurant_options or ())
            if isinstance(item, Mapping)
        ],
        "rules": {
            "use_each_token_exactly_once": True,
            "hotel_identity_is_server_owned": True,
            "do_not_output_attraction_facts": True,
            "restaurant_anchor_identity_is_server_owned": True,
            "restaurant_anchors_are_not_model_editable": True,
            "meal_options_are_reassigned_after_final_attractions": True,
        },
        "output_schema": {
            "type": "object",
            "required": ["days", "change_summary", "hotel_return_explanation"],
            "additionalProperties": False,
            "properties": {
                "days": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["date", "attraction_tokens", "explanation"],
                        "additionalProperties": False,
                        "properties": {
                            "date": {"type": "string"},
                            "attraction_tokens": {"type": "array", "items": {"type": "string"}},
                            "explanation": {"type": "string"},
                        },
                    },
                },
                "change_summary": {"type": "string"},
                "hotel_return_explanation": {"type": "string"},
            },
        },
    }


def _server_hotel(hotel_property: Mapping[str, Any] | Hotel) -> Hotel:
    """Project only trusted property fields into the output hotel model."""

    if isinstance(hotel_property, Hotel):
        # A Hotel supplied by the server is already a validated fact object.
        if not hotel_property.name.strip() or hotel_property.location is None:
            raise FinalizationError("finalization_hotel_invalid", "所选酒店事实不完整")
        return hotel_property
    if not isinstance(hotel_property, Mapping):
        raise FinalizationError("finalization_hotel_invalid", "所选酒店事实无效")
    name = hotel_property.get("name", hotel_property.get("hotel_name"))
    address = hotel_property.get("address") or ""
    location = hotel_property.get("location")
    if location is None and hotel_property.get("longitude") is not None and hotel_property.get("latitude") is not None:
        location = {"longitude": hotel_property["longitude"], "latitude": hotel_property["latitude"]}
    if not isinstance(name, str) or not name.strip() or not isinstance(address, str) or not isinstance(location, Mapping):
        raise FinalizationError("finalization_hotel_invalid", "所选酒店事实不完整")
    try:
        point = Location.model_validate({"longitude": location["longitude"], "latitude": location["latitude"]})
    except (KeyError, TypeError, ValueError, ValidationError) as exc:
        raise FinalizationError("finalization_hotel_invalid", "所选酒店坐标无效") from exc
    return Hotel(name=name.strip(), address=address.strip(), location=point)


def _parse_output(raw: str | Mapping[str, Any] | FinalizerOutput) -> FinalizerOutput:
    if isinstance(raw, FinalizerOutput):
        return raw
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise FinalizationError("finalization_invalid_json", "最终行程模型输出不是合法 JSON") from exc
    if not isinstance(raw, Mapping):
        raise FinalizationError("finalization_schema_invalid", "最终行程模型输出结构无效")
    try:
        return FinalizerOutput.model_validate(raw)
    except ValidationError as exc:
        raise FinalizationError("finalization_schema_invalid", "最终行程模型输出结构无效") from exc


def validate_and_rebuild(
    plan: TripPlan,
    hotel_property: Mapping[str, Any] | Hotel,
    raw_output: str | Mapping[str, Any] | FinalizerOutput,
    *,
    restaurant_anchors: Any = (),
    restaurant_options: Any = (),
    breakfast_options: Any = (),
    restaurant_anchor_rechecker: Callable[[TripPlan, Any], Any] | None = None,
) -> FinalizationResult:
    """Validate model choices and rebuild a fact-preserving TripPlan.

    Dates must match exactly as a set and cardinality.  Every opaque token in
    the immutable source plan must occur exactly once in the output.  The
    original Attraction instances are placed into the new days unchanged.
    """

    output = _parse_output(raw_output)
    if len(output.days) != len(plan.days):
        raise FinalizationError("finalization_dates_invalid", "最终行程天数与原行程不一致")
    source_dates = [day.date for day in plan.days]
    output_dates = [day.date for day in output.days]
    try:
        for value in output_dates:
            date.fromisoformat(value)
    except ValueError as exc:
        raise FinalizationError("finalization_dates_invalid", "最终行程日期无效") from exc
    if output_dates != source_dates:
        raise FinalizationError("finalization_dates_invalid", "最终行程日期顺序与原行程不一致")

    tokens = build_attraction_tokens(plan)
    seen: list[str] = [token for day in output.days for token in day.attraction_tokens]
    unknown = [token for token in seen if token not in tokens]
    duplicates = sorted({token for token in seen if seen.count(token) > 1})
    missing = sorted(set(tokens) - set(seen))
    if unknown or duplicates or missing or len(seen) != len(tokens):
        raise FinalizationError("finalization_tokens_invalid", "最终行程景点 token 不完整或包含未知项")

    hotel = _server_hotel(hotel_property)
    source_by_date = {day.date: day for day in plan.days}
    rebuilt_days = []
    for index, selected_day in enumerate(output.days):
        template = source_by_date[selected_day.date]
        explanation = selected_day.explanation or template.description
        rebuilt_days.append(template.model_copy(update={
            "date": selected_day.date,
            "day_index": index,
            "description": explanation,
            "attractions": [tokens[token] for token in selected_day.attraction_tokens],
            "hotel": hotel,
            "accommodation": hotel.name,
            # The old day assignment was based on the pre-hotel/pre-final
            # itinerary.  Never carry those meals into the finalized plan.
            "meals": [],
        }))
    rebuilt = plan.model_copy(update={"days": rebuilt_days})
    allocated_options, omitted_options = reallocate_meal_options(rebuilt, restaurant_options)
    rebuilt, option_report = apply_restaurant_options(
        rebuilt, allocated_options, breakfast_options=breakfast_options,
    )
    option_report = [*omitted_options, *option_report]
    anchors_for_projection = restaurant_anchors
    if restaurant_anchor_rechecker is not None:
        anchors_for_projection = restaurant_anchor_rechecker(rebuilt, restaurant_anchors)
    rebuilt, restaurant_report = _apply_restaurant_anchors(rebuilt, anchors_for_projection)
    restaurant_report.extend(option_report)
    return FinalizationResult(
        plan=rebuilt, output=output, tokens_by_token=tokens,
        restaurant_report=tuple(restaurant_report),
    )


def _apply_restaurant_anchors(plan: TripPlan, anchors: Any) -> tuple[TripPlan, list[dict[str, Any]]]:
    """Add only provider-rechecked anchors; retain omission reasons."""
    days = list(plan.days)
    report: list[dict[str, Any]] = []
    for ordinal, anchor in enumerate(anchors or ()):
        if not isinstance(anchor, Mapping):
            continue
        anchor_id = str(anchor.get("id") or anchor.get("candidate_id") or "")
        candidate = anchor.get("candidate")

        def report_item(status: str, reason: str | None = None, **extra: Any) -> dict[str, Any]:
            source_kind = candidate.get("source_kind") if isinstance(candidate, Mapping) else None
            source_ref = candidate.get("source_ref") if isinstance(candidate, Mapping) else None
            item: dict[str, Any] = {
                "anchor_id": anchor_id,
                "candidate_id": anchor.get("candidate_id"),
                "status": status,
                "source_kind": source_kind or "unknown",
                "source_ref": source_ref,
                "source": {"kind": source_kind or "unknown", "ref": source_ref},
                # These are deliberately snapshots, not conclusions.  In
                # particular, dynamic opening, price and reservation facts
                # remain unknown unless a trusted source explicitly supplied
                # a value in the restaurant run.
                "dynamic_status": (
                    candidate.get("dynamic_status") or "unknown"
                    if isinstance(candidate, Mapping) else "unknown"
                ),
                "price_status": (
                    candidate.get("price_status") or "unknown"
                    if isinstance(candidate, Mapping) else "unknown"
                ),
                "reservation_status": (
                    candidate.get("reservation_status") or "unknown"
                    if isinstance(candidate, Mapping) else "unknown"
                ),
                "route_calls": int(anchor.get("final_hotel_route_calls", 0) or 0),
            }
            if reason is not None:
                item["reason"] = reason
            item.update(extra)
            return item

        if ordinal >= 3:
            report.append(report_item("omitted", "restaurant_anchor_limit"))
            continue
        status = str(anchor.get("final_hotel_route_status") or "unknown")
        if status != "complete":
            report.append(report_item(
                "omitted",
                str(anchor.get("final_hotel_route_reason") or "final_hotel_route_unknown"),
            ))
            continue
        if (
            not isinstance(candidate, Mapping)
            or candidate.get("source_kind") != "knowledge"
            or candidate.get("resolution_status") != "resolved"
            or not candidate.get("source_ref")
            or not candidate.get("location")
        ):
            report.append(report_item("omitted", "restaurant_identity_invalid"))
            continue
        try:
            pointer = str(anchor.get("day_pointer") or "")
            index = int(pointer.strip("/").split("/")[-1])
            location = Location.model_validate(candidate["location"])
            name = str(candidate["display_name"]).strip()
            address = str(candidate.get("address") or "").strip()
            if not name or not 0 <= index < len(days):
                raise ValueError
            meal_type = str(anchor.get("meal_segment") or "unspecified")
            if meal_type not in {"lunch", "dinner", "unspecified"}:
                raise ValueError
            risk = list(anchor.get("risk") or [])
            description = "高德路线核查通过的餐厅锚点"
            if risk:
                description += "；" + "、".join(risk)
            unknown_facts = []
            if (candidate.get("dynamic_status") or "unknown") == "unknown":
                unknown_facts.append("营业状态未知")
            if (candidate.get("price_status") or "unknown") == "unknown":
                unknown_facts.append("价格未知")
            if (candidate.get("reservation_status") or "unknown") == "unknown":
                unknown_facts.append("预约信息未知")
            if unknown_facts:
                description += "；" + "、".join(unknown_facts)
            verified_meal = Meal(
                type=meal_type, name=name, address=address, location=location,
                description=description, estimated_cost=0,
            )
            # Replace an old free-form meal with the server-owned restaurant
            # object when identity and meal segment happen to match.  This
            # prevents an unverified planner meal from being mistaken for the
            # route-checked anchor while avoiding duplicate visible meals.
            meals = [
                meal for meal in days[index].meals
                if not (meal.name == name and meal.type == meal_type)
            ]
            days[index] = days[index].model_copy(update={
                "meals": [*meals, verified_meal],
            })
            report.append(report_item(
                "included", "final_hotel_route_complete",
                display_name=name,
                day_pointer=pointer,
                meal_segment=meal_type,
                route_source=anchor.get("final_hotel_route_source") or "amap:route",
                route_detour_seconds=anchor.get("final_hotel_route_detour_seconds"),
                route_calls=int(anchor.get("final_hotel_route_calls", 0) or 0),
            ))
        except (KeyError, TypeError, ValueError):
            report.append(report_item("omitted", "restaurant_identity_invalid"))
    return plan.model_copy(update={"days": days}), report


def apply_restaurant_options(
    plan: TripPlan, options: Any, *, breakfast_options: Any = ()
) -> tuple[TripPlan, list[dict[str, Any]]]:
    """Project lightweight meal choices into the final immutable plan.

    Options are deliberately not a scheduling hard gate.  Invalid pointers,
    unknown names or missing snapshots are skipped and reported, while the
    hotel and attraction token CAS remains unaffected.
    """

    days = list(plan.days)
    report: list[dict[str, Any]] = []
    existing = {
        (index, meal.type, meal.name)
        for index, day in enumerate(days)
        for meal in day.meals
    }
    for item in options or ():
        if not isinstance(item, Mapping):
            continue
        try:
            pointer = str(item.get("day_pointer") or "")
            index = int(pointer.strip("/").split("/")[-1])
            meal_type = str(item.get("meal_segment") or "")
            name = str(item.get("display_name") or "").strip()
            if meal_type not in {"lunch", "dinner"} or not name or not 0 <= index < len(days):
                raise ValueError
            key = (index, meal_type, name)
            if key in existing:
                continue
            verification_status = str(item.get("verification_status") or "unverified")
            address = str(item.get("address") or "").strip() or None
            location = None
            if verification_status == "exact_poi" and isinstance(item.get("location"), Mapping):
                location = Location.model_validate(item["location"])
            elif verification_status != "exact_poi":
                # A stale or guessed branch address/coordinate is not exact
                # identity evidence and must not enter the public Meal.
                address = None
            source_kind = str(item.get("source_kind") or "unknown")
            source_label = {
                "local_knowledge": "本地知识",
                "llm": "模型补充",
                "amap": "高德附近餐饮",
                "system_rule": "系统规则",
            }.get(source_kind, source_kind)
            cuisine = str(item.get("cuisine_type") or "本地特色")
            area = str(item.get("area_label") or "当天景点附近")
            risks = public_meal_risks(list(item.get("risks") or []))
            description = f"{cuisine} · {area} · 来源：{source_label}"
            if verification_status == "brand_area":
                description += "；品牌多分店，具体分店临行确认"
            elif verification_status != "exact_poi":
                description += "；具体门店临行确认"
            if risks:
                description += "；" + "、".join(str(risk) for risk in risks[:3])
            days[index] = days[index].model_copy(update={
                "meals": [
                    *days[index].meals,
                    Meal(
                        type=meal_type, name=name, address=address,
                        location=location, description=description,
                        estimated_cost=0,
                    ),
                ],
            })
            existing.add(key)
            report.append({
                "status": "included", "kind": "meal_option", "day_pointer": pointer,
                "meal_segment": meal_type, "display_name": name,
                "source_kind": source_kind, "source_ref": item.get("source_ref"),
                "verification_status": verification_status,
                "location_fit": dict(item.get("location_fit") or {}),
                "fallback_reused": bool(item.get("fallback_reused")),
                "previous_day_pointer": item.get("previous_day_pointer"),
                "reason": "meal_option_snapshot",
            })
        except (KeyError, TypeError, ValueError, ValidationError):
            report.append({
                "status": "omitted", "kind": "meal_option",
                "reason": "meal_option_invalid",
            })

    # Breakfast is generated only after the final hotel is known.  It is a
    # nearby category/area hint rather than an invented named restaurant.
    for item in breakfast_options or ():
        if not isinstance(item, Mapping):
            continue
        try:
            pointer = str(item.get("day_pointer") or "")
            index = int(pointer.strip("/").split("/")[-1])
            if not 0 <= index < len(days):
                raise ValueError
            name = str(item.get("display_name") or "酒店附近早餐").strip()
            key = (index, "breakfast", name)
            if key in existing:
                continue
            area = str(item.get("area_label") or "最终酒店附近")
            cuisine = str(item.get("cuisine_type") or "早餐")
            days[index] = days[index].model_copy(update={
                "meals": [
                    *days[index].meals,
                    Meal(
                        type="breakfast", name=name, address=None, location=None,
                        description=f"{cuisine} · {area}；具体门店和营业状态临行确认",
                        estimated_cost=0,
                    ),
                ],
            })
            existing.add(key)
            report.append({
                "status": "included", "kind": "breakfast_hint", "day_pointer": pointer,
                "meal_segment": "breakfast", "display_name": name,
                "source_kind": item.get("source_kind") or "unknown",
                "source_ref": item.get("source_ref"), "reason": "hotel_nearby_breakfast_hint",
            })
        except (KeyError, TypeError, ValueError, ValidationError):
            report.append({"status": "omitted", "kind": "breakfast_hint", "reason": "breakfast_option_invalid"})
    return plan.model_copy(update={"days": days}), report


class HotelAwareItineraryFinalizer:
    """One strict LLM call followed by deterministic validation."""

    SYSTEM_PROMPT = (
        "你只能重新分配给定日期并排列 opaque attraction_tokens。"
        "不得输出或改写景点事实、酒店事实或新增景点。"
        "每个 token 必须恰好出现一次；只返回 JSON。"
    )

    def __init__(self, llm: Any) -> None:
        self.llm = llm

    def finalize(
        self,
        plan: TripPlan,
        hotel_property: Mapping[str, Any] | Hotel,
        *,
        restaurant_anchors: Any = (),
        restaurant_options: Any = (),
        breakfast_options: Any = (),
        restaurant_anchor_rechecker: Callable[[TripPlan, Any], Any] | None = None,
    ) -> FinalizationResult:
        request = finalizer_input(
            plan, hotel_property, restaurant_anchors=restaurant_anchors,
            restaurant_options=restaurant_options,
        )
        try:
            raw = self.llm.invoke([
                {"role": "system", "content": self.SYSTEM_PROMPT},
                {"role": "user", "content": json.dumps(request, ensure_ascii=False, sort_keys=True)},
            ])
        except (HelloAgentsException, TimeoutError, ConnectionError) as exc:
            raise FinalizationProviderError(
                "finalization_provider_unavailable", "最终行程模型暂时不可用"
            ) from exc
        return validate_and_rebuild(
            plan, hotel_property, raw, restaurant_anchors=restaurant_anchors,
            restaurant_options=restaurant_options,
            breakfast_options=breakfast_options,
            restaurant_anchor_rechecker=restaurant_anchor_rechecker,
        )
