import sqlite3

import pytest

from app.db import Database, DatabaseError


def test_empty_database_migrates_ticket_schema(tmp_path):
    db = Database(tmp_path)
    db.initialize()
    with db.connect() as connection:
        names = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"ticket_runs", "ticket_items", "ticket_evidence", "ticket_rule_candidates",
                "ticket_source_attempts", "ticket_review_issues", "ticket_user_evidence"} <= names
        assert connection.execute("PRAGMA user_version").fetchone()[0] >= 14
    db.initialize()


def _seed(db):
    with db.transaction() as c:
        c.execute("INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) VALUES('t','v','now','now',1,'X','2026-08-01','2026-08-01','{}')")
        c.execute("INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) VALUES('v','t',1,1,'h','X','2026-08-01','2026-08-01','{}','now')")
        c.execute("INSERT INTO ticket_runs(id,trip_id,trip_version_id,trip_version_no,plan_hash,config_snapshot,provider_budget_json,extractor_version,rules_version,status,idempotency_key_hash,request_hash,created_at,updated_at) VALUES('r','t','v',1,'h','{}','{}','x','x','queued','i','q','now','now')")
        c.execute("INSERT INTO ticket_items(id,run_id,target_pointer,target_label,target_hash,visit_date,requirement,real_name_status,release_rule_json,materials_json,status,checked_at,item_version) VALUES('i','r','/days/0/attractions/0','Museum','h','2026-08-01','unknown','unknown','{\"kind\":\"unknown\",\"timezone\":\"Asia/Shanghai\"}','[]','unknown','now',1)")


def test_ticket_facts_are_append_only(tmp_path):
    db = Database(tmp_path)
    db.initialize()
    _seed(db)
    with pytest.raises(DatabaseError):
        with db.transaction() as c:
            c.execute("UPDATE ticket_items SET target_label='changed' WHERE id='i'")


def test_ticket_constraints_reject_unknown_requirement_and_invalid_identity(tmp_path):
    db = Database(tmp_path)
    db.initialize()
    with pytest.raises(DatabaseError):
        with db.transaction() as c:
            c.execute("INSERT INTO ticket_runs(id,trip_id,trip_version_id,trip_version_no,plan_hash,config_snapshot,provider_budget_json,extractor_version,rules_version,status,idempotency_key_hash,request_hash,created_at,updated_at) VALUES('r','missing','missing',1,'h','{}','{}','x','x','bad','i','q','now','now')")
