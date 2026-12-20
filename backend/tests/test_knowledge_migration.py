import sqlite3
from pathlib import Path

from app.db import Database, MIGRATION_1


def test_empty_database_applies_versions_one_and_two(tmp_path: Path) -> None:
    database = Database(tmp_path)
    database.initialize()
    with database.connect() as connection:
        versions = [row[0] for row in connection.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        )]
        assert versions == [1, 2]
        tables = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )}
        assert {"sessions", "trips", "knowledge_items", "knowledge_claims"} <= tables


def test_real_version_one_database_upgrades_without_data_loss(tmp_path: Path) -> None:
    database = Database(tmp_path)
    tmp_path.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(database.path)
    connection.executescript(
        "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);"
        + MIGRATION_1
        + "INSERT INTO schema_migrations VALUES (1, '2026-01-01T00:00:00Z');"
        + "INSERT INTO sessions VALUES ('token-hash', 'a', 'b', 'c');"
        + "INSERT INTO trips VALUES ('trip-id', 1, '杭州', '2026-01-01', '2026-01-02', '{}', 'a', 'b');"
    )
    connection.close()

    database.initialize()
    database.initialize()

    with database.connect() as upgraded:
        assert upgraded.execute("SELECT city FROM trips WHERE id = 'trip-id'").fetchone()[0] == "杭州"
        assert upgraded.execute("SELECT token_hash FROM sessions").fetchone()[0] == "token-hash"
        assert upgraded.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0] == 2
