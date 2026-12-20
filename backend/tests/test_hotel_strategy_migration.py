import json

import pytest

from app import db as db_module
from app.db import Database


def _seed_v22(database: Database) -> None:
    plan = json.dumps({"city": "重庆", "start_date": "2026-09-01", "end_date": "2026-09-02", "days": []})
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) VALUES('t',NULL,'now','now',1,'重庆','2026-09-01','2026-09-02',?)",
            (plan,),
        )
        connection.execute(
            "INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) VALUES('v','t',1,1,'hash','重庆','2026-09-01','2026-09-02',?,'now')",
            (plan,),
        )
        connection.execute("UPDATE trips SET current_version_id='v' WHERE id='t'")
        connection.execute(
            "INSERT INTO hotel_search_sessions(id,trip_id,trip_version_id,trip_version_no,plan_hash,status,transportation,context_json,context_hash,config_snapshot,idempotency_key_hash,request_hash,created_at,updated_at) VALUES('s','t','v',1,'hash','ready','public_transit','{}','context','{}','idem','request','now','now')"
        )
        connection.execute(
            "INSERT INTO hotel_list_batches(id,session_id,purpose,source_platform,status,query_context_json,query_context_hash,filter_claims_json,sort_label,content_hash,captured_at,created_at,updated_at) VALUES('b','s','main','ctrip','shortlist_ready','{}','context','{}','原始顺序','content','now','now','now')"
        )
        connection.execute(
            "INSERT INTO hotel_shortlist_versions(id,batch_id,version,kind,candidate_digest,config_snapshot,partial_acknowledged,created_at) VALUES('sv','b',1,'auto_draft','digest','{}',0,'now')"
        )


def test_migration_22_to_23_preserves_old_batch_and_shortlist(tmp_path):
    database = Database(tmp_path)
    original_migrations = db_module.MIGRATIONS
    original_latest = db_module.LATEST_SCHEMA_VERSION
    try:
        db_module.MIGRATIONS = original_migrations[:22]
        db_module.LATEST_SCHEMA_VERSION = 22
        database.initialize()
        _seed_v22(database)
        db_module.MIGRATIONS = original_migrations
        db_module.LATEST_SCHEMA_VERSION = original_latest
        database.initialize()
        with database.connect() as connection:
            batch = connection.execute(
                "SELECT content_hash,strategy_kind,strategy_area_id FROM hotel_list_batches WHERE id='b'"
            ).fetchone()
            version = connection.execute(
                "SELECT candidate_digest,strategy_kind FROM hotel_shortlist_versions WHERE id='sv'"
            ).fetchone()
            assert tuple(batch) == ("content", None, None)
            assert tuple(version) == ("digest", None)
            assert connection.execute("PRAGMA user_version").fetchone()[0] == original_latest
    finally:
        db_module.MIGRATIONS = original_migrations
        db_module.LATEST_SCHEMA_VERSION = original_latest


def test_migration_23_failure_rolls_back_all_strategy_columns(tmp_path):
    database = Database(tmp_path)
    original_migrations = db_module.MIGRATIONS
    original_latest = db_module.LATEST_SCHEMA_VERSION
    try:
        db_module.MIGRATIONS = original_migrations[:22]
        db_module.LATEST_SCHEMA_VERSION = 22
        database.initialize()
        _seed_v22(database)
        db_module.MIGRATIONS = tuple(
            list(original_migrations[:22])
            + [(23, db_module.MIGRATION_23_SCHEMA + "SELECT * FROM missing_strategy_migration;")]
        )
        db_module.LATEST_SCHEMA_VERSION = 23
        with pytest.raises(Exception):
            database.initialize()
        with database.connect() as connection:
            assert connection.execute("PRAGMA user_version").fetchone()[0] == 22
            batch_columns = {row[1] for row in connection.execute("PRAGMA table_info(hotel_list_batches)")}
            version_columns = {row[1] for row in connection.execute("PRAGMA table_info(hotel_shortlist_versions)")}
            assert not {"strategy_kind", "strategy_area_id"} & batch_columns
            assert "strategy_kind" not in version_columns
            assert connection.execute("SELECT content_hash FROM hotel_list_batches WHERE id='b'").fetchone()[0] == "content"
    finally:
        db_module.MIGRATIONS = original_migrations
        db_module.LATEST_SCHEMA_VERSION = original_latest
