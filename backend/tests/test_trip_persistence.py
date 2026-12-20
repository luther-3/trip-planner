import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from app.api.main import create_app
from app.config import Settings
from app.models.schemas import TripPlan

ORIGIN = {"Origin": "http://testserver"}
REQUEST = {
    "city": "杭州",
    "start_date": "2026-09-01",
    "end_date": "2026-09-01",
    "travel_days": 1,
    "transportation": "公共交通",
    "accommodation": "经济型酒店",
}


class FakeAgent:
    def plan_trip(self, _request):
        return TripPlan(
            city="杭州", start_date="2026-09-01", end_date="2026-09-01",
            days=[], overall_suggestions="固定测试计划"
        )


class FailingAgent:
    def plan_trip(self, _request):
        raise RuntimeError("do not expose this detail")


def client_for(tmp_path: Path, factory=lambda: FakeAgent()) -> TestClient:
    settings = Settings(
        _env_file=None, app_env="test", app_access_password="password",
        app_data_dir=tmp_path, amap_api_key="test", llm_api_key="test"
    )
    app = create_app(settings)
    app.state.trip_planner_factory = factory
    return TestClient(app)


def login(client: TestClient) -> None:
    assert client.post("/api/auth/login", json={"password": "password"}).status_code == 200


def test_generated_trip_is_saved_and_readable_by_second_client(tmp_path: Path) -> None:
    with client_for(tmp_path) as first:
        login(first)
        response = first.post("/api/trip/plan", json=REQUEST, headers=ORIGIN)
        assert response.status_code == 200
        trip_id = response.json()["trip_id"]
    with client_for(tmp_path) as second:
        login(second)
        loaded = second.get(f"/api/trips/{trip_id}")
        assert loaded.status_code == 200
        assert loaded.json()["data"]["city"] == "杭州"


def test_agent_failure_leaves_no_trip_and_hides_internal_detail(tmp_path: Path) -> None:
    with client_for(tmp_path, lambda: FailingAgent()) as client:
        login(client)
        response = client.post("/api/trip/plan", json=REQUEST, headers=ORIGIN)
        assert response.status_code == 500
        assert "do not expose" not in response.text
        with sqlite3.connect(tmp_path / "trip_planner.sqlite3") as connection:
            assert connection.execute("SELECT COUNT(*) FROM trips").fetchone()[0] == 0


def test_invalid_and_unknown_ids_both_return_404(tmp_path: Path) -> None:
    with client_for(tmp_path) as client:
        login(client)
        assert client.get("/api/trips/not-a-uuid").status_code == 404
        assert client.get("/api/trips/00000000-0000-4000-8000-000000000000").status_code == 404
