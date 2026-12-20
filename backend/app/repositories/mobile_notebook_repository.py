"""Append-only persistence for explicitly uploaded mobile notebook revisions."""

from datetime import datetime, timezone
import hashlib
import json
import uuid
from contextlib import closing

from pydantic import ValidationError

from ..db import Database
from ..models.mobile_notebook import (
    MAX_NOTEBOOK_PAYLOAD_BYTES,
    MobileNotebook,
    MobileNotebookReceipt,
)


class MobileNotebookError(RuntimeError):
    pass


class MobileNotebookNotFound(MobileNotebookError):
    pass


class MobileNotebookConflict(MobileNotebookError):
    pass


class MobileNotebookSourceMismatch(MobileNotebookError):
    pass


class MobileNotebookInvalid(MobileNotebookError):
    pass


class MobileNotebookStoredInvalid(MobileNotebookInvalid):
    pass


class MobileNotebookServerMismatch(MobileNotebookError):
    pass


class MobileNotebookSessionInvalid(MobileNotebookError):
    pass


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result


def parse_json_no_duplicates(source: str) -> object:
    return json.loads(
        source,
        object_pairs_hook=_unique_object,
        parse_constant=lambda _value: (_ for _ in ()).throw(ValueError("non_finite_json_number")),
    )


def _parse_payload(payload_json: str) -> MobileNotebook:
    try:
        raw = parse_json_no_duplicates(payload_json)
        return MobileNotebook.model_validate(raw)
    except (json.JSONDecodeError, RecursionError, TypeError, ValidationError, ValueError):
        raise MobileNotebookInvalid from None


class MobileNotebookRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def store_revision(
        self,
        *,
        token_hash: str,
        trip_id: str,
        notebook_id: str,
        revision: int,
        notebook: MobileNotebook,
        payload_json: str,
        payload_sha256: str,
    ) -> MobileNotebookReceipt:
        """Validate source facts and atomically persist a revision and receipt."""
        if (
            str(notebook.trip_id) != trip_id
            or str(notebook.notebook_id) != notebook_id
            or notebook.revision != revision
        ):
            raise MobileNotebookInvalid
        payload_bytes = payload_json.encode("utf-8")
        if len(payload_bytes) > MAX_NOTEBOOK_PAYLOAD_BYTES:
            raise MobileNotebookInvalid
        if hashlib.sha256(payload_bytes).hexdigest() != payload_sha256:
            raise MobileNotebookInvalid

        verified_payload = _parse_payload(payload_json)
        if verified_payload.model_dump(mode="json") != notebook.model_dump(mode="json"):
            raise MobileNotebookInvalid("payload_model_mismatch")

        with self.database.transaction() as connection:
            now = datetime.now(timezone.utc).isoformat()
            session = connection.execute(
                "SELECT expires_at FROM sessions WHERE token_hash=?", (token_hash,)
            ).fetchone()
            if session is None or session["expires_at"] <= now:
                raise MobileNotebookSessionInvalid("mobile_session_revoked_or_expired")
            connection.execute(
                "UPDATE sessions SET last_seen_at=? WHERE token_hash=?",
                (now, token_hash),
            )

            identity = connection.execute(
                "SELECT server_id FROM server_identity WHERE id=1"
            ).fetchone()
            if identity is None:
                raise MobileNotebookInvalid("server_identity_missing")
            server_id = str(identity["server_id"])
            if str(notebook.server_id) != server_id:
                raise MobileNotebookServerMismatch

            trip = connection.execute(
                "SELECT id FROM trips WHERE id=?", (trip_id,)
            ).fetchone()
            if trip is None:
                raise MobileNotebookNotFound("trip_not_found")

            binding = connection.execute(
                "SELECT trip_id FROM mobile_notebook_backups WHERE notebook_id=? LIMIT 1",
                (notebook_id,),
            ).fetchone()
            if binding is not None and binding["trip_id"] != trip_id:
                raise MobileNotebookConflict("notebook_trip_binding_conflict")

            existing = connection.execute(
                "SELECT * FROM mobile_notebook_backups WHERE notebook_id=? AND revision=?",
                (notebook_id, revision),
            ).fetchone()
            if existing is not None:
                if existing["trip_id"] != trip_id:
                    raise MobileNotebookConflict("notebook_trip_binding_conflict")
                if (
                    existing["payload_json"] != payload_json
                    or existing["payload_sha256"] != payload_sha256
                ):
                    raise MobileNotebookConflict("notebook_revision_conflict")
                return self._receipt_from_row(existing, expected_server_id=server_id)

            self._validate_sources(connection, trip_id, notebook)
            receipt_id = str(uuid.uuid4())
            connection.execute(
                """INSERT INTO mobile_notebook_backups
                   (notebook_id,trip_id,revision,server_id,payload_json,payload_sha256,receipt_id,received_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (
                    notebook_id,
                    trip_id,
                    revision,
                    server_id,
                    payload_json,
                    payload_sha256,
                    receipt_id,
                    now,
                ),
            )
            row = connection.execute(
                "SELECT * FROM mobile_notebook_backups WHERE notebook_id=? AND revision=?",
                (notebook_id, revision),
            ).fetchone()
            if row is None:
                raise MobileNotebookInvalid("stored_receipt_missing")
            return self._receipt_from_row(row, expected_server_id=server_id)

    def get_receipt(
        self, *, trip_id: str, notebook_id: str, revision: int
    ) -> MobileNotebookReceipt:
        with closing(self.database.connect()) as connection:
            row = connection.execute(
                """SELECT b.*,i.server_id AS active_server_id
                   FROM mobile_notebook_backups b
                   JOIN server_identity i ON i.id=1
                   WHERE b.trip_id=? AND b.notebook_id=? AND b.revision=?""",
                (trip_id, notebook_id, revision),
            ).fetchone()
        if row is None:
            raise MobileNotebookNotFound("receipt_not_found")
        if row["server_id"] != row["active_server_id"]:
            raise MobileNotebookStoredInvalid("stored_server_id_mismatch")
        return self._receipt_from_row(row, expected_server_id=row["active_server_id"])

    def _validate_sources(self, connection, trip_id: str, notebook: MobileNotebook) -> None:
        for entry in notebook.entries:
            version_id = str(entry.source_trip_version_id)
            version = connection.execute(
                "SELECT trip_id,plan_hash FROM trip_versions WHERE id=?",
                (version_id,),
            ).fetchone()
            if version is None:
                raise MobileNotebookSourceMismatch("source_trip_version_not_found")
            if version["trip_id"] != trip_id or version["plan_hash"] != entry.source_plan_hash:
                raise MobileNotebookSourceMismatch("source_trip_version_mismatch")

            if entry.anchor.kind == "readiness":
                action = connection.execute(
                    """SELECT a.id
                       FROM readiness_actions a
                       JOIN readiness_runs r ON r.id=a.readiness_run_id
                       JOIN trip_versions v
                         ON v.id=r.trip_version_id AND v.trip_id=r.trip_id AND v.plan_hash=r.plan_hash
                       WHERE a.id=? AND r.trip_id=? AND r.trip_version_id=? AND r.plan_hash=?""",
                    (
                        entry.anchor.target_id,
                        trip_id,
                        version_id,
                        entry.source_plan_hash,
                    ),
                ).fetchone()
                if action is None:
                    raise MobileNotebookSourceMismatch("readiness_anchor_mismatch")

    def _receipt_from_row(self, row, *, expected_server_id: str) -> MobileNotebookReceipt:
        try:
            payload_json = row["payload_json"]
            payload_bytes = payload_json.encode("utf-8")
            payload_hash = hashlib.sha256(payload_bytes).hexdigest()
            if len(payload_bytes) > MAX_NOTEBOOK_PAYLOAD_BYTES:
                raise ValueError("stored_payload_too_large")
            if payload_hash != row["payload_sha256"]:
                raise ValueError("stored_payload_hash_mismatch")
            notebook = _parse_payload(payload_json)
            if (
                str(notebook.notebook_id) != row["notebook_id"]
                or str(notebook.trip_id) != row["trip_id"]
                or str(notebook.server_id) != row["server_id"]
                or notebook.revision != row["revision"]
                or row["server_id"] != expected_server_id
            ):
                raise ValueError("stored_payload_identity_mismatch")
            return MobileNotebookReceipt.model_validate(
                {
                    "schema_version": 1,
                    "receipt_id": row["receipt_id"],
                    "server_id": row["server_id"],
                    "trip_id": row["trip_id"],
                    "notebook_id": row["notebook_id"],
                    "revision": row["revision"],
                    "payload_sha256": row["payload_sha256"],
                    "received_at": row["received_at"],
                    "status": "stored",
                }
            )
        except (AttributeError, KeyError, MobileNotebookInvalid, TypeError, ValueError, ValidationError):
            raise MobileNotebookStoredInvalid("stored_notebook_corrupt") from None
