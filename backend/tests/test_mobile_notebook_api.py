from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import uuid

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.api.main import create_app
from app.config import Settings
from app.db import Database
from app.models.mobile_notebook import MobileNotebook
from app.models.schemas import TripPlan
from app.repositories.mobile_notebook_repository import (
    MobileNotebookRepository,
    MobileNotebookSessionInvalid,
)
from app.repositories.server_identity_repository import ServerIdentityRepository
from app.repositories.trip_repository import TripRepository


PASSWORD = "notebook-test-password"
HASH = "a" * 64


def _settings(data_dir: Path, *, mobile_enabled: bool = True) -> Settings:
    return Settings(
        _env_file=None,
        app_env="test",
        app_access_password=PASSWORD,
        mobile_enabled=mobile_enabled,
        app_data_dir=data_dir,
        job_worker_enabled=False,
        knowledge_worker_enabled=False,
        docs_enabled=False,
    )


def _source_fact_snapshot(database: Database) -> dict[str, tuple[int, str]]:
    with closing(database.connect()) as connection:
        tables = [
            row[0]
            for row in connection.execute(
                """SELECT name FROM sqlite_master
                   WHERE type='table' AND (name='trip_versions' OR name LIKE 'readiness_%' OR name LIKE 'ticket_%')
                   ORDER BY name"""
            )
        ]
        result = {}
        for table in tables:
            rows = [dict(row) for row in connection.execute(f'SELECT * FROM "{table}" ORDER BY rowid')]
            encoded = json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            result[table] = (len(rows), hashlib.sha256(encoded.encode("utf-8")).hexdigest())
        return result


@contextmanager
def mobile_client(data_dir: Path):
    with TestClient(create_app(_settings(data_dir))) as client:
        trip_id = client.app.state.trip_repository.save(
            TripPlan(
                city="杭州",
                start_date="2026-09-01",
                end_date="2026-09-01",
                days=[],
                overall_suggestions="mobile notebook fixture",
            )
        )
        with closing(client.app.state.database.connect()) as connection:
            version = dict(
                connection.execute(
                    "SELECT id,plan_hash FROM trip_versions WHERE trip_id=?", (trip_id,)
                ).fetchone()
            )
        connected = client.post("/api/mobile/connect", json={"password": PASSWORD})
        assert connected.status_code == 200
        yield client, trip_id, version["id"], version["plan_hash"], connected.json()


def notebook_object(
    trip_id: str,
    version_id: str,
    plan_hash: str,
    server_id: str,
    *,
    notebook_id: str | None = None,
    revision: int = 1,
    entries: list[dict] | None = None,
) -> dict:
    return {
        "schema_version": 1,
        "notebook_id": notebook_id or str(uuid.uuid4()),
        "server_id": server_id,
        "trip_id": trip_id,
        "revision": revision,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "entries": entries or [],
    }


def entry_object(
    trip_id: str,
    version_id: str,
    plan_hash: str,
    *,
    kind: str = "todo",
    target_kind: str = "trip",
    target_id: str | None = None,
    revision: int = 1,
    text: str = "个人记录",
    completed: bool = False,
    deleted: bool = False,
) -> dict:
    return {
        "id": str(uuid.uuid4()),
        "kind": kind,
        "text": text,
        "completed": completed,
        "deleted": deleted,
        "revision": revision,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "source_trip_version_id": version_id,
        "source_plan_hash": plan_hash,
        "anchor": {
            "kind": target_kind,
            "target_id": target_id or trip_id,
            "label": "杭州行程",
        },
    }


