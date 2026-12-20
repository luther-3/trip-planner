from datetime import datetime, timezone
import json
import pytest

from fastapi.testclient import TestClient

from app.api.main import create_app
from app.config import Settings
from app.models.hotels import HotelArtifactKind
from app.models.schemas import TripPlan
from app.api.routes.hotels import ConfirmOffer, ConfirmRequest, confirm_import
from app.services.hotel_detail_service import HotelDetailError
from fastapi import HTTPException
from contextlib import contextmanager
from types import SimpleNamespace


ORIGIN = {"Origin": "http://testserver"}


def _settings(tmp_path, *, enabled=True):
    return Settings(
        _env_file=None,
        app_env="test",
        app_access_password="secret",
        app_data_dir=tmp_path,
        hotel_enabled=enabled,
        job_worker_enabled=False,
    )


def _plan() -> TripPlan:
    return TripPlan.model_validate(
        {
            "city": "杭州",
            "start_date": "2026-09-01",
            "end_date": "2026-09-03",
            "days": [],
            "overall_suggestions": "测试",
        }
    )


def _session_payload(**changes):
    payload = {
        "check_in_date": "2026-09-01",
        "check_out_date": "2026-09-03",
        "adults": 2,
        "children": 0,
        "rooms": 1,
        "currency": "CNY",
        "max_total_price_minor": 200000,
        "transportation": "public_transit",
        "center_preference": True,
    }
    payload.update(changes)
    return payload


def _login(client: TestClient) -> None:
    assert client.post("/api/auth/login", json={"password": "secret"}, headers=ORIGIN).status_code == 200


def test_linked_import_confirm_api_routes_to_detail_service_before_snapshot_write() -> None:
    class Result:
        def fetchone(self): return (1,)
    class Connection:
        def execute(self,*_args): return Result()
    class Database:
        @contextmanager
        def connect(self): yield Connection()
    class ForbiddenRepository:
        def confirm(self,*_args,**_kwargs): raise AssertionError("ordinary confirm bypassed detail gate")
    class DetailService:
        def confirm(self,*_args,**_kwargs): raise HotelDetailError("hotel_detail_incomplete","missing room")
    request=SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        settings=SimpleNamespace(hotel_enabled=True),database=Database(),
        hotel_import_repository=ForbiddenRepository(),hotel_detail_service=DetailService(),
    )))
    payload=ConfirmRequest(expected_artifact_id="artifact",offers=[ConfirmOffer(draft_index=0,include=True,hotel_name="酒店",displayed_price_minor=1,price_scope="stay_total_all_rooms",tax_status="unknown",availability="available")])
    with pytest.raises(HTTPException) as caught:
        confirm_import("linked",payload,request,idempotency_key="valid-key")
    assert caught.value.detail["error_code"]=="hotel_detail_incomplete"


def test_hotel_api_requires_auth_same_origin_and_feature_flag(tmp_path) -> None:
    app = create_app(_settings(tmp_path))
    with TestClient(app) as client:
        assert client.post("/api/trips/nope/hotel-sessions", json=_session_payload(), headers=ORIGIN).status_code == 401
        _login(client)
        assert client.post(
            "/api/trips/nope/hotel-sessions",
            json=_session_payload(),
            headers={"Origin": "https://evil.example", "Idempotency-Key": "session-key"},
        ).status_code == 403

    disabled = create_app(_settings(tmp_path / "disabled", enabled=False))
    with TestClient(disabled) as client:
        _login(client)
        response = client.get("/api/hotel-sessions/not-found")
        assert response.status_code == 503
        assert response.json()["detail"]["error_code"] == "hotel_not_enabled"


def test_hotel_session_api_is_idempotent_conflict_safe_and_refreshable(tmp_path) -> None:
    app = create_app(_settings(tmp_path))
    with TestClient(app) as client:
        _login(client)
        trip_id = app.state.trip_repository.save(_plan())
        headers = {**ORIGIN, "Idempotency-Key": "session-key"}
        first = client.post(f"/api/trips/{trip_id}/hotel-sessions", json=_session_payload(), headers=headers)
        replay = client.post(f"/api/trips/{trip_id}/hotel-sessions", json=_session_payload(), headers=headers)
        conflict = client.post(
            f"/api/trips/{trip_id}/hotel-sessions",
            json=_session_payload(max_total_price_minor=210000),
            headers=headers,
        )
        assert first.status_code == 202
        assert replay.status_code == 202 and replay.json()["reused"] is True
        assert conflict.status_code == 409
        refreshed = client.get(first.json()["status_url"])
        assert refreshed.status_code == 200
        assert refreshed.json()["context"]["transportation"] == "public_transit"
        assert refreshed.json()["capabilities"]["image_import"] is False


