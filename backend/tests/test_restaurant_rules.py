from app.services.restaurant_rules import derive_flexible_areas, select_anchors


def candidate(cid, day, **extra):
    return {"id": cid, "source_kind": "knowledge", "knowledge_entity_id": cid, "resolution_status": "resolved", "dynamic_status": "unknown", "reservation_status": "unknown", "knowledge_signals": {"atmosphere": ["quiet"]}, **extra}


def test_rules_cap_three_and_one_per_day_and_skip_planner_only():
    candidates = [candidate("c1", "d1"), candidate("c2", "d1"), candidate("c3", "d2"), candidate("c4", "d3"), {"id": "p", "source_kind": "planner_meal", "resolution_status": "resolved", "knowledge_signals": {}}]
    routes = [{"candidate_id": c["id"], "day_pointer": d, "meal_segment": "lunch", "status": "complete", "detour_seconds": i} for i, (c, d) in enumerate([(candidates[0], "d1"), (candidates[1], "d1"), (candidates[2], "d2"), (candidates[3], "d3")])]
    selected = select_anchors(candidates, routes)
    assert [item.candidate_id for item in selected] == ["c1", "c3", "c4"]


def test_unknown_is_risk_and_area_never_becomes_reservation():
    selected = select_anchors([candidate("c", "d")], [{"candidate_id": "c", "day_pointer": "d", "meal_segment": "dinner", "status": "complete", "detour_seconds": 2}])
    assert "dynamic_status_unknown" in selected[0].risks
    areas = derive_flexible_areas([{"day_pointer": "d", "midday_center": {"lng": 1}}], {("d", "midday"): {"nearby_poi_count": 3}})
    assert areas[0]["nearby_poi_count"] == 3 and "reservation" not in str(areas[0])


def test_preferred_tags_and_nearby_centers_are_applied_deterministically():
    items = [candidate("plain", "d", knowledge_signals={"taste": ["spicy"]}), candidate("preferred", "d", knowledge_signals={"taste": ["mild"]})]
    routes = [{"candidate_id": item["id"], "day_pointer": "d", "meal_segment": "lunch", "status": "complete", "detour_seconds": 20} for item in items]
    assert select_anchors(items, routes, preferences={"preferred_tags": ["mild"]})[0].candidate_id == "preferred"
    areas = derive_flexible_areas([{"day_pointer": "d", "midday_center": {"longitude": 106, "latitude": 29}, "evening_center": {"longitude": 106.0001, "latitude": 29.0001}}], {("d", "midday"): {"nearby_poi_count": 3}, ("d", "evening"): {"nearby_poi_count": 4}})
    assert len(areas) == 1 and areas[0]["kind"] == "fallback"
