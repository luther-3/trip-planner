import json

from app.adapters.readiness.ticket import TicketReadinessProducer
from app.db import Database


def test_ticket_readiness_maps_confirmed_and_unknown_without_fake_official_dates(tmp_path):
    db = Database(tmp_path); db.initialize()
    with db.transaction() as c:
        c.execute("INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) VALUES('t','v','now','now',1,'北京','2026-08-01','2026-08-01','{}')")
        c.execute("INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) VALUES('v','t',1,1,'h','北京','2026-08-01','2026-08-01','{}','now')")
        c.execute("INSERT INTO ticket_runs(id,trip_id,trip_version_id,trip_version_no,plan_hash,config_snapshot,provider_budget_json,extractor_version,rules_version,status,idempotency_key_hash,request_hash,created_at,updated_at) VALUES('tr','t','v',1,'h','{}','{}','x','x','ready','i','q','now','now')")
        c.execute("INSERT INTO ticket_items(id,run_id,target_pointer,target_label,target_hash,visit_date,requirement,real_name_status,release_rule_json,official_open_at,official_deadline,suggested_check_at,official_url,materials_json,status,checked_at,item_version) VALUES('i','tr','/days/0/attractions/0','故宫','th','2026-08-01','paid_ticket','required','{\"kind\":\"unknown\",\"timezone\":\"Asia/Shanghai\"}',NULL,NULL,'2026-07-25T00:00:00+08:00',NULL,'[\"身份证件\"]','unknown','2026-07-01T00:00:00+08:00',1)")
    run = {"trip_id": "t", "trip_version_id": "v", "plan_hash": "h"}
    proposals, issues = TicketReadinessProducer().produce(db.connect(), run)
    assert not issues
    assert {item["action_type"] for item in proposals} == {"identity_prepare", "requirement_check"}
    assert all(item["official_open_at"] is None and item["official_deadline"] is None for item in proposals)


def test_ticket_readiness_uses_only_latest_item_version(tmp_path):
    db = Database(tmp_path); db.initialize()
    with db.transaction() as c:
        c.execute("INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) VALUES('t','v','now','now',1,'北京','2026-08-01','2026-08-01','{}')")
        c.execute("INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) VALUES('v','t',1,1,'h','北京','2026-08-01','2026-08-01','{}','now')")
        c.execute("INSERT INTO ticket_runs(id,trip_id,trip_version_id,trip_version_no,plan_hash,config_snapshot,provider_budget_json,extractor_version,rules_version,status,idempotency_key_hash,request_hash,created_at,updated_at) VALUES('tr','t','v',1,'h','{}','{}','x','x','ready','i','q','now','now')")
        base = "'tr','/days/0/attractions/0','故宫','hash','2026-08-01','unknown','unknown','{\"kind\":\"unknown\",\"timezone\":\"Asia/Shanghai\"}',NULL,NULL,'2026-07-25T00:00:00+08:00',NULL,'[]'"
        c.execute(f"INSERT INTO ticket_items(id,run_id,target_pointer,target_label,target_hash,visit_date,requirement,real_name_status,release_rule_json,official_open_at,official_deadline,suggested_check_at,official_url,materials_json,status,checked_at,item_version) VALUES('old',{base},'unknown','2026-01-01T00:00:00+08:00',1)")
        new_base = base.replace("'unknown','unknown'", "'paid_ticket','unknown'").replace('{\"kind\":\"unknown\",\"timezone\":\"Asia/Shanghai\"}', '{\"kind\":\"none\",\"timezone\":\"Asia/Shanghai\"}').replace("NULL,'[]'", "'https://official.example/book','[]'")
        c.execute(f"INSERT INTO ticket_items(id,run_id,target_pointer,target_label,target_hash,visit_date,requirement,real_name_status,release_rule_json,official_open_at,official_deadline,suggested_check_at,official_url,materials_json,status,checked_at,item_version) VALUES('new',{new_base},'confirmed','2026-01-01T00:00:00+08:00',2)")
    proposals, _ = TicketReadinessProducer().produce(db.connect(), {"trip_id": "t", "trip_version_id": "v", "plan_hash": "h"})
    assert len(proposals) == 1 and proposals[0]["action_type"] == "ticket_purchase"
