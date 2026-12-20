import json
import pytest

from app import db as db_module
from app.db import Database, LATEST_SCHEMA_VERSION
from app.models.jobs import JobTargetKind, JobType
from app.repositories.job_repository import JobRepository


def _seed_v14_hotel_batch(database: Database) -> None:
    with database.transaction() as connection:
        plan = json.dumps({"city": "X", "start_date": "2026-01-01", "end_date": "2026-01-02", "days": []})
        connection.execute("INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) VALUES('t','v','now','now',1,'X','2026-01-01','2026-01-02',?)", (plan,))
        connection.execute("INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) VALUES('v','t',1,1,'h','X','2026-01-01','2026-01-02',?,'now')", (plan,))
        connection.execute("INSERT INTO hotel_search_sessions(id,trip_id,trip_version_id,trip_version_no,plan_hash,status,transportation,context_json,context_hash,config_snapshot,idempotency_key_hash,request_hash,created_at,updated_at) VALUES('s','t','v',1,'h','ready','public_transit','{}','ctx','{}','ik','rh','now','now')")
        connection.execute("INSERT INTO hotel_list_batches(id,session_id,purpose,source_platform,status,query_context_json,query_context_hash,filter_claims_json,sort_label,content_hash,captured_at,created_at,updated_at) VALUES('b','s','main','ctrip','received','{}','ctx','{}','原始顺序','content','2026-01-01T00:00:00+08:00','now','now')")


def test_migration_14_to_16_preserves_hotel_batch_and_adds_nullable_columns(tmp_path):
    database = Database(tmp_path)
    original_migrations = db_module.MIGRATIONS
    original_latest = db_module.LATEST_SCHEMA_VERSION
    try:
        db_module.MIGRATIONS = original_migrations[:14]
        db_module.LATEST_SCHEMA_VERSION = 14
        database.initialize()
        _seed_v14_hotel_batch(database)
        db_module.MIGRATIONS = original_migrations
        db_module.LATEST_SCHEMA_VERSION = original_latest
        database.initialize()
        with database.connect() as connection:
            row = connection.execute("SELECT session_id,content_hash,name_confirmation_hash,upload_idempotency_key_hash,upload_request_hash FROM hotel_list_batches WHERE id='b'").fetchone()
            assert tuple(row) == ("s", "content", None, None, None)
            assert connection.execute("PRAGMA user_version").fetchone()[0] == LATEST_SCHEMA_VERSION
    finally:
        db_module.MIGRATIONS = original_migrations
        db_module.LATEST_SCHEMA_VERSION = original_latest


def test_migration_16_failure_rolls_back_all_new_columns(tmp_path):
    database = Database(tmp_path)
    original_migrations = db_module.MIGRATIONS
    original_latest = db_module.LATEST_SCHEMA_VERSION
    try:
        db_module.MIGRATIONS = original_migrations[:14]
        db_module.LATEST_SCHEMA_VERSION = 14
        database.initialize()
        _seed_v14_hotel_batch(database)
        db_module.MIGRATIONS = tuple(list(original_migrations[:14]) + [(15, db_module.MIGRATION_15_SCHEMA)])
        db_module.LATEST_SCHEMA_VERSION = 15
        database.initialize()
        db_module.MIGRATIONS = tuple(list(original_migrations[:15]) + [(16, db_module.MIGRATION_16_SCHEMA + "SELECT * FROM missing_thin_migration;")])
        db_module.LATEST_SCHEMA_VERSION = 16
        with pytest.raises(Exception):
            database.initialize()
        with database.connect() as connection:
            assert connection.execute("PRAGMA user_version").fetchone()[0] == 15
            columns = {row[1] for row in connection.execute("PRAGMA table_info(hotel_list_batches)")}
            assert not {"enrichment_digest", "enrichment_job_id"} & columns
            assert connection.execute("SELECT content_hash FROM hotel_list_batches WHERE id='b'").fetchone()[0] == "content"
    finally:
        db_module.MIGRATIONS = original_migrations
        db_module.LATEST_SCHEMA_VERSION = original_latest


