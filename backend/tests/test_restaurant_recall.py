import json

from app.db import Database
from app.repositories.effective_knowledge_repository import EffectiveKnowledgeRepository
from app.repositories.restaurant_repository import RestaurantRepository


def _claim(db, *, entity_id, name, city, predicate, status="published", item_id=None):
    item_id = item_id or f"item-{entity_id}-{predicate}"
    with db.transaction() as c:
        c.execute("INSERT INTO knowledge_items(id,input_type,content_hash,status,created_at,updated_at) VALUES (?,?,?,?,?,?)", (item_id, "text", item_id, "published", "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"))
        c.execute("INSERT OR IGNORE INTO knowledge_entities(id,entity_type,canonical_name,normalized_name,city,status,created_at,updated_at) VALUES (?,?,?,?,?,'active',?,?)", (entity_id, "restaurant", name, name.casefold(), city, "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"))
        c.execute("INSERT INTO knowledge_artifacts(id,item_id,kind,content_text,provider,model_id,prompt_version,input_hash,version,created_at) VALUES (?,?, 'normalized_text', ?, 'local','none','v1',?,1,?)", (f"artifact-{item_id}", item_id, "signal", item_id, "2026-01-01T00:00:00+00:00"))
        c.execute("INSERT INTO knowledge_claims(id,entity_id,item_id,artifact_id,predicate,value_json,evidence_text,evidence_start,evidence_end,fact_type,policy_status,machine_version,created_at) VALUES (?,?,?,?,?,?,'signal',0,6,'soft',?,1,?)", (f"claim-{item_id}", entity_id, item_id, f"artifact-{item_id}", predicate, json.dumps("value"), status, "2026-01-01T00:00:00+00:00"))


def test_city_listing_groups_claims_and_excludes_fact_only_entity(tmp_path):
    db = Database(tmp_path); db.initialize()
    _claim(db, entity_id="e1", name="Good Place", city="Chongqing", predicate="atmosphere")
    _claim(db, entity_id="e1", name="Good Place", city="Chongqing", predicate="recommended_dish")
    _claim(db, entity_id="e2", name="Hours Only", city="Chongqing", predicate="business_hours")
    _claim(db, entity_id="e3", name="Other City", city="Beijing", predicate="atmosphere")
    result = EffectiveKnowledgeRepository(db).list_effective_restaurants(city="Chongqing")
    assert [item.name for item in result] == ["Good Place"]
    assert result[0].source_count == 2
    assert set(result[0].signals) == {"atmosphere", "recommended_dish"}


def test_planner_meal_is_low_trust_and_not_anchor_signal(tmp_path):
    db = Database(tmp_path); db.initialize()
    result = RestaurantRepository(db).recall(city="Chongqing", planner_meals=[{"name": "Planner Place", "pointer": "/days/0/meals/0"}])
    assert len(result) == 1 and result[0]["source_kind"] == "planner_meal"
    assert result[0]["signals"] == {}


def test_light_recall_includes_accepted_location_clues_without_reviving_rejections(tmp_path):
    db = Database(tmp_path); db.initialize()
    _claim(db, entity_id="recommended", name="推荐店", city="Chongqing", predicate="taste")
    _claim(db, entity_id="location", name="位置店", city="Chongqing", predicate="location_description")
    _claim(db, entity_id="transport", name="交通店", city="Chongqing", predicate="transport_suggestion", status="review_required")
    _claim(db, entity_id="rejected", name="拒绝店", city="Chongqing", predicate="location_description", status="review_required")
    _claim(db, entity_id="hours", name="营业店", city="Chongqing", predicate="business_hours")
    _claim(db, entity_id="other", name="外地店", city="Beijing", predicate="location_description")
    with db.transaction() as connection:
        connection.execute(
            "INSERT INTO knowledge_decisions(id,claim_id,decision,actor,created_at) VALUES('accept-transport','claim-item-transport-transport_suggestion','accept','local','2026-01-02')"
        )
        connection.execute(
            "INSERT INTO knowledge_decisions(id,claim_id,decision,actor,created_at) VALUES('reject-location','claim-item-rejected-location_description','reject','local','2026-01-02')"
        )

    effective = EffectiveKnowledgeRepository(db)
    assert {item.name for item in effective.list_effective_restaurants(city="Chongqing")} == {"推荐店"}
    names = {item.name for item in effective.list_effective_restaurants(city="Chongqing", include_location_only=True)}
    assert names == {"推荐店", "位置店", "交通店"}
    assert {item.name for item in RestaurantRepository(db).recall(city="Chongqing")} == {"推荐店"}
    assert {item.name for item in RestaurantRepository(db).recall(city="Chongqing", include_location_only=True)} == names
