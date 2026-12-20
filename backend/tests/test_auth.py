import hashlib
from pathlib import Path
import sqlite3

from fastapi.testclient import TestClient

from app.api.main import create_app
from app.api.routes.auth import password_matches
from app.config import Settings

ORIGIN = {"Origin": "http://testserver"}


def make_client(tmp_path: Path, days: int = 7) -> TestClient:
    settings = Settings(
        _env_file=None,
        app_env="test",
        app_access_password="correct-password",
        app_session_days=days,
        app_data_dir=tmp_path,
        amap_api_key="test",
        llm_api_key="test",
    )
    return TestClient(create_app(settings))


def test_login_session_logout_and_raw_token_not_stored(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        assert client.get("/api/auth/session").status_code == 401
        response = client.post("/api/auth/login", json={"password": "correct-password"})
        assert response.status_code == 200
        cookie_header = response.headers["set-cookie"].lower()
        assert "httponly" in cookie_header
        assert "samesite=strict" in cookie_header
        raw_token = client.cookies.get("trip_session")
        assert raw_token
        assert client.get("/api/auth/session").json() == {"authenticated": True}
        with sqlite3.connect(tmp_path / "trip_planner.sqlite3") as connection:
            stored = connection.execute("SELECT token_hash FROM sessions").fetchone()[0]
        digest = hashlib.sha256(raw_token.encode()).hexdigest()
        assert stored == client.app.state.session_repository.storage_hash(digest)
        assert stored != digest
        assert raw_token not in stored
        assert "correct-password" not in stored
        assert client.post("/api/auth/logout", headers=ORIGIN).status_code == 200
        assert client.get("/api/auth/session").status_code == 401


def test_sixth_bad_password_is_rate_limited(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        for _ in range(5):
            assert client.post("/api/auth/login", json={"password": "wrong"}).status_code == 401
        assert client.post("/api/auth/login", json={"password": "wrong"}).status_code == 429


def test_unset_development_password_never_authenticates(tmp_path: Path) -> None:
    for value in ("", "   ", "change-this-before-production", "一个足够长的共享密码"):
        assert not password_matches(value, value)
    settings = Settings(
        _env_file=None, app_env="development", app_access_password="",
        app_data_dir=tmp_path, mobile_enabled=False, job_worker_enabled=False,
    )
    with TestClient(create_app(settings)) as client:
        for candidate in ("", "   ", "change-this-before-production"):
            assert client.post("/api/auth/login", json={"password": candidate}).status_code in {401, 422}
        assert client.get("/api/auth/session").status_code == 401
        with client.app.state.database.transaction() as connection:
            assert connection.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0


def test_business_routes_require_login_and_same_origin_for_writes(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        assert client.get("/api/trip/health").status_code == 401
        assert client.post("/api/auth/login", json={"password": "correct-password"}).status_code == 200
        assert client.post("/api/trip/plan", json={}).status_code == 403
        assert client.post("/api/trip/plan", json={}, headers={"Origin": "http://evil.test"}).status_code == 403
        assert client.post("/api/trip/plan", json={}, headers=ORIGIN).status_code == 422


def test_production_docs_are_disabled(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("fixture", encoding="utf-8")
    settings = Settings(
        _env_file=None,
        app_env="production",
        app_access_password="set",
        app_frontend_dist=tmp_path,
        app_data_dir=tmp_path,
        amap_api_key="test",
        llm_api_key="test",
        app_enable_docs=True,
    )
    with TestClient(create_app(settings)) as client:
        assert client.get("/docs").status_code == 404
        assert client.get("/openapi.json").status_code == 404
