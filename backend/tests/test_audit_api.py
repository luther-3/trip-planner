from pathlib import Path
from fastapi.testclient import TestClient

from app.api.main import create_app
from app.config import Settings
from app.models.schemas import TripPlan


class Agent:
    def plan_trip(self, request):
        return TripPlan(city=request.city, start_date=request.start_date, end_date=request.end_date, days=[], overall_suggestions="test")


def test_create_audit_is_idempotent_and_requires_feature_flag(tmp_path: Path):
    settings = Settings(_env_file=None, app_env="test", app_access_password="password", app_data_dir=tmp_path, audit_enabled=True, job_worker_enabled=False)
    app = create_app(settings); app.state.trip_planner_factory = lambda: Agent()
    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"password": "password"}).status_code == 200
        origin = {"Origin": "http://testserver"}
        created = client.post("/api/trip/plan", json={"city":"杭州","start_date":"2026-01-01","end_date":"2026-01-01","travel_days":1,"transportation":"公共交通","accommodation":"经济型酒店"}, headers=origin)
        trip_id = created.json()["trip_id"]
        first = client.post(f"/api/trips/{trip_id}/audits", headers={**origin,"Idempotency-Key":"audit-key-1"})
        second = client.post(f"/api/trips/{trip_id}/audits", headers={**origin,"Idempotency-Key":"audit-key-1"})
        assert first.status_code == 202 and second.status_code == 202
        assert second.json()["reused"] is True