def wire_body(notebook: dict, *, payload_json: str | None = None) -> bytes:
    payload = payload_json or json.dumps(notebook, ensure_ascii=False, separators=(",", ":"))
    return json.dumps(
        {
            "schema_version": 1,
            "payload_json": payload,
            "payload_sha256": hashlib.sha256(payload.encode("utf-8")).hexdigest(),
        },
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")


def post_notebook(client, trip_id, notebook, connected, *, revision: int | None = None, body=None):
    notebook_id = notebook["notebook_id"]
    revision = revision if revision is not None else notebook["revision"]
    return client.post(
        f"/api/mobile/trips/{trip_id}/notebooks/{notebook_id}/revisions/{revision}",
        content=body if body is not None else wire_body(notebook),
        headers={
            "Authorization": f"Bearer {connected['access_token']}",
            "Content-Type": "application/json",
        },
    )


def test_notebook_persists_immutable_receipt_and_retries_exact_revision(tmp_path: Path):
    with mobile_client(tmp_path) as (client, trip_id, version_id, plan_hash, connected):
        notebook = notebook_object(
            trip_id,
            version_id,
            plan_hash,
            connected["server_id"],
            entries=[entry_object(trip_id, version_id, plan_hash)],
        )
        first = post_notebook(client, trip_id, notebook, connected)
        assert first.status_code == 200
        receipt = first.json()
        assert set(receipt) == {
            "schema_version", "receipt_id", "server_id", "trip_id", "notebook_id",
            "revision", "payload_sha256", "received_at", "status",
        }
        assert receipt["status"] == "stored"
        assert receipt["payload_sha256"] == hashlib.sha256(
            json.dumps(notebook, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        assert first.headers["cache-control"] == "no-store"

        retry = post_notebook(client, trip_id, notebook, connected)
        assert retry.status_code == 200
        assert retry.json() == receipt
        fetched = client.get(
            f"/api/mobile/trips/{trip_id}/notebooks/{notebook['notebook_id']}/revisions/1/receipt",
            headers={"Authorization": f"Bearer {connected['access_token']}"},
        )
        assert fetched.status_code == 200
        assert fetched.json() == receipt
        missing_receipt = client.get(
            f"/api/mobile/trips/{trip_id}/notebooks/{notebook['notebook_id']}/revisions/2/receipt",
            headers={"Authorization": f"Bearer {connected['access_token']}"},
        )
        assert missing_receipt.status_code == 404
        assert missing_receipt.json()["detail"]["error_code"] == "mobile_notebook_not_found"
        with closing(client.app.state.database.connect()) as connection:
            assert connection.execute("SELECT COUNT(*) FROM mobile_notebook_backups").fetchone()[0] == 1

        changed = {**notebook, "updated_at": datetime.now(timezone.utc).isoformat()}
        conflict = post_notebook(client, trip_id, changed, connected)
        assert conflict.status_code == 409
        assert conflict.json()["detail"]["error_code"] == "mobile_notebook_conflict"
        assert notebook["notebook_id"] not in conflict.text


def test_old_revision_is_stored_without_overwriting_newer_revision(tmp_path: Path):
    with mobile_client(tmp_path) as (client, trip_id, version_id, plan_hash, connected):
        notebook_id = str(uuid.uuid4())
        newer = notebook_object(
            trip_id, version_id, plan_hash, connected["server_id"], notebook_id=notebook_id, revision=2,
            entries=[entry_object(trip_id, version_id, plan_hash, revision=2, text="new")],
        )
        older = notebook_object(
            trip_id, version_id, plan_hash, connected["server_id"], notebook_id=notebook_id, revision=1,
            entries=[entry_object(trip_id, version_id, plan_hash, text="old")],
        )
        assert post_notebook(client, trip_id, newer, connected).status_code == 200
        assert post_notebook(client, trip_id, older, connected).status_code == 200
        with closing(client.app.state.database.connect()) as connection:
            rows = connection.execute(
                "SELECT revision,payload_json FROM mobile_notebook_backups WHERE notebook_id=? ORDER BY revision",
                (notebook_id,),
            ).fetchall()
        assert [row["revision"] for row in rows] == [1, 2]
        assert json.loads(rows[1]["payload_json"])["entries"][0]["text"] == "new"


def test_readiness_anchor_requires_exact_source_and_valid_member_is_stored(tmp_path: Path):
    with mobile_client(tmp_path) as (client, trip_id, version_id, plan_hash, connected):
        db = client.app.state.database
        run_id = str(uuid.uuid4())
        action_id = str(uuid.uuid4())
        now = datetime.now(timezone.utc).isoformat()
        with db.transaction() as connection:
            connection.execute(
                """INSERT INTO readiness_runs
                   (id,trip_id,trip_version_id,trip_version_no,plan_hash,producer_versions_json,
                    config_snapshot,status,idempotency_key_hash,request_hash,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (run_id, trip_id, version_id, 1, plan_hash, "{}", "{}", "ready", "key", "hash", now, now),
            )
            connection.execute(
                """INSERT INTO readiness_actions
                   (id,readiness_run_id,action_key,origin,domain,action_type,target_kind,target_pointer,
                    target_label,target_hash,title,description,severity,deadline_kind,materials_json,
                    source_rule,source_rule_version,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (action_id, run_id, "prepare", "system", "manual", "other", "manual", "manual",
                 "材料", HASH, "准备材料", "说明", "info", "none", "[]", "test", "1", now),
            )
            ticket_run_id = str(uuid.uuid4())
            ticket_item_id = str(uuid.uuid4())
            connection.execute(
                """INSERT INTO ticket_runs
                   (id,trip_id,trip_version_id,trip_version_no,plan_hash,config_snapshot,
                    provider_budget_json,extractor_version,rules_version,status,idempotency_key_hash,
                    request_hash,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (ticket_run_id, trip_id, version_id, 1, plan_hash, "{}", "{}", "test", "1",
                 "ready", "ticket-key", "ticket-hash", now, now),
            )
            connection.execute(
                """INSERT INTO ticket_items
                   (id,run_id,target_pointer,target_label,target_hash,visit_date,requirement,
                    real_name_status,release_rule_json,materials_json,status,checked_at,item_version)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (ticket_item_id, ticket_run_id, "day-1-1", "景点", HASH, "2026-09-01", "unknown",
                 "unknown", "{}", "[]", "unknown", now, 1),
            )

        facts_before = _source_fact_snapshot(db)
        valid = notebook_object(
            trip_id, version_id, plan_hash, connected["server_id"],
            entries=[entry_object(
                trip_id, version_id, plan_hash, target_kind="readiness", target_id=action_id,
            )],
        )
        assert post_notebook(client, trip_id, valid, connected).status_code == 200
        assert _source_fact_snapshot(db) == facts_before

        wrong = notebook_object(
            trip_id, version_id, plan_hash, connected["server_id"],
            entries=[entry_object(
                trip_id, version_id, plan_hash, target_kind="readiness", target_id=str(uuid.uuid4()),
            )],
        )
        response = post_notebook(client, trip_id, wrong, connected)
        assert response.status_code == 409
        assert response.json()["detail"]["error_code"] == "mobile_notebook_source_mismatch"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda obj: obj.update(revision=True),
        lambda obj: obj.update(revision="1"),
        lambda obj: obj.update(updated_at=123),
        lambda obj: obj.update(updated_at="123"),
        lambda obj: obj["entries"][0].update(completed="false"),
        lambda obj: obj["entries"][0].update(revision=True),
    ],
)
def test_model_rejects_json_type_coercion(tmp_path: Path, mutate):
    with mobile_client(tmp_path) as (_client, trip_id, version_id, plan_hash, connected):
        obj = notebook_object(
            trip_id,
            version_id,
            plan_hash,
            connected["server_id"],
            entries=[entry_object(trip_id, version_id, plan_hash)],
        )
        mutate(obj)
        with pytest.raises(ValidationError):
            MobileNotebook.model_validate(obj)


def test_model_rejects_duplicate_entry_ids_and_active_readiness_anchor(tmp_path: Path):
    with mobile_client(tmp_path) as (_client, trip_id, version_id, plan_hash, connected):
        entry = entry_object(trip_id, version_id, plan_hash)
        duplicate_id = {**entry, "text": "different"}
        duplicate_ids = notebook_object(
            trip_id, version_id, plan_hash, connected["server_id"], entries=[entry, duplicate_id]
        )
        with pytest.raises(ValidationError):
            MobileNotebook.model_validate(duplicate_ids)

        readiness_a = entry_object(
            trip_id, version_id, plan_hash, target_kind="readiness", target_id="action-1"
        )
        readiness_b = entry_object(
            trip_id, version_id, plan_hash, target_kind="readiness", target_id="action-1"
        )
        duplicate_anchors = notebook_object(
            trip_id, version_id, plan_hash, connected["server_id"], entries=[readiness_a, readiness_b]
        )
        with pytest.raises(ValidationError):
            MobileNotebook.model_validate(duplicate_anchors)

        readiness_b["deleted"] = True
        deleted_duplicate = notebook_object(
            trip_id, version_id, plan_hash, connected["server_id"], entries=[readiness_a, readiness_b]
        )
        assert MobileNotebook.model_validate(deleted_duplicate)


def test_duplicate_json_keys_hash_mismatch_and_wrong_server_are_rejected(tmp_path: Path):
    with mobile_client(tmp_path) as (client, trip_id, version_id, plan_hash, connected):
        notebook = notebook_object(trip_id, version_id, plan_hash, connected["server_id"])
        payload = json.dumps(notebook, separators=(",", ":"))
        duplicate_inner = '{"schema_version":1,"schema_version":1,' + payload[1:]
        duplicate_response = post_notebook(
            client, trip_id, notebook, connected, body=wire_body(notebook, payload_json=duplicate_inner)
        )
        assert duplicate_response.status_code == 400
        assert duplicate_response.json()["detail"]["error_code"] == "mobile_notebook_invalid"

        duplicate_outer = json.dumps(
            {
                "schema_version": 1,
                "payload_json": payload,
                "payload_sha256": hashlib.sha256(payload.encode()).hexdigest(),
            },
            separators=(",", ":"),
        )
        duplicate_outer = duplicate_outer.replace(
            '"schema_version":1,', '"schema_version":1,"schema_version":1,', 1
        )
        outer_response = post_notebook(
            client, trip_id, notebook, connected, body=duplicate_outer.encode()
        )
        assert outer_response.status_code == 400

        good = wire_body(notebook)
        bad_hash = good.replace(b'"payload_sha256":"', b'"payload_sha256":"b', 1)
        assert post_notebook(client, trip_id, notebook, connected, body=bad_hash).status_code == 400

        wrong_server = {**notebook, "server_id": str(uuid.uuid4())}
        response = post_notebook(client, trip_id, wrong_server, connected)
        assert response.status_code == 409
        assert response.json()["detail"]["error_code"] == "mobile_server_mismatch"


def test_payload_and_chunked_http_body_limits(tmp_path: Path):
    from app.models.mobile_notebook import MAX_NOTEBOOK_PAYLOAD_BYTES
    from app.api.routes.mobile_notebooks import MAX_RAW_BODY_BYTES

    with mobile_client(tmp_path) as (client, trip_id, version_id, plan_hash, connected):
        notebook = notebook_object(trip_id, version_id, plan_hash, connected["server_id"])
        bulky_entries = [
            entry_object(trip_id, version_id, plan_hash, text="x" * 4000)
            for _ in range(280)
        ]
        bulky = {**notebook, "entries": bulky_entries}
        payload = json.dumps(bulky, ensure_ascii=False, separators=(",", ":"))
        assert len(payload.encode("utf-8")) > MAX_NOTEBOOK_PAYLOAD_BYTES
        payload_too_large = post_notebook(
            client, trip_id, bulky, connected, body=wire_body(bulky, payload_json=payload)
        )
        assert payload_too_large.status_code == 413
        assert payload_too_large.json()["detail"]["error_code"] == "mobile_notebook_too_large"

        chunks = iter([b" " * MAX_RAW_BODY_BYTES, b"x"])
        raw_too_large = client.post(
            f"/api/mobile/trips/{trip_id}/notebooks/{notebook['notebook_id']}/revisions/1",
            content=chunks,
            headers={
                "Authorization": f"Bearer {connected['access_token']}",
                "Content-Type": "application/json",
            },
        )
        assert raw_too_large.status_code == 413
        assert raw_too_large.json()["detail"]["error_code"] == "mobile_notebook_too_large"


def test_disabled_cookie_expired_and_revoked_sessions_cannot_write(tmp_path: Path):
    disabled = TestClient(create_app(_settings(tmp_path / "disabled", mobile_enabled=False)))
    with disabled:
        response = disabled.post("/api/mobile/connect", json={"password": PASSWORD})
        assert response.status_code == 503
        assert response.json()["detail"]["error_code"] == "mobile_disabled"
        disabled_receipt = disabled.get(
            f"/api/mobile/trips/{uuid.uuid4()}/notebooks/{uuid.uuid4()}/revisions/1/receipt"
        )
        assert disabled_receipt.status_code == 503
        assert disabled_receipt.json()["detail"]["error_code"] == "mobile_disabled"

    with mobile_client(tmp_path / "normal") as (client, trip_id, version_id, plan_hash, connected):
        notebook = notebook_object(trip_id, version_id, plan_hash, connected["server_id"])
        assert client.post("/api/auth/login", json={"password": PASSWORD}).status_code == 200
        cookie_only = client.post(
            f"/api/mobile/trips/{trip_id}/notebooks/{notebook['notebook_id']}/revisions/1",
            content=b"not read before auth",
        )
        assert cookie_only.status_code == 401
        cookie_receipt = client.get(
            f"/api/mobile/trips/{trip_id}/notebooks/{notebook['notebook_id']}/revisions/1/receipt"
        )
        assert cookie_receipt.status_code == 401

        raw_token = connected["access_token"]
        token_hash = hashlib.sha256(
            b"trip-planner/mobile-bearer/v1\0" + raw_token.encode("utf-8")
        ).hexdigest()
        with client.app.state.database.transaction() as connection:
            connection.execute(
                "UPDATE sessions SET expires_at=? WHERE token_hash=?",
                ("2000-01-01T00:00:00+00:00", client.app.state.session_repository.storage_hash(token_hash)),
            )
        expired = post_notebook(client, trip_id, notebook, connected)
        assert expired.status_code == 401
        assert expired.json()["detail"]["error_code"] == "mobile_session_invalid"
        expired_receipt = client.get(
            f"/api/mobile/trips/{trip_id}/notebooks/{notebook['notebook_id']}/revisions/1/receipt",
            headers={"Authorization": f"Bearer {raw_token}"},
        )
        assert expired_receipt.status_code == 401


def test_source_version_missing_or_hash_mismatch_uses_source_mismatch(tmp_path: Path):
    with mobile_client(tmp_path) as (client, trip_id, version_id, plan_hash, connected):
        wrong_hash = notebook_object(
            trip_id,
            version_id,
            plan_hash,
            connected["server_id"],
            entries=[entry_object(trip_id, version_id, "b" * 64)],
        )
        response = post_notebook(client, trip_id, wrong_hash, connected)
        assert response.status_code == 409
        assert response.json()["detail"]["error_code"] == "mobile_notebook_source_mismatch"


def test_notebook_id_binding_and_entry_cross_trip_source_are_rejected(tmp_path: Path):
    with mobile_client(tmp_path) as (client, trip_id, version_id, plan_hash, connected):
        second_trip_id = client.app.state.trip_repository.save(
            TripPlan(
                city="南京", start_date="2026-09-02", end_date="2026-09-02", days=[],
                overall_suggestions="second trip",
            )
        )
        with closing(client.app.state.database.connect()) as connection:
            second_version = dict(
                connection.execute(
                    "SELECT id,plan_hash FROM trip_versions WHERE trip_id=?", (second_trip_id,)
                ).fetchone()
            )

        notebook_id = str(uuid.uuid4())
        first = notebook_object(
            trip_id, version_id, plan_hash, connected["server_id"], notebook_id=notebook_id
        )
        assert post_notebook(client, trip_id, first, connected).status_code == 200

        rebound = notebook_object(
            second_trip_id, second_version["id"], second_version["plan_hash"],
            connected["server_id"], notebook_id=notebook_id,
        )
        response = post_notebook(client, second_trip_id, rebound, connected)
        assert response.status_code == 409
        assert response.json()["detail"]["error_code"] == "mobile_notebook_conflict"

        cross_trip_source = notebook_object(
            trip_id,
            version_id,
            plan_hash,
            connected["server_id"],
            entries=[entry_object(trip_id, second_version["id"], second_version["plan_hash"])],
        )
        response = post_notebook(client, trip_id, cross_trip_source, connected)
        assert response.status_code == 409
        assert response.json()["detail"]["error_code"] == "mobile_notebook_source_mismatch"


def test_corrupted_persisted_payload_returns_safe_500_from_receipt(tmp_path: Path):
    with mobile_client(tmp_path) as (client, trip_id, version_id, plan_hash, connected):
        notebook = notebook_object(trip_id, version_id, plan_hash, connected["server_id"])
        assert post_notebook(client, trip_id, notebook, connected).status_code == 200
        invalid_payload = "{}"
        with client.app.state.database.transaction() as connection:
            connection.execute("DROP TRIGGER mobile_notebook_backups_no_update")
            connection.execute(
                "UPDATE mobile_notebook_backups SET payload_json=?,payload_sha256=? WHERE notebook_id=? AND revision=1",
                (
                    invalid_payload,
                    hashlib.sha256(invalid_payload.encode("utf-8")).hexdigest(),
                    notebook["notebook_id"],
                ),
            )
        response = client.get(
            f"/api/mobile/trips/{trip_id}/notebooks/{notebook['notebook_id']}/revisions/1/receipt",
            headers={"Authorization": f"Bearer {connected['access_token']}"},
        )
        assert response.status_code == 500
        assert response.json()["detail"]["error_code"] == "mobile_notebook_invalid"
        assert response.headers["cache-control"] == "no-store"
        assert "{}" not in response.text

        missing_version = notebook_object(
            trip_id,
            str(uuid.uuid4()),
            plan_hash,
            connected["server_id"],
            entries=[entry_object(trip_id, str(uuid.uuid4()), plan_hash)],
        )
        # Use one consistent, well-formed but nonexistent source UUID.
        missing_version["entries"][0]["source_trip_version_id"] = missing_version["trip_id"]
        response = post_notebook(client, trip_id, missing_version, connected)
        assert response.status_code == 409
        assert response.json()["detail"]["error_code"] == "mobile_notebook_source_mismatch"


def test_session_revocation_between_preflight_and_write_is_rechecked(tmp_path: Path, monkeypatch):
    with mobile_client(tmp_path) as (client, trip_id, version_id, plan_hash, connected):
        notebook = notebook_object(trip_id, version_id, plan_hash, connected["server_id"])
        repository = client.app.state.session_repository
        original_get_valid = repository.get_valid
        revoked = False

        def get_valid_then_revoke(token_hash, now):
            nonlocal revoked
            result = original_get_valid(token_hash, now)
            if result is not None and not revoked:
                revoked = True
                repository.revoke(token_hash)
            return result

        monkeypatch.setattr(repository, "get_valid", get_valid_then_revoke)
        response = post_notebook(client, trip_id, notebook, connected)
        assert response.status_code == 401
        assert response.json()["detail"]["error_code"] == "mobile_session_invalid"
        with closing(client.app.state.database.connect()) as connection:
            assert connection.execute("SELECT COUNT(*) FROM mobile_notebook_backups").fetchone()[0] == 0


def test_concurrent_same_revision_writes_return_one_persistent_receipt(tmp_path: Path):
    with mobile_client(tmp_path) as (client, trip_id, version_id, plan_hash, connected):
        notebook = notebook_object(
            trip_id, version_id, plan_hash, connected["server_id"],
            entries=[entry_object(trip_id, version_id, plan_hash)],
        )
        with ThreadPoolExecutor(max_workers=6) as pool:
            responses = list(
                pool.map(lambda _: post_notebook(client, trip_id, notebook, connected), range(6))
            )
        assert [response.status_code for response in responses] == [200] * 6
        receipts = [response.json() for response in responses]
        assert len({receipt["receipt_id"] for receipt in receipts}) == 1
        assert len({receipt["received_at"] for receipt in receipts}) == 1
        with closing(client.app.state.database.connect()) as connection:
            assert connection.execute("SELECT COUNT(*) FROM mobile_notebook_backups").fetchone()[0] == 1


def test_receipt_survives_database_backup_restore_and_trip_cleanup_cascades(tmp_path: Path):
    from scripts.backup_project import create, restore, verify

    source = tmp_path / "source-data"
    with mobile_client(source) as (client, trip_id, version_id, plan_hash, connected):
        notebook = notebook_object(trip_id, version_id, plan_hash, connected["server_id"])
        response = post_notebook(client, trip_id, notebook, connected)
        assert response.status_code == 200
        receipt = response.json()
        original_db = client.app.state.database.path

    backup = tmp_path / "backup"
    manifest = create(original_db, backup)
    assert manifest["database_name"] == "trip_planner.sqlite3"
    assert verify(backup)["files"] == manifest["files"]
    restored_dir = tmp_path / "restored"
    restore(backup, restored_dir)
    with TestClient(create_app(_settings(restored_dir))) as restored:
        reconnected = restored.post("/api/mobile/connect", json={"password": PASSWORD})
        assert reconnected.status_code == 200
        fetched = restored.get(
            f"/api/mobile/trips/{trip_id}/notebooks/{notebook['notebook_id']}/revisions/1/receipt",
            headers={"Authorization": f"Bearer {reconnected.json()['access_token']}"},
        )
        assert fetched.status_code == 200
        assert fetched.json() == receipt
        with restored.app.state.database.transaction() as connection:
            connection.execute("DELETE FROM trips WHERE id=?", (trip_id,))
        with closing(restored.app.state.database.connect()) as connection:
            assert connection.execute("SELECT COUNT(*) FROM mobile_notebook_backups").fetchone()[0] == 0


def test_migration_24_to_25_preserves_existing_trip_session_and_identity(tmp_path: Path, monkeypatch):
    import app.db as db_module

    migrations = db_module.MIGRATIONS
    latest = db_module.LATEST_SCHEMA_VERSION
    monkeypatch.setattr(db_module, "MIGRATIONS", migrations[:24])
    monkeypatch.setattr(db_module, "LATEST_SCHEMA_VERSION", 24)
    database = Database(tmp_path)
    database.initialize()
    trip_id = TripRepository(database).save(
        TripPlan(
            city="苏州", start_date="2026-10-01", end_date="2026-10-01", days=[],
            overall_suggestions="m25 preservation",
        )
    )
    server_id = ServerIdentityRepository(database).get_or_create()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO sessions(token_hash,created_at,expires_at,last_seen_at) VALUES(?,?,?,?)",
            ("web-hash-before-m25", "2026-01-01", "2027-01-01", "2026-01-01"),
        )
        before_version = dict(
            connection.execute("SELECT * FROM trip_versions WHERE trip_id=?", (trip_id,)).fetchone()
        )
    monkeypatch.setattr(db_module, "MIGRATIONS", migrations)
    monkeypatch.setattr(db_module, "LATEST_SCHEMA_VERSION", latest)
    database.initialize()
    with closing(database.connect()) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == latest
        after_version = dict(
            connection.execute("SELECT * FROM trip_versions WHERE trip_id=?", (trip_id,)).fetchone()
        )
        assert after_version == before_version
        assert connection.execute(
            "SELECT token_hash FROM sessions WHERE token_hash='web-hash-before-m25'"
        ).fetchone()[0] == "web-hash-before-m25"
        assert connection.execute("SELECT server_id FROM server_identity WHERE id=1").fetchone()[0] == server_id
        assert connection.execute("SELECT COUNT(*) FROM mobile_notebook_backups").fetchone()[0] == 0


def test_repository_rechecks_revoked_session_even_when_called_directly(tmp_path: Path):
    with mobile_client(tmp_path) as (client, trip_id, version_id, plan_hash, connected):
        token = connected["access_token"]
        token_hash = hashlib.sha256(b"trip-planner/mobile-bearer/v1\0" + token.encode()).hexdigest()
        client.app.state.session_repository.revoke(token_hash)
        notebook_data = notebook_object(trip_id, version_id, plan_hash, connected["server_id"])
        raw_payload = json.dumps(notebook_data, separators=(",", ":"))
        notebook = MobileNotebook.model_validate(notebook_data)
        with pytest.raises(MobileNotebookSessionInvalid):
            MobileNotebookRepository(client.app.state.database).store_revision(
                token_hash=client.app.state.session_repository.storage_hash(token_hash),
                trip_id=trip_id,
                notebook_id=notebook_data["notebook_id"],
                revision=1,
                notebook=notebook,
                payload_json=raw_payload,
                payload_sha256=hashlib.sha256(raw_payload.encode()).hexdigest(),
            )
