from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api.main import create_app
from app.config import Settings


def production_settings(tmp_path: Path, dist: Path) -> Settings:
    return Settings(
        _env_file=None, app_env="production", app_access_password="password",
        app_data_dir=tmp_path / "data", app_frontend_dist=dist,
        amap_api_key="test", llm_api_key="test"
    )


def test_production_requires_frontend_build(tmp_path: Path) -> None:
    settings = production_settings(tmp_path, tmp_path / "missing")
    with pytest.raises(ValueError, match="npm run build"):
        with TestClient(create_app(settings)):
            pass


def test_spa_and_api_fallback_boundaries(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    assets = dist / "assets"
    assets.mkdir(parents=True)
    (dist / "index.html").write_text("<html>trip-app</html>", encoding="utf-8")
    (assets / "app.js").write_text("console.log('ok')", encoding="utf-8")
    with TestClient(create_app(production_settings(tmp_path, dist))) as client:
        assert "trip-app" in client.get("/").text
        assert "trip-app" in client.get("/trips/test-id").text
        asset = client.get("/assets/app.js")
        assert asset.status_code == 200
        assert "javascript" in asset.headers["content-type"]
        api_missing = client.get("/api/not-found")
        assert api_missing.status_code == 404
        assert api_missing.headers["content-type"].startswith("application/json")
        assert client.get("/missing.js").status_code == 404
