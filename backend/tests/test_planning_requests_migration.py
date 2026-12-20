from contextlib import closing
import re
import sqlite3
from pathlib import Path

import pytest

import app.db as db_module
from app.db import Database, DatabaseError


_NOW = "2026-10-24T00:00:00+00:00"
_JOB_COLUMNS = (
    "id,target_kind,target_id,job_type,status,attempt_count,max_attempts,available_at,"
    "lease_owner,lease_expires_at,cancel_requested,error_code,error_message,created_at,updated_at"
)
_DOMAIN_TABLES = (
    "trips",
    "trip_versions",
    "hotel_search_sessions",
    "hotel_list_batches",
    "hotel_shortlist_versions",
    "hotel_shortlist_confirmations",
)
_JOB_SCHEMA_OBJECTS = (
    "idx_jobs_available",
    "idx_jobs_active_target",
    "knowledge_jobs",
    "knowledge_jobs_delete",
    "knowledge_jobs_insert",
)


def _quote_identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _prepare_schema26(database: Database, monkeypatch: pytest.MonkeyPatch):
    full_migrations = db_module.MIGRATIONS
    full_latest = db_module.LATEST_SCHEMA_VERSION
    schema26 = tuple(item for item in full_migrations if item[0] <= 26)
    monkeypatch.setattr(db_module, "MIGRATIONS", schema26)
    monkeypatch.setattr(db_module, "LATEST_SCHEMA_VERSION", 26)
    database.initialize()
    _seed_schema26_job_references(database)
    monkeypatch.setattr(db_module, "MIGRATIONS", full_migrations)
    monkeypatch.setattr(db_module, "LATEST_SCHEMA_VERSION", full_latest)


def _seed_schema26_job_references(database: Database) -> None:
    with database.transaction() as connection:
        connection.executemany(
            f"INSERT INTO jobs({_JOB_COLUMNS}) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    "job-created-trip", "ticket_run", "target-created-trip", "ticket_research",
                    "succeeded", 1, 2, _NOW, None, None, 0, None, None, _NOW, _NOW,
                ),
                (
                    "job-finalization", "ticket_run", "target-finalization", "ticket_research",
                    "leased", 1, 2, _NOW, "legacy-owner", "2026-10-24T01:00:00+00:00",
                    0, None, None, _NOW, _NOW,
                ),
                (
                    "job-queued", "ticket_run", "target-queued", "ticket_research",
                    "queued", 0, 1, _NOW, None, None, 0, None, None, _NOW, _NOW,
                ),
                (
                    "job-retry", "ticket_run", "target-retry", "ticket_research",
                    "retry_wait", 1, 2, _NOW, None, None, 0, "temporary", "暂时失败", _NOW, _NOW,
                ),
                (
                    "job-failed", "ticket_run", "target-failed", "ticket_research",
                    "failed", 2, 2, _NOW, None, None, 0, "provider_failed", "安全失败信息", _NOW, _NOW,
                ),
                (
                    "job-cancelled", "ticket_run", "target-cancelled", "ticket_research",
                    "cancelled", 0, 1, _NOW, None, None, 1, "job_cancelled", "任务已取消", _NOW, _NOW,
                ),
                (
                    "job-knowledge-view", "knowledge_item", "knowledge-sample", "knowledge_extract",
                    "queued", 0, 2, _NOW, None, None, 0, None, None, _NOW, _NOW,
                ),
            ],
        )
        connection.execute(
            "INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) "
            "VALUES('trip-sample',NULL,?,?,1,'杭州','2026-11-01','2026-11-01','{}')",
            (_NOW, _NOW),
        )
        connection.execute(
            "INSERT INTO trip_versions(id,trip_id,version_no,parent_version_id,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at,created_by_job_id,generation_source,planning_run_id) "
            "VALUES('trip-version-sample','trip-sample',1,NULL,1,'plan-hash','杭州','2026-11-01','2026-11-01','{}',?,'job-created-trip','legacy',NULL)",
            (_NOW,),
        )
        connection.execute(
            "UPDATE trips SET current_version_id='trip-version-sample' WHERE id='trip-sample'"
        )
        connection.execute(
            "INSERT INTO hotel_search_sessions(id,trip_id,trip_version_id,trip_version_no,plan_hash,status,transportation,context_json,context_hash,config_snapshot,idempotency_key_hash,request_hash,created_at,updated_at) "
            "VALUES('hotel-session-sample','trip-sample','trip-version-sample',1,'plan-hash','ready','public_transit','{}','context-hash','{}','session-key-hash','session-request-hash',?,?)",
            (_NOW, _NOW),
        )
        connection.execute(
            "INSERT INTO hotel_list_batches(id,session_id,purpose,source_platform,status,query_context_json,query_context_hash,filter_claims_json,sort_label,content_hash,captured_at,created_at,updated_at) "
            "VALUES('hotel-batch-sample','hotel-session-sample','main','ota','shortlist_ready','{}','query-hash','{}','默认排序','content-hash',?,?,?)",
            (_NOW, _NOW, _NOW),
        )
        connection.execute(
            "INSERT INTO hotel_shortlist_versions(id,batch_id,version,kind,candidate_digest,config_snapshot,partial_acknowledged,created_at) "
            "VALUES('shortlist-version-sample','hotel-batch-sample',1,'auto_draft','digest','{}',0,?)",
            (_NOW,),
        )
        connection.execute(
            "INSERT INTO hotel_shortlist_confirmations(id,shortlist_version_id,idempotency_key_hash,request_hash,actor,created_at,finalization_job_id) "
            "VALUES('shortlist-confirmation-sample','shortlist-version-sample','key-hash','request-hash','local_user',?,'job-finalization')",
            (_NOW,),
        )


