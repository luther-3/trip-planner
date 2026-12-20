import json

import pytest

from app.models.schemas import Attraction, DayPlan, Location, TripPlan
from app.services.hotel_itinerary_finalizer import (
    FinalizationError,
    HotelAwareItineraryFinalizer,
    build_attraction_tokens,
    finalizer_input,
    validate_and_rebuild,
)


def _plan() -> TripPlan:
    first = Attraction(name="甲", address="重庆", location=Location(longitude=106.5, latitude=29.5), visit_duration=60, description="a")
    second = Attraction(name="乙", address="重庆", location=Location(longitude=106.6, latitude=29.6), visit_duration=90, description="b")
    return TripPlan(
        city="重庆", start_date="2026-09-01", end_date="2026-09-02",
        days=[
            DayPlan(date="2026-09-01", day_index=0, description="第一天", transportation="公共交通", accommodation="酒店", attractions=[first]),
            DayPlan(date="2026-09-02", day_index=1, description="第二天", transportation="公共交通", accommodation="酒店", attractions=[second]),
        ], overall_suggestions="原建议",
    )


HOTEL = {"name": "服务端酒店", "address": "重庆市渝中区 1 号", "longitude": 106.55, "latitude": 29.55}


def _output(plan: TripPlan, *, days=None) -> dict:
    tokens = list(build_attraction_tokens(plan))
    return {
        "days": days or [
            {"date": plan.days[0].date, "attraction_tokens": [tokens[0]], "explanation": "保留第一天"},
            {"date": plan.days[1].date, "attraction_tokens": [tokens[1]], "explanation": "保留第二天"},
        ],
        "change_summary": "仅调整顺序",
        "hotel_return_explanation": "每天从酒店出发并返回同一酒店",
    }


def test_tokens_are_opaque_stable_and_input_contains_no_attraction_facts():
    plan = _plan()
    first = build_attraction_tokens(plan)
    second = build_attraction_tokens(plan)
    assert first.keys() == second.keys()
    assert all(token.startswith("at_") and "甲" not in token and "乙" not in token for token in first)
    request = finalizer_input(plan, HOTEL)
    assert request["days"][0]["attraction_tokens"] == list(first)[:1]
    assert "甲" not in json.dumps(request["days"], ensure_ascii=False)
    assert request["attraction_facts"][0]["name"] == "甲"


def test_token_generation_handles_same_value_and_same_object_repeated():
    plan = _plan()
    shared = plan.days[0].attractions[0]
    plan.days[0].attractions.append(shared)
    plan.days[1].attractions.append(Attraction.model_validate(shared.model_dump()))
    tokens = build_attraction_tokens(plan)
    assert len(tokens) == 4
    assert len(set(tokens)) == 4
    assert list(finalizer_input(plan, HOTEL)["days"][0]["attraction_tokens"])[:2][0] != list(finalizer_input(plan, HOTEL)["days"][0]["attraction_tokens"])[:2][1]


def test_valid_output_reuses_original_attraction_instances_and_server_hotel():
    plan = _plan()
    result = validate_and_rebuild(plan, HOTEL, _output(plan))
    assert result.plan.days[0].attractions[0] is plan.days[0].attractions[0]
    assert result.plan.days[1].attractions[0] is plan.days[1].attractions[0]
    assert [day.hotel.name for day in result.plan.days] == ["服务端酒店", "服务端酒店"]
    assert [day.hotel.address for day in result.plan.days] == [HOTEL["address"]] * 2
    assert validate_and_rebuild(plan, {"name": "无地址酒店", "longitude": 106.55, "latitude": 29.55}, _output(plan)).plan.days[0].hotel.address == ""


def test_finalizer_includes_only_provider_rechecked_restaurant_anchor():
    plan = _plan()
    anchor = {
        "id": "restaurant-anchor",
        "candidate_id": "restaurant-candidate",
        "day_pointer": "/days/0",
        "meal_segment": "lunch",
        "risk": ["dynamic_status_unknown"],
        "final_hotel_route_status": "complete",
        "candidate": {
            "display_name": "可信餐厅",
            "source_kind": "knowledge",
            "source_ref": "knowledge:restaurant",
            "address": "餐厅地址",
            "location": {"longitude": 106.51, "latitude": 29.51},
            "resolution_status": "resolved",
        },
    }
    result = validate_and_rebuild(plan, HOTEL, _output(plan), restaurant_anchors=[anchor])
    assert result.plan.days[0].meals[0].name == "可信餐厅"
    assert result.plan.days[0].meals[0].location.longitude == 106.51
    assert result.restaurant_report[0]["status"] == "included"


