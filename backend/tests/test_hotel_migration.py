from datetime import datetime, timedelta, timezone
import sqlite3

import pytest

import app.db as db_module
from app.db import Database


HOTEL_TABLES = {
    "hotel_search_sessions",
    "hotel_imports",
    "hotel_import_assets",
    "hotel_import_artifacts",
    "hotel_properties",
    "hotel_property_source_ids",
    "hotel_offer_snapshots",
    "hotel_property_evidence",
    "hotel_review_issues",
    "hotel_import_confirmations",
}


def test_empty_database_migrates_to_five_and_initialize_is_idempotent(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(db_module, "MIGRATIONS", db_module.MIGRATIONS[:5])
    monkeypatch.setattr(db_module, "LATEST_SCHEMA_VERSION", 5)
    database = Database(tmp_path)
    database.initialize()
    database.initialize()
    with database.connect() as connection:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert HOTEL_TABLES <= tables
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 5
        assert connection.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0] == 2


def test_existing_four_migrates_without_changing_existing_rows(tmp_path, monkeypatch) -> None:
    database = Database(tmp_path)
    monkeypatch.setattr(db_module, "MIGRATIONS", db_module.MIGRATIONS[:4])
    monkeypatch.setattr(db_module, "LATEST_SCHEMA_VERSION", 4)
    database.initialize()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO knowledge_items(id,input_type,content_hash,status,created_at,updated_at) "
            "VALUES ('knowledge','text','hash','published','now','now')"
        )
        connection.execute(
            "INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) "
            "VALUES ('trip',NULL,'now','now',1,'杭州','2026-09-01','2026-09-02','{}')"
        )
    monkeypatch.setattr(
        db_module,
        "MIGRATIONS",
        db_module.MIGRATIONS + ((5, db_module.MIGRATION_5_SCHEMA),),
    )
    monkeypatch.setattr(db_module, "LATEST_SCHEMA_VERSION", 5)
    database.initialize()
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM knowledge_items").fetchone()[0] == 1
        assert connection.execute("SELECT city FROM trips WHERE id='trip'").fetchone()[0] == "杭州"
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 5


def test_snapshot_is_immutable_and_constraints_reject_invalid_values(tmp_path) -> None:
    database = Database(tmp_path)
    database.initialize()
    captured = datetime.now(timezone.utc)
    expires = captured + timedelta(hours=24)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) "
            "VALUES ('trip',NULL,'now','now',1,'杭州','2026-09-01','2026-09-03','{}')"
        )
        connection.execute(
            "INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) "
            "VALUES ('version','trip',1,1,'plan-hash','杭州','2026-09-01','2026-09-03','{}','now')"
        )
        connection.execute("UPDATE trips SET current_version_id='version' WHERE id='trip'")
        connection.execute(
            "INSERT INTO hotel_search_sessions(id,trip_id,trip_version_id,trip_version_no,plan_hash,status,transportation,context_json,context_hash,config_snapshot,idempotency_key_hash,request_hash,created_at,updated_at) "
            "VALUES ('session','trip','version',1,'plan-hash','ready','public_transit','{}','context','{}','idem','request','now','now')"
        )
        connection.execute(
            "INSERT INTO hotel_imports(id,session_id,purpose,input_type,source_platform,status,original_text,content_hash,captured_at,created_at,updated_at) "
            "VALUES ('import','session','main','text','manual','confirmed','酒店 500 元','content','now','now','now')"
        )
        connection.execute(
            "INSERT INTO hotel_import_artifacts(id,import_id,kind,version,content_text,provider,model_id,prompt_version,source_hash,created_at) "
            "VALUES ('artifact','import','extraction_json',1,'{}','test','test','v1','source','now')"
        )
        connection.execute(
            "INSERT INTO hotel_properties(id,city,canonical_name,longitude,latitude,resolution_status,created_at,updated_at) "
            "VALUES ('property','杭州','某酒店',120.1,30.2,'resolved','now','now')"
        )
        connection.execute(
            "INSERT INTO hotel_offer_snapshots(id,import_id,property_id,artifact_id,source_platform,context_hash,check_in_date,check_out_date,adults,children,rooms,currency,hotel_name,displayed_price_minor,price_scope,tax_status,normalized_total_price_minor,availability,captured_at,expires_at,confirmed_by,confirmation_hash,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "snapshot", "import", "property", "artifact", "manual", "context",
                "2026-09-01", "2026-09-03", 2, 0, 1, "CNY", "某酒店", 50_000,
                "per_room_per_night", "unknown", 100_000, "available",
                captured.isoformat(), expires.isoformat(), "local_user", "confirmation", "now",
            ),
        )
    with database.connect() as connection:
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            connection.execute(
                "UPDATE hotel_offer_snapshots SET displayed_price_minor=1 WHERE id='snapshot'"
            )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO hotel_properties(id,city,canonical_name,longitude,latitude,resolution_status,created_at,updated_at) "
                "VALUES ('bad','杭州','坏坐标',181,30,'resolved','now','now')"
            )