def _snapshot_existing(database: Database, table_names: tuple[str, ...] | None = None) -> dict:
    with closing(database.connect()) as connection:
        if table_names is None:
            table_names = tuple(
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
                )
            )
        tables = {}
        for table in table_names:
            primary_key_columns = sorted(
                (
                    row for row in connection.execute(
                        f"PRAGMA table_info({_quote_identifier(table)})"
                    ) if row["pk"]
                ),
                key=lambda row: row["pk"],
            )
            order_by = ",".join(
                _quote_identifier(row["name"]) for row in primary_key_columns
            ) or "rowid"
            tables[table] = tuple(
                tuple(row)
                for row in connection.execute(
                    f"SELECT * FROM {_quote_identifier(table)} ORDER BY {order_by}"
                )
            )
        table_ddl = {
            table: connection.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()[0]
            for table in table_names
        }
        foreign_keys = {
            table: tuple(
                tuple(row)
                for row in connection.execute(
                    f"PRAGMA foreign_key_list({_quote_identifier(table)})"
                )
            )
            for table in table_names
        }
        objects = {
            row["name"]: (row["type"], row["tbl_name"], row["sql"])
            for row in connection.execute(
                "SELECT type,name,tbl_name,sql FROM sqlite_master "
                "WHERE sql IS NOT NULL AND type IN ('index','view','trigger')"
            )
        }
    return {
        "tables": tables,
        "table_ddl": table_ddl,
        "foreign_keys": foreign_keys,
        "objects": objects,
    }


