import sqlite3

import pytest

from app.db import Database, LATEST_SCHEMA_VERSION


def test_empty_database_migrates_to_restaurant_schema(tmp_path):
    database = Database(tmp_path)
    database.initialize()
    assert LATEST_SCHEMA_VERSION >= 13
    with database.connect() as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] >= 13
        names = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"restaurant_runs", "restaurant_candidates", "restaurant_anchors", "restaurant_dining_areas"} <= names
        assert connection.execute("SELECT COUNT(*) FROM schema_migrations WHERE version IN (11,12)").fetchone()[0] == 0


def test_restaurant_immutability_and_limits(tmp_path):
    database = Database(tmp_path)
    database.initialize()
    with database.transaction() as c:
        c.execute("INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) VALUES ('t','v','now','now',1,'重庆','2026-08-01','2026-08-01','{}')")
        c.execute("INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) VALUES ('v','t',1,1,'h','重庆','2026-08-01','2026-08-01','{}','now')")
        c.execute("INSERT INTO restaurant_runs(id,trip_id,trip_version_id,trip_version_no,plan_hash,preferences_json,knowledge_snapshot_json,config_snapshot,provider_budget_json,rules_version,status,idempotency_key_hash,request_hash,created_at,updated_at) VALUES ('r','t','v',1,'h','{}','{}','{}','{}','v1','ready','i','q','now','now')")
        for i in range(3):
            c.execute("INSERT INTO restaurant_candidates(id,run_id,logical_key,display_name,normalized_name,city,source_kind,source_ref,resolution_status,knowledge_signals_json,dynamic_status,reservation_status,eligibility,reasons_json,created_at) VALUES (?,?,?,?,?,'重庆','knowledge','k','resolved','{}','unknown','unknown','eligible','[]','now')", (f'c{i}','r',f'k{i}',f'N{i}',f'n{i}'))
            c.execute("INSERT INTO restaurant_anchors(id,run_id,candidate_id,day_pointer,meal_segment,slot,detour_seconds,reason,risk_json,created_at) VALUES (?,?,?,?,? ,? ,1,'r','[]','now')", (f'a{i}','r',f'c{i}',f'd{i}','lunch',f'anchor_{i+1}'))
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("INSERT INTO restaurant_anchors(id,run_id,candidate_id,day_pointer,meal_segment,slot,detour_seconds,reason,risk_json,created_at) VALUES ('a4','r','c0','d4','lunch','unselected',1,'r','[]','now')")
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("UPDATE restaurant_candidates SET display_name='changed' WHERE id='c0'")


def test_restaurant_job_is_shared_and_idempotent(tmp_path):
    database = Database(tmp_path)
    database.initialize()
    from app.models.jobs import JobTargetKind, JobType
    from app.repositories.job_repository import JobRepository
    with database.transaction() as c:
        c.execute("INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) VALUES ('t','v','now','now',1,'重庆','2026-08-01','2026-08-01','{}')")
        c.execute("INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) VALUES ('v','t',1,1,'h','重庆','2026-08-01','2026-08-01','{}','now')")
        c.execute("INSERT INTO restaurant_runs(id,trip_id,trip_version_id,trip_version_no,plan_hash,preferences_json,knowledge_snapshot_json,config_snapshot,provider_budget_json,rules_version,status,idempotency_key_hash,request_hash,created_at,updated_at) VALUES ('r','t','v',1,'h','{}','{}','{}','{}','v1','queued','i','q','now','now')")
    repo = JobRepository(database)
    first = repo.enqueue(JobTargetKind.RESTAURANT_RUN, 'r', JobType.RESTAURANT_RESEARCH, max_attempts=2)
    second = repo.enqueue(JobTargetKind.RESTAURANT_RUN, 'r', JobType.RESTAURANT_RESEARCH, max_attempts=2)
    assert first[0] == second[0]
    assert second[1] is False
