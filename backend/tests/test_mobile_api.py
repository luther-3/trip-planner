from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from app.api.main import create_app
from app.config import Settings
from app.db import Database
from app.models.schemas import TripPlan
from app.repositories.server_identity_repository import ServerIdentityRepository
from app.repositories.trip_repository import TripRepository


def make_client(
    data_dir: Path,
    *,
    enabled: bool = True,
    password: str = "shared-password",
    session_days: int = 7,
) -> TestClient:
    settings = Settings(
        _env_file=None,
        app_env="test",
        app_access_password=password,
        app_session_days=session_days,
        mobile_enabled=enabled,
        app_data_dir=data_dir,
        job_worker_enabled=False,
        knowledge_worker_enabled=False,
    )
    return TestClient(create_app(settings))


def mobile_error(response, status_code: int, code: str) -> None:
    assert response.status_code == status_code
    assert response.json()["detail"]["error_code"] == code


def test_mobile_routes_are_disabled_by_default(tmp_path: Path) -> None:
    assert Settings(_env_file=None, app_data_dir=tmp_path).mobile_enabled is False
    with make_client(tmp_path, enabled=False) as client:
        mobile_error(
            client.post("/api/mobile/connect", json={"password": "shared-password"}),
            503,
            "mobile_disabled",
        )
        mobile_error(client.get("/api/mobile/session"), 503, "mobile_disabled")
        mobile_error(client.post("/api/mobile/disconnect"), 503, "mobile_disabled")


def test_connect_session_disconnect_uses_separate_hash_namespace_and_no_cookie(
    tmp_path: Path,
) -> None:
    with make_client(tmp_path) as client:
        response = client.post("/api/mobile/connect", json={"password": "shared-password"})
        assert response.status_code == 200
        assert "set-cookie" not in response.headers
        assert response.headers["cache-control"] == "no-store"
        connected = response.json()
        assert set(connected) == {"server_id", "protocol_version", "access_token", "expires_at"}
        assert connected["protocol_version"] == 1
        raw_token = connected["access_token"]
        assert raw_token

        current = client.get(
            "/api/mobile/session", headers={"Authorization": f"Bearer {raw_token}"}
        )
        assert current.status_code == 200
        assert current.json() == {
            "server_id": connected["server_id"],
            "protocol_version": 1,
            "expires_at": connected["expires_at"],
        }
        assert "access_token" not in current.json()

        expected_hash = hashlib.sha256(
            b"trip-planner/mobile-bearer/v1\0" + raw_token.encode("utf-8")
        ).hexdigest()
        with sqlite3.connect(tmp_path / "trip_planner.sqlite3") as connection:
            stored_hashes = [row[0] for row in connection.execute("SELECT token_hash FROM sessions")]
        assert stored_hashes == [client.app.state.session_repository.storage_hash(expected_hash)]
        assert raw_token not in stored_hashes[0]
        assert hashlib.sha256(raw_token.encode("utf-8")).hexdigest() not in stored_hashes[0]

        disconnected = client.post(
            "/api/mobile/disconnect", headers={"Authorization": f"Bearer {raw_token}"}
        )
        assert disconnected.status_code == 200
        assert disconnected.json() == {"disconnected": True}
        mobile_error(
            client.get("/api/mobile/session", headers={"Authorization": f"Bearer {raw_token}"}),
            401,
            "mobile_session_invalid",
        )


