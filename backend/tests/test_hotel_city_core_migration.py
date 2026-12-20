import json

import pytest

from app import db as db_module
from app.db import Database
from app.repositories.hotel_city_core_repository import HotelCityCoreRepository


def _restore_globals(original_migrations, original_latest):
    db_module.MIGRATIONS = original_migrations
    db_module.LATEST_SCHEMA_VERSION = original_latest


def test_schema_22_adds_verified_city_core_cache_and_repository_is_idempotent(tmp_path):
    expected_schema_version = db_module.LATEST_SCHEMA_VERSION
    database = Database(tmp_path)
    database.initialize()
    with database.connect() as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == expected_schema_version
        assert connection.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='hotel_city_cores'"
        ).fetchone()[0] == 1

    repository = HotelCityCoreRepository(database)
    first = repository.save_verified(
        "重庆",
        name="解放碑",
        amap_poi_id="poi-core",
        longitude=106.58,
        latitude=29.56,
        source_kind="llm_verified",
        source_ref="amap:poi:重庆",
    )
    replay = repository.save_verified(
        "重庆",
        name="解放碑步行街",
        amap_poi_id="poi-core",
        longitude=106.5801,
        latitude=29.5601,
        source_kind="provider_verified",
        source_ref="amap:poi:poi-core",
    )
    assert first.id == replay.id
    assert repository.list_verified("重庆") == [replay]
    assert repository.list_verified("杭州") == []


def test_schema_21_existing_rows_survive_city_core_migration(tmp_path):
    database = Database(tmp_path)
    original_migrations = db_module.MIGRATIONS
    original_latest = db_module.LATEST_SCHEMA_VERSION
    try:
        db_module.MIGRATIONS = original_migrations[:21]
        db_module.LATEST_SCHEMA_VERSION = 21
        database.initialize()
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) "
                "VALUES ('trip','version','now','now',1,'重庆','2026-09-01','2026-09-02',?)",
                (json.dumps({"city": "重庆", "days": []}),),
            )
        db_module.MIGRATIONS = original_migrations
        db_module.LATEST_SCHEMA_VERSION = original_latest
        database.initialize()
        with database.connect() as connection:
            assert connection.execute("SELECT city FROM trips WHERE id='trip'").fetchone()[0] == "重庆"
            assert connection.execute("PRAGMA user_version").fetchone()[0] == db_module.LATEST_SCHEMA_VERSION
    finally:
        _restore_globals(original_migrations, original_latest)


def test_schema_22_failure_rolls_back_table_creation(tmp_path):
    database = Database(tmp_path)
    original_migrations = db_module.MIGRATIONS
    original_latest = db_module.LATEST_SCHEMA_VERSION
    try:
        db_module.MIGRATIONS = original_migrations[:21]
        db_module.LATEST_SCHEMA_VERSION = 21
        database.initialize()
        db_module.MIGRATIONS = tuple(
            list(original_migrations[:21])
            + [(22, db_module.MIGRATION_22_SCHEMA + "SELECT * FROM missing_batch3_table;")]
        )
        db_module.LATEST_SCHEMA_VERSION = 22
        with pytest.raises(Exception):
            database.initialize()
        with database.connect() as connection:
            assert connection.execute("PRAGMA user_version").fetchone()[0] == 21
            assert connection.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='hotel_city_cores'"
            ).fetchone()[0] == 0
    finally:
        _restore_globals(original_migrations, original_latest)
