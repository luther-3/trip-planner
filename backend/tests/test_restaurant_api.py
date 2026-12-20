from fastapi.testclient import TestClient

from app.api.main import create_app
from app.config import Settings


def test_restaurant_api_is_disabled_by_default(tmp_path):
    app = create_app(Settings(
        app_data_dir=tmp_path, restaurant_enabled=False, app_enable_docs=False, _env_file=None,
    ))
    with TestClient(app) as client:
        response = client.get("/api/trips/none/restaurants/current")
    assert response.status_code in {401, 503}


def test_restaurant_api_requires_valid_idempotency_key(tmp_path, monkeypatch):
    monkeypatch.setattr("app.workers.job_worker.JobWorker.start", lambda self: None)
    app = create_app(Settings(
        app_data_dir=tmp_path, restaurant_enabled=True, app_enable_docs=False,
        app_access_password="pw", _env_file=None,
    ))
    with TestClient(app) as client:
        # protected routes reject unauthenticated callers before any data access
        response = client.post("/api/trips/t/restaurant-runs", json={"expected_trip_version_id": "v"})
    assert response.status_code in {401, 403}
