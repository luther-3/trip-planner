from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api.main import create_app
from app.config import Settings


@pytest.mark.parametrize("enabled", [False, True])
def test_health_preserves_legacy_fields_and_projects_capability_flags(
    tmp_path: Path, enabled: bool,
) -> None:
    flags = {
        "audit_enabled": enabled,
        "restaurant_enabled": not enabled,
        "ticket_enabled": enabled,
        "readiness_enabled": not enabled,
    }
    settings = Settings(
        _env_file=None,
        app_env="test",
        app_data_dir=tmp_path / ("enabled" if enabled else "disabled"),
        # The public capability projection is read-only; this test does not
        # need to satisfy the runtime dependencies required to start workers.
        **flags,
        hotel_thin_flow_enabled=False,
    )
    app = create_app(settings)

    with TestClient(app) as client:
        # Toggle after startup so the test exercises only the public read
        # projection and does not require provider credentials.
        app.state.settings.hotel_thin_flow_enabled = enabled
        for name, value in flags.items():
            setattr(app.state.settings, name, value)
        response = client.get("/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "healthy"
    assert body["service"] == settings.app_name
    assert body["version"] == settings.app_version
    assert body["capabilities"] == {
        **flags,
        "hotel_thin_flow_enabled": enabled,
        "trip_plan_async": True,
    }
    assert all(isinstance(value, bool) for value in body["capabilities"].values())
