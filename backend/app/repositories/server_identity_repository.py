"""Persistence for the installation identity advertised to mobile clients."""

from datetime import datetime, timezone
import uuid

from ..db import Database


class ServerIdentityRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def get_or_create(self) -> str:
        """Return the database-bound UUID, creating it only on first startup."""
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT server_id FROM server_identity WHERE id=1"
            ).fetchone()
            if row is not None:
                return str(row["server_id"])

            server_id = str(uuid.uuid4())
            connection.execute(
                "INSERT INTO server_identity(id, server_id, created_at) VALUES (1, ?, ?)",
                (server_id, datetime.now(timezone.utc).isoformat()),
            )
            return server_id
