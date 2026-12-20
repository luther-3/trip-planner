import sqlite3

import pytest

import app.db as db_module
from app.db import Database, DatabaseError


LIST_TABLES = {
    "hotel_list_batches", "hotel_active_list_batches", "hotel_list_assets",
    "hotel_list_slices", "hotel_list_artifacts", "hotel_list_card_observations",
    "hotel_list_candidates", "hotel_list_issues", "hotel_list_supplements",
    "hotel_list_route_metrics", "hotel_shortlist_versions", "hotel_shortlist_entries",
    "hotel_shortlist_confirmations", "hotel_detail_links",
}


def test_empty_database_migrates_to_seven_idempotently(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(db_module, "MIGRATIONS", db_module.MIGRATIONS[:7])
    monkeypatch.setattr(db_module, "LATEST_SCHEMA_VERSION", 7)
    database = Database(tmp_path)
    database.initialize()
    database.initialize()
    with database.connect() as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert LIST_TABLES <= tables
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 7


def test_existing_six_migrates_without_touching_old_hotel_rows(tmp_path, monkeypatch) -> None:
    database = Database(tmp_path)
    monkeypatch.setattr(db_module, "MIGRATIONS", db_module.MIGRATIONS[:6])
    monkeypatch.setattr(db_module, "LATEST_SCHEMA_VERSION", 6)
    database.initialize()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO hotel_properties(id,city,canonical_name,resolution_status,created_at,updated_at) "
            "VALUES('property','重庆','旧酒店','resolved','now','now')"
        )
    monkeypatch.setattr(
        db_module, "MIGRATIONS", db_module.MIGRATIONS + ((7, db_module.MIGRATION_7_SCHEMA),)
    )
    monkeypatch.setattr(db_module, "LATEST_SCHEMA_VERSION", 7)
    database.initialize()
    with database.connect() as connection:
        assert connection.execute("SELECT canonical_name FROM hotel_properties").fetchone()[0] == "旧酒店"
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 7


def test_list_evidence_and_shortlist_versions_are_immutable_and_limited(tmp_path) -> None:
    database = Database(tmp_path)
    database.initialize()
    with database.transaction() as connection:
        connection.execute("INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) VALUES('trip',NULL,'now','now',1,'重庆','2026-09-01','2026-09-03','{}')")
        connection.execute("INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) VALUES('version','trip',1,1,'hash','重庆','2026-09-01','2026-09-03','{}','now')")
        connection.execute("UPDATE trips SET current_version_id='version' WHERE id='trip'")
        connection.execute("INSERT INTO hotel_search_sessions(id,trip_id,trip_version_id,trip_version_no,plan_hash,status,transportation,context_json,context_hash,config_snapshot,idempotency_key_hash,request_hash,created_at,updated_at) VALUES('session','trip','version',1,'hash','ready','public_transit','{}','ctx','{}','idem','req','now','now')")
        connection.execute("INSERT INTO hotel_list_batches(id,session_id,purpose,source_platform,status,query_context_json,query_context_hash,filter_claims_json,sort_label,content_hash,captured_at,created_at,updated_at) VALUES('batch','session','main','ctrip','received','{}','ctx','{}','智能排序','content','now','now','now')")
        connection.execute("INSERT INTO hotel_list_assets(id,batch_id,sequence_no,role,relative_path,sha256,mime_type,byte_size,pixel_width,pixel_height,created_at) VALUES('asset','batch',0,'original','safe/a.png','sha','image/png',10,1080,2376,'now')")
        connection.execute("INSERT INTO hotel_shortlist_versions(id,batch_id,version,kind,candidate_digest,config_snapshot,partial_acknowledged,created_at) VALUES('short','batch',1,'auto_draft','digest','{}',0,'now')")
    with database.connect() as connection:
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            connection.execute("UPDATE hotel_list_assets SET relative_path='changed' WHERE id='asset'")
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            connection.execute("UPDATE hotel_shortlist_versions SET candidate_digest='changed' WHERE id='short'")


def test_failed_seven_migration_rolls_back_all_new_tables(tmp_path, monkeypatch) -> None:
    database = Database(tmp_path)
    monkeypatch.setattr(db_module, "MIGRATIONS", db_module.MIGRATIONS[:6])
    monkeypatch.setattr(db_module, "LATEST_SCHEMA_VERSION", 6)
    database.initialize()
    broken = db_module.MIGRATION_7_SCHEMA + "\nCREATE TABLE broken("
    monkeypatch.setattr(db_module, "MIGRATIONS", db_module.MIGRATIONS + ((7, broken),))
    monkeypatch.setattr(db_module, "LATEST_SCHEMA_VERSION", 7)
    with pytest.raises(DatabaseError):
        database.initialize()
    with database.connect() as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 6
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert not (LIST_TABLES & tables)
