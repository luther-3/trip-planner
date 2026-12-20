import json

from app.adapters.readiness.audit import AuditReadinessProducer
from app.db import Database


def test_producer_only_turns_confirmed_official_evidence_into_reservation(tmp_path):
    db = Database(tmp_path); db.initialize()
    plan = {"city": "X", "start_date": "2026-08-01", "end_date": "2026-08-01", "travel_days": 1, "transportation": "公共交通", "accommodation": "", "preferences": [], "free_text_input": "", "days": [{"date": "2026-08-01", "day_index": 0, "description": "", "transportation": "", "accommodation": "", "attractions": [{"name": "Museum", "address": "", "location": {"longitude": 1, "latitude": 1}, "visit_duration": 60, "description": "", "ticket_price": 0}], "meals": []}], "weather": []}
    with db.transaction() as c:
        c.execute("INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) VALUES('t','v','now','now',1,'X','2026-08-01','2026-08-01',?)", (json.dumps(plan),))
        c.execute("INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) VALUES('v','t',1,1,'h','X','2026-08-01','2026-08-01',?,'now')", (json.dumps(plan),))
        c.execute("INSERT INTO audit_runs(id,trip_id,trip_version_id,trip_version_no,plan_hash,status,idempotency_key_hash,request_hash,config_snapshot,created_at,updated_at) VALUES('a','t','v',1,'h','completed','k','q','{}','now','now')")
        c.execute("INSERT INTO audit_findings(id,audit_run_id,rule_code,target_kind,target_pointer,target_label,target_hash,status,severity,message,details_json,checked_at) VALUES('f','a','r','attraction','/days/0/attractions/0','Museum','th','confirmed','blocking','ok','{}','now')")
        c.execute("INSERT INTO audit_evidence(id,finding_id,source_kind,authority_level,source_ref,source_url,title,excerpt,fact_json,captured_at,content_hash,is_stale) VALUES('e','f','official_page','official','ref','https://example.com/book','Official','confirmed',?,'now','eh',0)", (json.dumps({"official_deadline": "2026-07-30T00:00:00+00:00"}),))
        c.execute("INSERT INTO audit_booking_readiness(id,audit_run_id,finding_id,target_pointer,requirement_status,reservation_type,official_url,checked_at) VALUES('b','a','f','/days/0/attractions/0','required','timed_entry','https://example.com/book','now')")
        run = {"id": "r", "trip_version_id": "v", "source_audit_run_id": "a"}
        proposals, issues = AuditReadinessProducer().produce(c, run)
    assert not issues and len(proposals) == 1
    assert proposals[0]["action_type"] == "reservation"
    assert proposals[0]["severity"] == "blocking"
    assert proposals[0]["official_deadline"] == "2026-07-30T00:00:00+00:00"


def test_unknown_requirement_is_important_not_reservation(tmp_path):
    db = Database(tmp_path); db.initialize()
    with db.transaction() as c:
        c.execute("INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) VALUES('t','v','now','now',1,'X','2026-08-01','2026-08-01','{}')")
        c.execute("INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) VALUES('v','t',1,1,'h','X','2026-08-01','2026-08-01','{\"days\": [{\"date\": \"2026-08-01\", \"attractions\": [{\"name\": \"M\"}]}]}','now')")
        c.execute("INSERT INTO audit_runs(id,trip_id,trip_version_id,trip_version_no,plan_hash,status,idempotency_key_hash,request_hash,config_snapshot,created_at,updated_at) VALUES('a','t','v',1,'h','partial','k','q','{}','now','now')")
        c.execute("INSERT INTO audit_booking_readiness(id,audit_run_id,target_pointer,requirement_status,reservation_type,checked_at) VALUES('b','a','/days/0/attractions/0','unknown','unknown','now')")
        proposals, _ = AuditReadinessProducer().produce(c, {"id": "r", "trip_version_id": "v", "source_audit_run_id": "a"})
    assert proposals[0]["action_type"] == "requirement_check"
    assert proposals[0]["severity"] == "important"