def test_mobile_authentication_rejects_missing_wrong_and_expired_tokens(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        mobile_error(client.get("/api/mobile/session"), 401, "mobile_session_invalid")
        mobile_error(
            client.get("/api/mobile/session", headers={"Authorization": "Basic abc"}),
            401,
            "mobile_session_invalid",
        )
        connected = client.post(
            "/api/mobile/connect", json={"password": "shared-password"}
        ).json()
        token = connected["access_token"]
        with sqlite3.connect(tmp_path / "trip_planner.sqlite3") as connection:
            connection.execute(
                "UPDATE sessions SET expires_at=? WHERE token_hash=?",
                (
                    (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),
                    client.app.state.session_repository.storage_hash(
                        hashlib.sha256(b"trip-planner/mobile-bearer/v1\0" + token.encode()).hexdigest()
                    ),
                ),
            )
            connection.commit()
        mobile_error(
            client.get("/api/mobile/session", headers={"Authorization": f"Bearer {token}"}),
            401,
            "mobile_session_invalid",
        )
        mobile_error(
            client.post("/api/mobile/disconnect", headers={"Authorization": f"Bearer {token}"}),
            401,
            "mobile_session_invalid",
        )


def test_mobile_password_failures_share_login_rate_limit(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        for _ in range(4):
            assert client.post("/api/auth/login", json={"password": "wrong"}).status_code == 401
        mobile_error(
            client.post("/api/mobile/connect", json={"password": "wrong"}),
            401,
            "mobile_auth_failed",
        )
        mobile_error(
            client.post("/api/mobile/connect", json={"password": "shared-password"}),
            429,
            "mobile_rate_limited",
        )


def test_unicode_shared_password_works_and_fails_normally_for_web_and_mobile(
    tmp_path: Path,
) -> None:
    shared_password = "旅行共享密码🔐"
    wrong_password = "完全不同的密码🙂"
    with make_client(tmp_path, password=shared_password) as client:
        connected = client.post(
            "/api/mobile/connect", json={"password": shared_password}
        )
        assert connected.status_code == 200

        logged_in = client.post("/api/auth/login", json={"password": shared_password})
        assert logged_in.status_code == 200

        mobile_failure = client.post(
            "/api/mobile/connect", json={"password": wrong_password}
        )
        mobile_error(mobile_failure, 401, "mobile_auth_failed")
        web_failure = client.post("/api/auth/login", json={"password": wrong_password})
        assert web_failure.status_code == 401
        assert web_failure.json()["detail"] == "密码错误"

        bad_field = client.post(
            "/api/mobile/connect",
            json={"password": shared_password, "expected_serverid": connected.json()["server_id"]},
        )
        assert bad_field.status_code == 422


def test_wrong_server_identity_does_not_create_a_session_and_identity_survives_restart(
    tmp_path: Path,
) -> None:
    with make_client(tmp_path) as first_client:
        first = first_client.post(
            "/api/mobile/connect", json={"password": "shared-password"}
        ).json()
        with sqlite3.connect(tmp_path / "trip_planner.sqlite3") as connection:
            before = connection.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        mobile_error(
            first_client.post(
                "/api/mobile/connect",
                json={"password": "shared-password", "expected_server_id": "not-this-server"},
            ),
            409,
            "mobile_server_mismatch",
        )
        with sqlite3.connect(tmp_path / "trip_planner.sqlite3") as connection:
            after = connection.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        assert after == before

    with make_client(tmp_path) as restarted_client:
        restarted = restarted_client.post(
            "/api/mobile/connect",
            json={"password": "shared-password", "expected_server_id": first["server_id"]},
        )
        assert restarted.status_code == 200
        assert restarted.json()["server_id"] == first["server_id"]


def test_password_rotation_revokes_both_sessions_and_never_resurrects_them(tmp_path: Path) -> None:
    password = "测试口令-A"
    replacement = "测试口令-B"
    database = Database(tmp_path)
    database.initialize()
    identity = ServerIdentityRepository(database).get_or_create()
    trip_id = TripRepository(database).save(TripPlan(
        city="杭州", start_date="2026-09-01", end_date="2026-09-01", days=[],
        overall_suggestions="session migration fixture",
    ))
    # This is a still-valid cookie from an unbound, pre-upgrade database.
    with database.transaction() as connection:
        before = dict(connection.execute("SELECT * FROM trips WHERE id=?", (trip_id,)).fetchone())
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        connection.execute(
            "INSERT INTO sessions(token_hash,created_at,expires_at,last_seen_at) VALUES(?,?,?,?)",
            (hashlib.sha256(b"legacy-cookie").hexdigest(), "2020", "9999", "2020"),
        )

    with make_client(tmp_path, password=password) as first:
        first.cookies.set("trip_session", "legacy-cookie")
        assert first.get("/api/auth/session").status_code == 401
        first.cookies.clear()
        assert first.post("/api/auth/login", json={"password": password}).status_code == 200
        cookie = first.cookies.get("trip_session")
        token = first.post("/api/mobile/connect", json={"password": password}).json()["access_token"]
        bearer = {"Authorization": f"Bearer {token}"}

    with make_client(tmp_path, password=password) as same:
        same.cookies.set("trip_session", cookie)
        assert same.get("/api/auth/session").status_code == 200
        assert same.get("/api/mobile/session", headers=bearer).json()["server_id"] == identity

    with make_client(tmp_path, password=replacement) as changed:
        changed.cookies.set("trip_session", cookie)
        assert changed.get("/api/auth/session").status_code == 401
        mobile_error(changed.get("/api/mobile/session", headers=bearer), 401, "mobile_session_invalid")
        with closing(database.connect()) as connection:
            assert connection.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
        for path in ("/api/auth/login", "/api/mobile/connect"):
            assert changed.post(path, json={"password": password}).status_code == 401
            assert changed.post(path, json={"password": replacement}).status_code == 200

    with make_client(tmp_path, password=password) as reverted:
        reverted.cookies.set("trip_session", cookie)
        assert reverted.get("/api/auth/session").status_code == 401
        mobile_error(reverted.get("/api/mobile/session", headers=bearer), 401, "mobile_session_invalid")
        assert reverted.app.state.mobile_server_id == identity
        with closing(database.connect()) as connection:
            assert connection.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
            assert connection.execute("PRAGMA user_version").fetchone()[0] == version
            assert dict(connection.execute("SELECT * FROM trips WHERE id=?", (trip_id,)).fetchone()) == before
            assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert not connection.execute("PRAGMA foreign_key_check").fetchall()


def test_mobile_bearer_and_web_cookie_cannot_cross_authenticate(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        mobile_token = client.post(
            "/api/mobile/connect", json={"password": "shared-password"}
        ).json()["access_token"]

        # The mobile token is not a valid cookie for legacy business routes.
        client.cookies.set("trip_session", mobile_token)
        business = client.get("/api/trip/health")
        assert business.status_code == 401
        client.cookies.delete("trip_session")
        mobile_as_web_bearer = client.post(
            "/api/trip/plan",
            json={},
            headers={
                "Origin": "http://testserver",
                "Authorization": f"Bearer {mobile_token}",
            },
        )
        assert mobile_as_web_bearer.status_code == 401

        assert client.post("/api/auth/login", json={"password": "shared-password"}).status_code == 200
        web_token = client.cookies.get("trip_session")
        assert web_token
        # A web cookie is not a mobile Bearer credential.
        web_as_mobile_bearer = client.get(
            "/api/mobile/session", headers={"Authorization": f"Bearer {web_token}"}
        )
        mobile_error(web_as_mobile_bearer, 401, "mobile_session_invalid")
        # Nor does the cookie alone authenticate the mobile endpoint.
        mobile_error(client.get("/api/mobile/session"), 401, "mobile_session_invalid")

        # Cookie-authenticated writes still require the legacy same-origin guard.
        cross_origin = client.post(
            "/api/trip/plan", json={}, headers={"Origin": "https://evil.example"}
        )
        assert cross_origin.status_code == 403


def test_migration_24_preserves_existing_trip_and_session_rows(tmp_path: Path, monkeypatch) -> None:
    import app.db as db_module

    migrations = db_module.MIGRATIONS
    latest = db_module.LATEST_SCHEMA_VERSION
    monkeypatch.setattr(db_module, "MIGRATIONS", migrations[:23])
    monkeypatch.setattr(db_module, "LATEST_SCHEMA_VERSION", 23)
    database = Database(tmp_path)
    database.initialize()
    trip_id = TripRepository(database).save(
        TripPlan(
            city="杭州",
            start_date="2026-09-01",
            end_date="2026-09-01",
            days=[],
            overall_suggestions="migration fixture",
        )
    )
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO sessions(token_hash,created_at,expires_at,last_seen_at) VALUES(?,?,?,?)",
            ("existing-web-hash", "a", "b", "c"),
        )
        before_trip = dict(
            connection.execute(
                "SELECT * FROM trip_versions WHERE trip_id=?", (trip_id,)
            ).fetchone()
        )

    monkeypatch.setattr(db_module, "MIGRATIONS", migrations)
    monkeypatch.setattr(db_module, "LATEST_SCHEMA_VERSION", latest)
    database.initialize()
    with closing(database.connect()) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == db_module.LATEST_SCHEMA_VERSION
        after_trip = dict(
            connection.execute(
                "SELECT * FROM trip_versions WHERE trip_id=?", (trip_id,)
            ).fetchone()
        )
        assert after_trip == before_trip
        assert connection.execute(
            "SELECT token_hash FROM sessions WHERE token_hash='existing-web-hash'"
        ).fetchone()[0] == "existing-web-hash"
        assert connection.execute("SELECT COUNT(*) FROM server_identity").fetchone()[0] == 0

    first_identity = ServerIdentityRepository(database).get_or_create()
    assert ServerIdentityRepository(database).get_or_create() == first_identity
