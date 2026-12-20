import json

from app.adapters.readiness.restaurant import RestaurantReadinessProducer
from app.db import Database
from app.repositories.restaurant_repository import RestaurantRepository
from app.repositories.restaurant_repository import RestaurantConflictError


def seed(db, reservation="unknown", dynamic="unknown"):
    with db.transaction() as c:
        c.execute("INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) VALUES('t','v','now','now',1,'Chongqing','2026-09-10','2026-09-10',?)", (json.dumps({"days": [{"date": "2026-09-10", "attractions": []}]}),))
        c.execute("INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) VALUES('v','t',1,1,'h','Chongqing','2026-09-10','2026-09-10',?,'now')", (json.dumps({"days": [{"date": "2026-09-10", "attractions": []}]}),))
        c.execute("INSERT INTO restaurant_runs(id,trip_id,trip_version_id,trip_version_no,plan_hash,preferences_json,knowledge_snapshot_json,config_snapshot,provider_budget_json,rules_version,status,idempotency_key_hash,request_hash,created_at,updated_at) VALUES('rr','t','v',1,'h','{}','{}','{}','{}','v1','ready','i','q','now','now')")
        c.execute("INSERT INTO restaurant_candidates(id,run_id,logical_key,display_name,normalized_name,city,source_kind,source_ref,property_id,resolution_status,knowledge_signals_json,dynamic_status,reservation_status,eligibility,reasons_json,created_at) VALUES('c','rr','k','Place','place','Chongqing','knowledge','k','poi','resolved','{\"atmosphere\":[\"quiet\"]}',?,?, 'eligible','[]','now')", (dynamic, reservation))
        c.execute("INSERT INTO restaurant_anchors(id,run_id,candidate_id,day_pointer,meal_segment,slot,detour_seconds,reason,risk_json,created_at) VALUES('a','rr','c','0','dinner','anchor_1',10,'reason','[]','now')")


def test_unknown_and_required_readiness_actions_are_distinct(tmp_path):
    db = Database(tmp_path); db.initialize(); seed(db)
    with db.connect() as c:
        actions, _ = RestaurantReadinessProducer().produce(c, {"trip_id": "t", "trip_version_id": "v"})
    assert len(actions) == 1 and actions[0]["action_type"] == "requirement_check" and actions[0]["severity"] == "important"
    db2 = Database(tmp_path / "required"); db2.initialize(); seed(db2, reservation="required", dynamic="confirmed_open")
    with db2.transaction() as c: c.execute("INSERT INTO restaurant_candidate_evidence(id,candidate_id,predicate,value_json,evidence_snapshot_json,created_at) VALUES('e','c','reservation_info','{}','{\"authority\":\"official\"}','now')")
    with db2.connect() as c: actions, _ = RestaurantReadinessProducer().produce(c, {"trip_id": "t", "trip_version_id": "v"})
    assert actions[0]["action_type"] == "reservation" and actions[0]["severity"] == "blocking"


def test_dismissed_anchor_produces_no_action_and_event_is_idempotent(tmp_path):
    db = Database(tmp_path); db.initialize(); seed(db)
    repo = RestaurantRepository(db)
    assert repo.append_choice_event("a", event_type="dismiss", idempotency_key="x")
    assert not repo.append_choice_event("a", event_type="dismiss", idempotency_key="x")
    with db.connect() as c: actions, _ = RestaurantReadinessProducer().produce(c, {"trip_id": "t", "trip_version_id": "v"})
    assert actions == []


def test_run_creation_validates_current_version_and_idempotency_request(tmp_path):
    db = Database(tmp_path); db.initialize()
    with db.transaction() as c:
        c.execute("INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) VALUES('t','v','now','now',1,'Chongqing','2026-09-10','2026-09-10','{}')")
        c.execute("INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) VALUES('v','t',1,1,'hash','Chongqing','2026-09-10','2026-09-10','{}','now')")
    repo = RestaurantRepository(db)
    repo.create_run(trip_id="t", trip_version_id="v", trip_version_no=1, plan_hash="hash", idempotency_key="same")
    try:
        repo.create_run(trip_id="t", trip_version_id="v", trip_version_no=1, plan_hash="hash", preferences={"party_size": 2}, idempotency_key="same")
        assert False
    except RestaurantConflictError as exc:
        assert str(exc) == "idempotency_conflict"
    try:
        repo.create_run(trip_id="t", trip_version_id="v", trip_version_no=1, plan_hash="wrong", idempotency_key="new")
        assert False
    except RestaurantConflictError as exc:
        assert str(exc) == "version_conflict"