class _ForeignKeyTrackingConnection(sqlite3.Connection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.foreign_key_states: list[int] = []

    def execute(self, sql, parameters=()):
        cursor = super().execute(sql, parameters)
        normalized_sql = sql.lstrip().upper()
        if normalized_sql.startswith("PRAGMA FOREIGN_KEYS") and "=" in normalized_sql:
            state = super().execute("PRAGMA foreign_keys").fetchone()[0]
            self.foreign_key_states.append(state)
        return cursor


def _track_migration_connection(monkeypatch: pytest.MonkeyPatch) -> list[_ForeignKeyTrackingConnection]:
    original_connect = sqlite3.connect
    connections: list[_ForeignKeyTrackingConnection] = []

    def tracked_connect(*args, **kwargs):
        kwargs["factory"] = _ForeignKeyTrackingConnection
        connection = original_connect(*args, **kwargs)
        connections.append(connection)
        return connection

    monkeypatch.setattr(sqlite3, "connect", tracked_connect)
    return connections


def test_schema27_rebuild_preserves_schema26_jobs_foreign_keys_and_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = Database(tmp_path)
    _prepare_schema26(database, monkeypatch)
    before = _snapshot_existing(database)
    tracked = _track_migration_connection(monkeypatch)

    database.initialize()

    assert tracked and tracked[0].foreign_key_states == [1, 0, 1]
    with closing(database.connect()) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 27
        assert {row["name"] for row in connection.execute("PRAGMA table_info(jobs)")} == {
            "id", "target_kind", "target_id", "job_type", "status", "attempt_count",
            "max_attempts", "available_at", "lease_owner", "lease_expires_at",
            "cancel_requested", "error_code", "error_message", "created_at", "updated_at",
        }
        jobs_sql = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='jobs'"
        ).fetchone()[0]
        assert "planning_request" in jobs_sql and "trip_plan" in jobs_sql
        assert tuple(tuple(row) for row in connection.execute("SELECT * FROM jobs ORDER BY id")) == before["tables"]["jobs"]
        assert connection.execute(
            "SELECT created_by_job_id FROM trip_versions WHERE id='trip-version-sample'"
        ).fetchone()[0] == "job-created-trip"
        assert connection.execute(
            "SELECT finalization_job_id FROM hotel_shortlist_confirmations WHERE id='shortlist-confirmation-sample'"
        ).fetchone()[0] == "job-finalization"
        for table in _DOMAIN_TABLES:
            assert tuple(tuple(row) for row in connection.execute(f"SELECT * FROM {table} ORDER BY rowid")) == before["tables"][table]
        assert connection.execute("SELECT COUNT(*) FROM planning_requests").fetchone()[0] == 0
        request_sql = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='planning_requests'"
        ).fetchone()[0]
        assert "32768" in request_sql and "DEFERRABLE INITIALLY DEFERRED" in request_sql
        assert {
            row["table"] for row in connection.execute("PRAGMA foreign_key_list(planning_requests)")
        } == {"jobs", "planning_runs", "trips", "trip_versions"}
        for name in _JOB_SCHEMA_OBJECTS:
            row = connection.execute(
                "SELECT type,tbl_name,sql FROM sqlite_master WHERE name=?", (name,)
            ).fetchone()
            assert row is not None and tuple(row) == before["objects"][name]
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name LIKE 'jobs_legacy%'"
        ).fetchone()[0] == 0
        view_row = connection.execute(
            "SELECT id,item_id,job_type,status FROM knowledge_jobs WHERE id='job-knowledge-view'"
        ).fetchone()
        assert tuple(view_row) == ("job-knowledge-view", "knowledge-sample", "extract", "queued")
        connection.execute("DELETE FROM knowledge_jobs WHERE id='job-knowledge-view'")
        assert connection.execute(
            "SELECT 1 FROM jobs WHERE id='job-knowledge-view'"
        ).fetchone() is None
        connection.execute(
            "INSERT INTO knowledge_jobs(id,item_id,job_type,status,attempt_count,max_attempts,available_at,"
            "lease_owner,lease_expires_at,error_code,error_message,created_at,updated_at) "
            "VALUES('job-knowledge-view','knowledge-sample','extract','queued',0,2,?,NULL,NULL,NULL,NULL,?,?)",
            (_NOW, _NOW, _NOW),
        )
        assert tuple(connection.execute(
            "SELECT target_kind,job_type,status FROM jobs WHERE id='job-knowledge-view'"
        ).fetchone()) == ("knowledge_item", "knowledge_extract", "queued")

    migrated = _snapshot_existing(database, tuple(before["tables"]))
    migrated_objects = dict(migrated["objects"])
    migrated_objects.pop("idx_planning_requests_created")
    assert migrated_objects == before["objects"]
    assert migrated["tables"] == before["tables"]
    assert migrated["foreign_keys"] == before["foreign_keys"]
    assert {
        table: ddl for table, ddl in migrated["table_ddl"].items() if table != "jobs"
    } == {
        table: ddl for table, ddl in before["table_ddl"].items() if table != "jobs"
    }
    old_jobs_sql = before["table_ddl"]["jobs"]
    expected_jobs_sql = old_jobs_sql.replace(
        ",'ticket_run')", ",'ticket_run','planning_request')", 1
    ).replace(
        ",'ticket_research'))", ",'ticket_research','trip_plan'))", 1
    )
    normalize_sql = lambda value: re.sub(
        r"\s+", " ", re.sub(r'["\[\]]', "", value)
    ).casefold()
    assert normalize_sql(migrated["table_ddl"]["jobs"]) == normalize_sql(expected_jobs_sql)
    database.initialize()
    assert _snapshot_existing(database, tuple(before["tables"])) == migrated
    with closing(database.connect()) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 27
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []

def test_schema27_mid_migration_failure_rolls_back_and_restores_foreign_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = Database(tmp_path)
    _prepare_schema26(database, monkeypatch)
    before = _snapshot_existing(database)

    def fail_validation(*_args, **_kwargs):
        raise DatabaseError("injected schema27 validation failure")

    monkeypatch.setattr(
        Database, "_validate_schema_27", staticmethod(fail_validation), raising=False
    )
    tracked = _track_migration_connection(monkeypatch)

    with pytest.raises(DatabaseError, match="injected schema27 validation failure"):
        database.initialize()

    assert tracked and tracked[0].foreign_key_states == [1, 0, 1]
    assert _snapshot_existing(database) == before
    with closing(database.connect()) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 26
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='planning_requests'"
        ).fetchone() is None
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
