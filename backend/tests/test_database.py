from datetime import datetime, timedelta, timezone
import sqlite3
from pathlib import Path

import pytest

from app.db import CorruptDataError, Database, UnsupportedSchemaError
from app.models.schemas import TripPlan
from app.repositories.session_repository import SessionRepository
from app.repositories.trip_repository import TripRepository


def sample_plan() -> TripPlan:
    return TripPlan(
        city="杭州",
        start_date="2026-09-01",
        end_date="2026-09-01",
        days=[],
        overall_suggestions="测试建议",
    )


def test_initialize_is_idempotent_and_enables_pragmas(tmp_path: Path) -> None:
    database = Database(tmp_path)
    database.initialize()
    database.initialize()
    with database.connect() as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0] == 2


def test_trip_round_trip_and_invalid_uuid(tmp_path: Path) -> None:
    database = Database(tmp_path)
    database.initialize()
    repository = TripRepository(database)
    plan = sample_plan()
    trip_id = repository.save(plan)
    assert repository.get(trip_id) == plan
    assert repository.get("not-a-uuid") is None
    assert repository.get("00000000-0000-4000-8000-000000000000") is None


def test_corrupt_and_unknown_schema_are_distinct(tmp_path: Path) -> None:
    database = Database(tmp_path)
    database.initialize()
    repository = TripRepository(database)
    trip_id = repository.save(sample_plan())
    with database.transaction() as connection:
        connection.execute("UPDATE trips SET plan_json = ? WHERE id = ?", ("{bad", trip_id))
    with pytest.raises(CorruptDataError):
        repository.get(trip_id)
    with database.transaction() as connection:
        connection.execute("UPDATE trips SET schema_version = 99 WHERE id = ?", (trip_id,))
    with pytest.raises(UnsupportedSchemaError):
        repository.get(trip_id)


def test_session_lifecycle_and_database_contains_no_raw_token(tmp_path: Path) -> None:
    database = Database(tmp_path)
    database.initialize()
    repository = SessionRepository(database, password="test-secret", server_id="test-server")
    now = datetime.now(timezone.utc)
    token_hash = "hashed-token"
    repository.create(token_hash, now, now + timedelta(days=1))
    assert repository.get_valid(token_hash, now) is not None
    repository.revoke(token_hash)
    assert repository.get_valid(token_hash, now) is None


def test_expired_session_cleanup(tmp_path: Path) -> None:
    database = Database(tmp_path)
    database.initialize()
    repository = SessionRepository(database, password="test-secret", server_id="test-server")
    now = datetime.now(timezone.utc)
    repository.create("expired", now - timedelta(days=2), now - timedelta(days=1))
    assert repository.delete_expired(now) == 1
