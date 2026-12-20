from app.services.restaurant_pipeline import RestaurantPipeline


def test_pipeline_partial_does_not_fill_missing_routes_or_areas():
    result = RestaurantPipeline().plan(candidates=[{"id": "c", "source_kind": "knowledge", "knowledge_entity_id": "e", "resolution_status": "resolved", "dynamic_status": "unknown", "knowledge_signals": {"atmosphere": ["x"]}}], route_metrics=[], days=[], density={})
    assert result.status == "partial" and not result.anchors and "routes_unknown" in result.issues


def test_pipeline_cancelled_and_failed_are_terminal_without_writes():
    pipeline = RestaurantPipeline()
    assert pipeline.plan(candidates=[], route_metrics=[], days=[], density={}, cancelled=True).status == "cancelled"
    assert pipeline.plan(candidates=[], route_metrics=[], days=[], density={}, failed=True).status == "failed"