def test_migration_15_to_16_preserves_existing_confirmation_and_jobs(tmp_path):
    database = Database(tmp_path)
    original_migrations = db_module.MIGRATIONS
    original_latest = db_module.LATEST_SCHEMA_VERSION
    try:
        db_module.MIGRATIONS = original_migrations[:15]
        db_module.LATEST_SCHEMA_VERSION = 15
        database.initialize()
        _seed_v14_hotel_batch(database)
        with database.transaction() as connection:
            connection.execute("UPDATE hotel_list_batches SET name_confirmation_hash='digest' WHERE id='b'")
        db_module.MIGRATIONS = original_migrations
        db_module.LATEST_SCHEMA_VERSION = original_latest
        database.initialize()
        with database.connect() as connection:
            row = connection.execute("SELECT name_confirmation_hash,enrichment_digest,enrichment_job_id FROM hotel_list_batches WHERE id='b'").fetchone()
            assert tuple(row) == ("digest", None, None)
            assert connection.execute("PRAGMA user_version").fetchone()[0] == LATEST_SCHEMA_VERSION
    finally:
        db_module.MIGRATIONS = original_migrations
        db_module.LATEST_SCHEMA_VERSION = original_latest


def test_migration_16_to_17_preserves_cancelled_leased_jobs_and_allows_requeue(tmp_path):
    database = Database(tmp_path)
    original_migrations = db_module.MIGRATIONS
    original_latest = db_module.LATEST_SCHEMA_VERSION
    try:
        db_module.MIGRATIONS = original_migrations[:16]
        db_module.LATEST_SCHEMA_VERSION = 16
        database.initialize()
        _seed_v14_hotel_batch(database)
        job_id, _ = JobRepository(database).enqueue(
            JobTargetKind.HOTEL_LIST_BATCH, "b", JobType.HOTEL_LIST_SHORTLIST, max_attempts=2,
        )
        with database.transaction() as connection:
            connection.execute(
                "UPDATE jobs SET status='leased',lease_owner='old-worker',cancel_requested=1 WHERE id=?",
                (job_id,),
            )
        db_module.MIGRATIONS = original_migrations
        db_module.LATEST_SCHEMA_VERSION = original_latest
        database.initialize()
        replacement_id, created = JobRepository(database).enqueue(
            JobTargetKind.HOTEL_LIST_BATCH, "b", JobType.HOTEL_LIST_SHORTLIST, max_attempts=2,
        )
        assert created and replacement_id != job_id
        with database.connect() as connection:
            old = connection.execute("SELECT status,cancel_requested FROM jobs WHERE id=?", (job_id,)).fetchone()
            assert tuple(old) == ("leased", 1)
            assert connection.execute("PRAGMA user_version").fetchone()[0] == LATEST_SCHEMA_VERSION
    finally:
        db_module.MIGRATIONS = original_migrations
        db_module.LATEST_SCHEMA_VERSION = original_latest


def test_migration_17_failure_rolls_back_index_rebuild(tmp_path):
    database = Database(tmp_path)
    original_migrations = db_module.MIGRATIONS
    original_latest = db_module.LATEST_SCHEMA_VERSION
    try:
        db_module.MIGRATIONS = original_migrations[:16]
        db_module.LATEST_SCHEMA_VERSION = 16
        database.initialize()
        db_module.MIGRATIONS = tuple(
            list(original_migrations[:16])
            + [(17, db_module.MIGRATION_17_SCHEMA + "SELECT * FROM missing_thin_migration;")]
        )
        db_module.LATEST_SCHEMA_VERSION = 17
        with pytest.raises(Exception):
            database.initialize()
        with database.connect() as connection:
            assert connection.execute("PRAGMA user_version").fetchone()[0] == 16
            index_sql = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_jobs_active_target'"
            ).fetchone()[0]
            assert "cancel_requested=0" not in index_sql
    finally:
        db_module.MIGRATIONS = original_migrations
        db_module.LATEST_SCHEMA_VERSION = original_latest


