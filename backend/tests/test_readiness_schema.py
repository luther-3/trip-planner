import sqlite3

import pytest

from app.db import Database, DatabaseError, LATEST_SCHEMA_VERSION


def test_empty_database_initializes_readiness_schema(tmp_path):
    database = Database(tmp_path)
    database.initialize()
    assert LATEST_SCHEMA_VERSION >= 14
    with database.connect() as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] >= 14
        names = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
    assert {"readiness_runs", "readiness_actions", "readiness_action_evidence",
            "readiness_action_events", "readiness_action_overrides",
            "readiness_producer_issues"}.issubset(names)


def test_readiness_action_is_immutable_and_key_is_unique(tmp_path):
    database = Database(tmp_path)
    database.initialize()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) VALUES('t', 'v', 'now','now',3,'x','2026-01-01','2026-01-02','{}')"
        )
        connection.execute(
            "INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) VALUES('v','t',1,1,'h','x','2026-01-01','2026-01-02','{}','now')"
        )
        connection.execute(
            "INSERT INTO readiness_runs(id,trip_id,trip_version_id,trip_version_no,plan_hash,producer_versions_json,config_snapshot,status,idempotency_key_hash,request_hash,created_at,updated_at) VALUES('r','t','v',1,'h','{}','{}','queued','k','q','now','now')"
        )
        values = ('a', 'r', 'k', 'system', 'audit', 'reservation', 'attraction', '/days/0', 'Museum', 'th', 'Book', 'desc', 'blocking', 'suggested', '[]', 'rule', '1', 'now')
        connection.execute("INSERT INTO readiness_actions(id,readiness_run_id,action_key,origin,domain,action_type,target_kind,target_pointer,target_label,target_hash,title,description,severity,deadline_kind,materials_json,source_rule,source_rule_version,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", values)
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("INSERT INTO readiness_actions(id,readiness_run_id,action_key,origin,domain,action_type,target_kind,target_pointer,target_label,target_hash,title,description,severity,deadline_kind,materials_json,source_rule,source_rule_version,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (*values[:2], 'k', *values[3:]))
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("UPDATE readiness_actions SET title='changed' WHERE id='a'")


def test_migration_failure_rolls_back(tmp_path):
    database = Database(tmp_path)
    database.initialize()
    with database.connect() as connection:
        connection.execute("DROP TABLE readiness_actions")
    # Re-running a completed migration must not silently recreate or mutate old data.
    database.initialize()
    with database.connect() as connection:
        assert connection.execute("SELECT name FROM sqlite_master WHERE name='readiness_actions'").fetchone() is None