def test_finalizer_keeps_failed_restaurant_route_as_explicit_omission():
    plan = _plan()
    anchor = {
        "id": "restaurant-anchor",
        "day_pointer": "/days/0",
        "meal_segment": "lunch",
        "final_hotel_route_status": "unknown",
        "final_hotel_route_reason": "final_hotel_route_unavailable",
        "candidate": {
            "display_name": "待核查餐厅",
            "source_kind": "knowledge",
            "source_ref": "knowledge:restaurant",
            "location": {"longitude": 106.51, "latitude": 29.51},
            "resolution_status": "resolved",
        },
    }
    result = validate_and_rebuild(plan, HOTEL, _output(plan), restaurant_anchors=[anchor])
    assert result.plan.days[0].meals == []
    assert result.restaurant_report[0]["reason"] == "final_hotel_route_unavailable"


def test_meal_options_follow_final_attractions_and_nonexact_places_lose_old_location():
    plan = _plan()
    tokens = list(build_attraction_tokens(plan))
    swapped_output = _output(plan, days=[
        {"date": plan.days[0].date, "attraction_tokens": [tokens[1]], "explanation": "交换后第一天"},
        {"date": plan.days[1].date, "attraction_tokens": [tokens[0]], "explanation": "交换后第二天"},
    ])
    old_point = plan.days[0].attractions[0].location.model_dump(mode="json")
    new_point = plan.days[1].attractions[0].location.model_dump(mode="json")
    options = [
        {
            "day_pointer": "/days/0", "meal_segment": "lunch", "display_name": "旧景点旁餐厅",
            "cuisine_type": "小面", "area_label": "旧景点商圈", "source_kind": "local_knowledge",
            "source_ref": "knowledge:old", "verification_status": "exact_poi",
            "amap_poi_id": "poi-old", "address": "旧地址", "location": old_point,
            "location_fit": {"status": "near", "meters": 0, "explanation": "旧景点附近"},
            "risks": [],
        },
        {
            "day_pointer": "/days/0", "meal_segment": "dinner", "display_name": "新景点旁餐厅",
            "cuisine_type": "火锅", "area_label": "旧景点商圈", "source_kind": "local_knowledge",
            "source_ref": "knowledge:new", "verification_status": "exact_poi",
            "amap_poi_id": "poi-new", "address": "新地址", "location": new_point,
            "location_fit": {"status": "possible", "meters": 1000, "explanation": "旧路线"},
            "risks": [],
        },
        {
            "day_pointer": "/days/0", "meal_segment": "lunch", "display_name": "多分店品牌",
            "cuisine_type": "串串", "area_label": "旧景点商圈", "source_kind": "local_knowledge",
            "source_ref": "knowledge:brand", "verification_status": "brand_area",
            "amap_poi_id": "guessed-branch", "address": "旧分店地址", "location": new_point,
            "risks": [],
        },
    ]

    result = validate_and_rebuild(
        plan,
        {"name": "最终酒店", "address": "酒店", "longitude": 106.3, "latitude": 29.7},
        swapped_output,
        restaurant_options=options,
    )

    meal_day = {
        meal.name: (day_index, meal)
        for day_index, day in enumerate(result.plan.days)
        for meal in day.meals
    }
    assert meal_day["新景点旁餐厅"][0] == 0
    assert meal_day["旧景点旁餐厅"][0] == 1
    for name, expected_basis in (("新景点旁餐厅", "straight_line_to_meal_anchor"),
                                 ("旧景点旁餐厅", "straight_line_to_meal_anchor")):
        report = next(item for item in result.restaurant_report if item.get("display_name") == name)
        assert report["location_fit"]["basis"] == expected_basis
        assert report["location_fit"]["meters"] == 0
        assert report["previous_day_pointer"] == "/days/0"
        assert "旧景点商圈" not in meal_day[name][1].description
    brand_meals = [meal for day in result.plan.days for meal in day.meals if meal.name == "多分店品牌"]
    assert brand_meals
    assert all(meal.address is None and meal.location is None for meal in brand_meals)
    assert all("旧景点商圈" not in meal.description for meal in brand_meals)
    assert all("区域待确认" in meal.description for meal in brand_meals)


@pytest.mark.parametrize("source_segment", ["breakfast", "snack", "invalid", ""])
def test_reallocation_never_promotes_breakfast_or_invalid_source_segment(source_segment):
    plan = _plan()
    result = validate_and_rebuild(
        plan, HOTEL, _output(plan),
        restaurant_options=[{
            "day_pointer": "/days/0", "meal_segment": source_segment,
            "display_name": "不可升级为正餐的条目", "source_kind": "local_knowledge",
            "verification_status": "exact_poi", "amap_poi_id": "exact-poi",
            "location": plan.days[0].attractions[0].location.model_dump(mode="json"),
        }],
    )

    assert not any(
        meal.name == "不可升级为正餐的条目"
        for day in result.plan.days for meal in day.meals
    )
    assert not any(item.get("kind") == "meal_option" for item in result.restaurant_report)