def test_migration_17_to_18_preserves_confirmations_and_extends_shared_jobs(tmp_path):
    database = Database(tmp_path)
    original_migrations = db_module.MIGRATIONS
    original_latest = db_module.LATEST_SCHEMA_VERSION
    try:
        db_module.MIGRATIONS = original_migrations[:17]
        db_module.LATEST_SCHEMA_VERSION = 17
        database.initialize()
        _seed_v14_hotel_batch(database)
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO hotel_shortlist_versions(id,batch_id,version,kind,candidate_digest,config_snapshot,partial_acknowledged,created_at) VALUES('short','b',1,'auto_draft','digest','{}',0,'now')"
            )
            connection.execute(
                "INSERT INTO hotel_shortlist_confirmations(id,shortlist_version_id,idempotency_key_hash,request_hash,actor,created_at) VALUES('confirmation','short','old-key','old-request','local_user','now')"
            )
        db_module.MIGRATIONS = original_migrations
        db_module.LATEST_SCHEMA_VERSION = original_latest
        database.initialize()
        with database.connect() as connection:
            row = connection.execute(
                "SELECT id,idempotency_key_hash,request_hash,selected_candidate_id FROM hotel_shortlist_confirmations WHERE id='confirmation'"
            ).fetchone()
            assert tuple(row) == ('confirmation', 'old-key', 'old-request', None)
            assert connection.execute("PRAGMA user_version").fetchone()[0] == LATEST_SCHEMA_VERSION
            assert connection.execute("SELECT COUNT(*) FROM knowledge_jobs").fetchone()[0] == 0
        job_id, created = JobRepository(database).enqueue(
            JobTargetKind.HOTEL_LIST_BATCH, 'b', JobType.HOTEL_ITINERARY_FINALIZE, max_attempts=2,
        )
        assert created
        with database.connect() as connection:
            assert connection.execute("SELECT job_type FROM jobs WHERE id=?", (job_id,)).fetchone()[0] == 'hotel_itinerary_finalize'
    finally:
        db_module.MIGRATIONS = original_migrations
        db_module.LATEST_SCHEMA_VERSION = original_latest


def test_migration_18_failure_rolls_back_confirmation_and_job_rebuild(tmp_path):
    database = Database(tmp_path)
    original_migrations = db_module.MIGRATIONS
    original_latest = db_module.LATEST_SCHEMA_VERSION
    try:
        db_module.MIGRATIONS = original_migrations[:17]
        db_module.LATEST_SCHEMA_VERSION = 17
        database.initialize()
        broken = db_module.MIGRATION_18_SCHEMA + "\nCREATE TABLE broken_finalization_migration("
        db_module.MIGRATIONS = tuple(list(original_migrations[:17]) + [(18, broken)])
        db_module.LATEST_SCHEMA_VERSION = 18
        with pytest.raises(Exception):
            database.initialize()
        with database.connect() as connection:
            assert connection.execute("PRAGMA user_version").fetchone()[0] == 17
            columns = {row[1] for row in connection.execute("PRAGMA table_info(hotel_shortlist_confirmations)")}
            assert "selected_candidate_id" not in columns
            assert connection.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='jobs_legacy_v17'").fetchone()[0] == 0
    finally:
        db_module.MIGRATIONS = original_migrations
        db_module.LATEST_SCHEMA_VERSION = original_latest


def _initialize_at(database, migrations, latest):
    original_migrations = db_module.MIGRATIONS
    original_latest = db_module.LATEST_SCHEMA_VERSION
    db_module.MIGRATIONS = migrations
    db_module.LATEST_SCHEMA_VERSION = latest
    try:
        database.initialize()
    finally:
        db_module.MIGRATIONS = original_migrations
        db_module.LATEST_SCHEMA_VERSION = original_latest


def _seed_v18_confirmation(database: Database) -> str:
    _seed_v14_hotel_batch(database)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO hotel_shortlist_versions(id,batch_id,version,kind,candidate_digest,config_snapshot,partial_acknowledged,created_at) VALUES('short-v18','b',1,'auto_draft','digest-v18','{}',0,'now')"
        )
        connection.execute(
            "INSERT INTO hotel_shortlist_confirmations(id,shortlist_version_id,idempotency_key_hash,request_hash,actor,created_at) VALUES('confirmation-v18','short-v18','old-key-v18','old-request-v18','local_user','now')"
        )
    job_id, created = JobRepository(database).enqueue(
        JobTargetKind.HOTEL_LIST_BATCH, "b", JobType.HOTEL_ITINERARY_FINALIZE, max_attempts=2,
    )
    assert created
    return job_id


