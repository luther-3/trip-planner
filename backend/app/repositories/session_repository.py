from datetime import datetime, timezone
import hashlib
import hmac

from ..db import Database


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


class SessionRepository:
    def __init__(self, database: Database, *, password: str, server_id: str) -> None:
        self.database = database
        # Derive once per startup, salted by the stable database identity. No
        # password or standalone password digest goes into the database.
        self._key = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"),
            b"trip-planner/sessions/v1\0" + server_id.encode("utf-8"), 600_000,
        )

    def storage_hash(self, token_hash: str) -> str:
        """Bind a domain-separated token digest to the current credential."""
        tag = hmac.digest(self._key, token_hash.encode("utf-8"), "sha256")
        return f"{token_hash}:{tag.hex()}"

    def revoke_unbound_sessions(self) -> None:
        # Pre-upgrade rows have no tag. Revoke them once, along with any rows
        # from an old password, so switching A -> B -> A cannot revive them.
        with self.database.transaction() as connection:
            rows = connection.execute("SELECT token_hash FROM sessions")
            stale = []
            for (stored,) in rows:
                if not isinstance(stored, str) or not stored.isascii() or not hmac.compare_digest(
                    stored, self.storage_hash(stored.partition(":")[0])
                ):
                    stale.append((stored,))
            connection.executemany("DELETE FROM sessions WHERE token_hash = ?", stale)

    def create(self, token_hash: str, created_at: datetime, expires_at: datetime) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO sessions(token_hash, created_at, expires_at, last_seen_at) VALUES (?, ?, ?, ?)",
                (self.storage_hash(token_hash), _iso(created_at), _iso(expires_at), _iso(created_at)),
            )

    def get_valid(self, token_hash: str, now: datetime) -> dict[str, str] | None:
        stored = self.storage_hash(token_hash)
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM sessions WHERE token_hash = ? AND expires_at > ?",
                (stored, _iso(now)),
            ).fetchone()
            if row is None:
                return None
            connection.execute(
                "UPDATE sessions SET last_seen_at = ? WHERE token_hash = ?",
                (_iso(now), stored),
            )
            return dict(row)

    def revoke(self, token_hash: str) -> None:
        with self.database.transaction() as connection:
            connection.execute("DELETE FROM sessions WHERE token_hash = ?", (self.storage_hash(token_hash),))

    def delete_expired(self, now: datetime) -> int:
        with self.database.transaction() as connection:
            cursor = connection.execute("DELETE FROM sessions WHERE expires_at <= ?", (_iso(now),))
            return cursor.rowcount