def test_anchor_rechecker_runs_after_final_mapping_without_changing_user_slot():
    plan = _plan()
    tokens = list(build_attraction_tokens(plan))
    output = _output(plan, days=[
        {"date": plan.days[0].date, "attraction_tokens": [tokens[1]], "explanation": "交换后第一天"},
        {"date": plan.days[1].date, "attraction_tokens": [tokens[0]], "explanation": "交换后第二天"},
    ])
    anchor = {
        "id": "anchor", "day_pointer": "/days/0", "meal_segment": "lunch",
        "candidate": {
            "display_name": "最终核查餐厅", "source_kind": "knowledge",
            "source_ref": "knowledge:restaurant", "resolution_status": "resolved",
            "location": {"longitude": 106.51, "latitude": 29.51},
        },
    }
    calls = []

    def recheck(final_plan, anchors):
        calls.append((final_plan, anchors))
        assert final_plan.days[0].attractions[0] is plan.days[1].attractions[0]
        assert anchors[0]["day_pointer"] == "/days/0"
        assert anchors[0]["meal_segment"] == "lunch"
        return [{**anchors[0], "final_hotel_route_status": "complete"}]

    result = validate_and_rebuild(
        plan, HOTEL, output, restaurant_anchors=[anchor],
        restaurant_anchor_rechecker=recheck,
    )

    assert len(calls) == 1
    assert result.plan.days[0].meals[0].name == "最终核查餐厅"
    anchor_report = next(item for item in result.restaurant_report if item.get("anchor_id") == "anchor")
    assert anchor_report["day_pointer"] == "/days/0"
    assert anchor_report["meal_segment"] == "lunch"


@pytest.mark.parametrize("mutation,code", [
    (lambda value: "not-json", "finalization_invalid_json"),
    (lambda value: {**value, "days": value["days"][:1]}, "finalization_dates_invalid"),
    (lambda value: {**value, "days": [{**value["days"][0], "attraction_tokens": ["at_unknown"]}, value["days"][1]]}, "finalization_tokens_invalid"),
    (lambda value: {**value, "days": [{**value["days"][0], "attraction_tokens": value["days"][0]["attraction_tokens"] + value["days"][0]["attraction_tokens"]}, value["days"][1]]}, "finalization_tokens_invalid"),
    (lambda value: {**value, "days": [{**value["days"][0], "attraction_tokens": []}, value["days"][1]]}, "finalization_tokens_invalid"),
    (lambda value: {**value, "days": [{**value["days"][0], "date": "2026-09-03"}, value["days"][1]]}, "finalization_dates_invalid"),
])
def test_invalid_model_output_is_non_retryable_and_never_rebuilt(mutation, code):
    plan = _plan()
    with pytest.raises(FinalizationError) as error:
        validate_and_rebuild(plan, HOTEL, mutation(_output(plan)))
    assert error.value.code == code
    assert error.value.retryable is False


def test_hotel_identity_is_server_owned_and_invalid_facts_fail():
    plan = _plan()
    with pytest.raises(FinalizationError) as error:
        validate_and_rebuild(plan, {"name": "", "address": "伪造", "longitude": 1, "latitude": 2}, _output(plan))
    assert error.value.code == "finalization_hotel_invalid"


def test_finalizer_makes_exactly_one_strict_call():
    plan = _plan()
    class FakeLLM:
        def __init__(self): self.calls = []
        def invoke(self, messages):
            self.calls.append(messages)
            return json.dumps(_output(plan), ensure_ascii=False)
    llm = FakeLLM()
    result = HotelAwareItineraryFinalizer(llm).finalize(plan, HOTEL)
    assert len(llm.calls) == 1
    assert result.plan.days[0].hotel.name == "服务端酒店"


def test_known_provider_failure_is_retryable_and_sanitized():
    from hello_agents import HelloAgentsException

    class FailingLLM:
        def invoke(self, messages):
            raise HelloAgentsException("provider secret should not escape")

    with pytest.raises(Exception) as error:
        HotelAwareItineraryFinalizer(FailingLLM()).finalize(_plan(), HOTEL)
    assert error.value.code == "finalization_provider_unavailable"
    assert error.value.retryable is True
    assert str(error.value) == "最终行程模型暂时不可用"