def test_migration_18_to_19_preserves_trip_confirmation_and_adds_partial_unique_provenance(tmp_path):
    database = Database(tmp_path)
    original_migrations = db_module.MIGRATIONS
    original_latest = db_module.LATEST_SCHEMA_VERSION
    try:
        _initialize_at(database, original_migrations[:18], 18)
        job_id = _seed_v18_confirmation(database)
        db_module.MIGRATIONS = original_migrations
        db_module.LATEST_SCHEMA_VERSION = original_latest
        database.initialize()
        with database.connect() as connection:
            version = connection.execute(
                "SELECT id,created_by_job_id,plan_json FROM trip_versions WHERE id='v'"
            ).fetchone()
            confirmation = connection.execute(
                "SELECT id,idempotency_key_hash,request_hash,selected_candidate_id,finalization_summary_json "
                "FROM hotel_shortlist_confirmations WHERE id='confirmation-v18'"
            ).fetchone()
            job = connection.execute("SELECT id,job_type,status FROM jobs WHERE id=?", (job_id,)).fetchone()
            index_sql = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_trip_versions_created_by_job'"
            ).fetchone()[0]
            columns = {row[1] for row in connection.execute("PRAGMA table_info(trip_versions)")}
        assert version["id"] == "v" and version["created_by_job_id"] is None and version["plan_json"]
        assert tuple(confirmation) == (
            "confirmation-v18", "old-key-v18", "old-request-v18", None, None,
        )
        assert tuple(job) == (job_id, "hotel_itinerary_finalize", "queued")
        assert "WHERE created_by_job_id IS NOT NULL" in index_sql
        assert "created_by_job_id" in columns
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at,created_by_job_id) "
                "SELECT 'v-provenance','t',2,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,'now',? FROM trip_versions WHERE id='v'",
                (job_id,),
            )
            with pytest.raises(Exception):
                connection.execute(
                    "INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at,created_by_job_id) "
                    "SELECT 'v-provenance-duplicate','t',3,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,'now',? FROM trip_versions WHERE id='v'",
                    (job_id,),
                )
    finally:
        db_module.MIGRATIONS = original_migrations
        db_module.LATEST_SCHEMA_VERSION = original_latest


def test_migration_19_failure_rolls_back_summary_provenance_and_index_as_one_unit(tmp_path):
    database = Database(tmp_path)
    original_migrations = db_module.MIGRATIONS
    original_latest = db_module.LATEST_SCHEMA_VERSION
    try:
        _initialize_at(database, original_migrations[:18], 18)
        _seed_v18_confirmation(database)
        db_module.MIGRATIONS = tuple(
            list(original_migrations[:18])
            + [(19, original_migrations[18][1] + "\nSELECT * FROM missing_finalization_migration;")]
        )
        db_module.LATEST_SCHEMA_VERSION = 19
        with pytest.raises(Exception):
            database.initialize()
        with database.connect() as connection:
            assert connection.execute("PRAGMA user_version").fetchone()[0] == 18
            assert connection.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='index' AND name='idx_trip_versions_created_by_job'"
            ).fetchone()[0] == 0
            confirmation_columns = {row[1] for row in connection.execute("PRAGMA table_info(hotel_shortlist_confirmations)")}
            trip_columns = {row[1] for row in connection.execute("PRAGMA table_info(trip_versions)")}
            confirmation = connection.execute(
                "SELECT id,idempotency_key_hash,request_hash FROM hotel_shortlist_confirmations WHERE id='confirmation-v18'"
            ).fetchone()
            assert "finalization_summary_json" not in confirmation_columns
            assert "created_by_job_id" not in trip_columns
            assert tuple(confirmation) == ("confirmation-v18", "old-key-v18", "old-request-v18")
    finally:
        db_module.MIGRATIONS = original_migrations
        db_module.LATEST_SCHEMA_VERSION = original_latest
