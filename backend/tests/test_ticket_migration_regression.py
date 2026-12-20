import json
from datetime import datetime, timezone

from app import db as db_module
from app.db import Database
from app.repositories.ticket_evidence_repository import TicketEvidenceRepository
from app.repositories.ticket_repository import TicketRepository


def _seed_v12(database: Database):
    with database.transaction() as c:
        plan = json.dumps({"city": "X", "start_date": "2026-01-01", "end_date": "2026-01-01", "days": [{"date": "2026-01-01", "attractions": [{"name": "Museum"}]}]})
        c.execute("INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) VALUES('t','v','now','now',1,'X','2026-01-01','2026-01-01',?)", (plan,))
        c.execute("INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) VALUES('v','t',1,1,'h','X','2026-01-01','2026-01-01',?,'now')", (plan,))
        c.execute("INSERT INTO jobs(id,target_kind,target_id,job_type,status,attempt_count,max_attempts,available_at,created_at,updated_at) VALUES('legacy-job','knowledge_item','item','knowledge_extract','queued',0,2,'now','now','now')")


def test_v12_jobs_survive_13_14_and_audit_evidence_normalizes(tmp_path):
    database = Database(tmp_path)
    original = db_module.LATEST_SCHEMA_VERSION
    db_module.LATEST_SCHEMA_VERSION = 12
    try:
        database.initialize()
        _seed_v12(database)
    finally:
        db_module.LATEST_SCHEMA_VERSION = original
    database.initialize()
    with database.connect() as c:
        assert tuple(c.execute("SELECT target_kind,job_type FROM jobs WHERE id='legacy-job'").fetchone()) == ("knowledge_item", "knowledge_extract")
        assert c.execute("PRAGMA user_version").fetchone()[0] == db_module.LATEST_SCHEMA_VERSION
        c.execute("INSERT INTO audit_runs(id,trip_id,trip_version_id,trip_version_no,plan_hash,status,idempotency_key_hash,request_hash,config_snapshot,created_at,updated_at) VALUES('a','t','v',1,'h','completed','ak','aq','{}','now','now')")
        c.execute("INSERT INTO audit_findings(id,audit_run_id,rule_code,target_kind,target_pointer,target_label,target_hash,status,severity,message,details_json,checked_at) VALUES('f','a','booking','attraction','/days/0/attractions/0','Museum','th','confirmed','info','ok','{}','now')")
        c.execute("INSERT INTO audit_booking_readiness(id,audit_run_id,finding_id,target_pointer,requirement_status,reservation_type,official_url,checked_at) VALUES('b','a','f','/days/0/attractions/0','required','timed_entry','https://official.example/book?secret=1','now')")
        c.execute("INSERT INTO audit_evidence(id,finding_id,source_kind,authority_level,source_ref,source_url,title,excerpt,fact_json,captured_at,content_hash,is_stale) VALUES('e','f','official_page','official','official-ref','https://official.example/page?secret=1','Official','Museum需预约','{}','now','hash',0)")
    repo = TicketRepository(database)
    run, _ = repo.create_run("t", idempotency_key="ticket-audit", audit_run_id="a", config={"max_external_calls": 60})
    bundle = TicketEvidenceRepository(database).collect(run_id=run["id"], target_pointer="/days/0/attractions/0", target_label="Museum")
    assert any(item["source_kind"] == "official" and item["authority"] == "official" for item in bundle.evidence)
    repo.save_item(run["id"], {"target_pointer": "/days/0/attractions/0", "target_label": "Museum", "target_hash": "target", "visit_date": "2026-01-01", "requirement": "unknown", "real_name_status": "unknown", "release_rule": {"kind": "unknown", "timezone": "Asia/Shanghai"}, "materials": [], "status": "unknown", "checked_at": "2026-01-01T00:00:00+08:00"}, evidence=list(bundle.evidence))
    with database.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM ticket_evidence").fetchone()[0] == len(bundle.evidence)
        assert c.execute("SELECT COUNT(*) FROM ticket_evidence WHERE source_kind='official' AND authority='official'").fetchone()[0] >= 1


def test_migration_13_failure_rolls_back_without_touching_v12(tmp_path):
    database = Database(tmp_path)
    original_migrations = db_module.MIGRATIONS; original_latest = db_module.LATEST_SCHEMA_VERSION
    try:
        db_module.MIGRATIONS = original_migrations[:12]
        db_module.LATEST_SCHEMA_VERSION = 12
        database.initialize()
        _seed_v12(database)
        db_module.MIGRATIONS = tuple(list(original_migrations[:12]) + [(13, "SELECT * FROM missing_ticket_migration;"), (14, original_migrations[13][1])])
        db_module.LATEST_SCHEMA_VERSION = 14
        try:
            database.initialize()
            raise AssertionError("migration should fail")
        except Exception:
            pass
        with database.connect() as c:
            assert c.execute("PRAGMA user_version").fetchone()[0] == 12
            assert c.execute("SELECT COUNT(*) FROM jobs WHERE id='legacy-job'").fetchone()[0] == 1
            assert c.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='ticket_runs'").fetchone()[0] == 0
    finally:
        db_module.MIGRATIONS = original_migrations; db_module.LATEST_SCHEMA_VERSION = original_latest


def test_migration_14_failure_rolls_back_without_touching_v13(tmp_path):
    database = Database(tmp_path)
    original_migrations = db_module.MIGRATIONS; original_latest = db_module.LATEST_SCHEMA_VERSION
    try:
        db_module.MIGRATIONS = original_migrations[:13]; db_module.LATEST_SCHEMA_VERSION = 13
        database.initialize(); _seed_v12(database)
        db_module.MIGRATIONS = tuple(list(original_migrations[:13]) + [(14, "SELECT * FROM missing_job_migration;")]); db_module.LATEST_SCHEMA_VERSION = 14
        try:
            database.initialize()
            raise AssertionError("migration should fail")
        except Exception:
            pass
        with database.connect() as c:
            assert c.execute("PRAGMA user_version").fetchone()[0] == 13
            assert c.execute("SELECT COUNT(*) FROM jobs WHERE id='legacy-job'").fetchone()[0] == 1
            assert c.execute("SELECT COUNT(*) FROM ticket_runs").fetchone()[0] == 0
    finally:
        db_module.MIGRATIONS = original_migrations; db_module.LATEST_SCHEMA_VERSION = original_latest