def test_hotel_import_confirmation_decision_and_cancel_api(tmp_path) -> None:
    app = create_app(_settings(tmp_path))
    with TestClient(app) as client:
        _login(client)
        trip_id = app.state.trip_repository.save(_plan())
        session = client.post(
            f"/api/trips/{trip_id}/hotel-sessions",
            json=_session_payload(),
            headers={**ORIGIN, "Idempotency-Key": "session-key"},
        ).json()
        imported_response = client.post(
            f"/api/hotel-sessions/{session['session_id']}/imports/text",
            json={
                "text": "酒店报价人工样本",
                "source_platform": "ctrip",
                "captured_at": datetime.now(timezone.utc).isoformat(),
                "source_url": "https://example.test/hotel?token=secret#private",
            },
            headers=ORIGIN,
        )
        assert imported_response.status_code == 202
        import_id = imported_response.json()["import_id"]
        artifact_id = app.state.hotel_import_repository.append_artifact(
            import_id,
            kind=HotelArtifactKind.EXTRACTION_JSON,
            content_text=json.dumps({"offers": [{"rating_text": "4.8", "review_count": 100}]}),
            provider="fake",
            model_id="fake",
            prompt_version="v1",
            source_hash="hash",
        )
        with app.state.database.transaction() as connection:
            connection.execute(
                "INSERT INTO hotel_properties(id,city,canonical_name,longitude,latitude,resolution_status,created_at,updated_at) VALUES ('property','杭州','测试酒店',120.1,30.2,'resolved','now','now')"
            )
            connection.execute(
                "INSERT INTO hotel_property_source_ids(id,provider,source_property_id,property_id,created_at) VALUES ('mapping','ctrip','source','property','now')"
            )
        offer = {
            "draft_index": 0,
            "include": True,
            "hotel_name": "测试酒店",
            "address": "杭州",
            "displayed_price_minor": 80000,
            "price_scope": "stay_total_all_rooms",
            "tax_status": "included",
            "availability": "available",
            "source_offer_ref": "source",
        }
        confirmation_headers = {**ORIGIN, "Idempotency-Key": "confirm-key"}
        confirmation = client.post(
            f"/api/hotel-imports/{import_id}/confirm",
            json={"expected_artifact_id": artifact_id, "offers": [offer]},
            headers=confirmation_headers,
        )
        replay = client.post(
            f"/api/hotel-imports/{import_id}/confirm",
            json={"expected_artifact_id": artifact_id, "offers": [offer]},
            headers=confirmation_headers,
        )
        assert confirmation.status_code == 201
        assert replay.status_code == 201 and replay.json()["reused"] is True
        detail = client.get(f"/api/hotel-imports/{import_id}").json()
        assert detail["source_url"] == "https://example.test/hotel"

        decision = client.post(
            f"/api/hotel-sessions/{session['session_id']}/decisions",
            json={
                "confirmed_import_ids": [import_id],
                "accepted_area_ids": [],
                "area_overrides": [
                    {"name": "自选区域", "longitude": 120.1, "latitude": 30.2, "radius_meters": 1500}
                ],
                "include_departure_calculation": False,
            },
            headers={**ORIGIN, "Idempotency-Key": "decision-key"},
        )
        assert decision.status_code == 202
        decision_id = decision.json()["decision_id"]
        assert client.get(f"/api/hotel-decisions/{decision_id}").status_code == 200
        cancelled = client.post(f"/api/hotel-decisions/{decision_id}/cancel", headers=ORIGIN)
        assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"


def test_hotel_api_rejects_stale_confirmation_and_does_not_echo_source_text_in_error(tmp_path) -> None:
    app = create_app(_settings(tmp_path))
    with TestClient(app) as client:
        _login(client)
        response = client.post(
            "/api/hotel-imports/not-found/confirm",
            json={"expected_artifact_id": "stale", "offers": []},
            headers={**ORIGIN, "Idempotency-Key": "confirm-key"},
        )
        assert response.status_code == 404
        rendered = response.text
        assert "stale" not in rendered and "confirm-key" not in rendered
