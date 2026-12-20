from contextlib import closing
import base64
import gc
import hashlib
import json
from pathlib import Path
import sys
import uuid
from datetime import datetime, timezone
from io import BytesIO

from fastapi.testclient import TestClient
from PIL import Image

TESTS_ROOT = Path(__file__).resolve().parent
if str(TESTS_ROOT) not in sys.path:
    sys.path.insert(0, str(TESTS_ROOT))

from mobile_m1_real_server import QA_PASSWORD  # noqa: E402
from mobile_m3_real_server import create_m3_api_app  # noqa: E402


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _image_bytes() -> bytes:
    stream = BytesIO()
    Image.new("RGB", (24, 14), "#b36035").save(stream, format="PNG")
    return stream.getvalue()


def _submission(
    server_id: str,
    *,
    purpose: str,
    text: str | None = None,
    image_bytes: bytes | None = None,
    hotel: dict | None = None,
) -> tuple[str, dict]:
    draft_id = str(uuid.uuid4())
    images = []
    wire_images = []
    if image_bytes is not None:
        with Image.open(BytesIO(image_bytes)) as image:
            width, height = image.size
        asset_id = str(uuid.uuid4())
        images.append({
            "asset_id": asset_id,
            "sha256": hashlib.sha256(image_bytes).hexdigest(),
            "byte_size": len(image_bytes),
            "mime_type": "image/png",
            "pixel_width": width,
            "pixel_height": height,
        })
        wire_images.append({
            "asset_id": asset_id,
            "data_base64": base64.b64encode(image_bytes).decode("ascii"),
        })
    manifest = {
        "schema_version": 1,
        "draft_id": draft_id,
        "server_id": server_id,
        "purpose": purpose,
        "created_at": _now(),
        "text": text,
        "images": images,
        "knowledge": {"city_hint": "重庆", "source_url": None, "user_note": "M3 fake provider QA"}
        if purpose.startswith("knowledge_") else None,
        "hotel": hotel if purpose == "hotel_list" else None,
    }
    manifest_json = json.dumps(manifest, ensure_ascii=False, separators=(",", ":"))
    return draft_id, {
        "schema_version": 1,
        "manifest_json": manifest_json,
        "manifest_sha256": hashlib.sha256(manifest_json.encode("utf-8")).hexdigest(),
        "images": wire_images,
    }


def _post(client: TestClient, connected: dict, draft_id: str, body: dict):
    return client.post(
        f"/api/mobile/inbox/drafts/{draft_id}",
        json=body,
        headers={"Authorization": f"Bearer {connected['access_token']}"},
    )


def _run_one(client: TestClient) -> dict:
    response = client.post("/__fixture/worker/run-once")
    assert response.status_code == 200
    return response.json()


def test_real_shared_worker_processes_knowledge_and_hotel_with_only_fake_providers(tmp_path: Path):
    app = create_m3_api_app(tmp_path / "isolated-data", "http://127.0.0.1:8138")
    try:
        with TestClient(app) as client:
            connected_response = client.post(
                "/api/mobile/connect", json={"password": QA_PASSWORD}
            )
            assert connected_response.status_code == 200
            connected = connected_response.json()

            text_id, text_body = _submission(
                connected["server_id"], purpose="knowledge_text",
                text="M3 QA knowledge text for actual extraction pipeline.",
            )
            text_receipt_response = _post(client, connected, text_id, text_body)
            assert text_receipt_response.status_code == 200
            text_receipt = text_receipt_response.json()
            first_worker = _run_one(client)
            assert first_worker["processed"] is True
            assert first_worker["event"]["job_id"] == text_receipt["initial_job_id"]
            assert first_worker["event"]["job_type"] == "knowledge_extract"
            assert first_worker["job"]["status"] == "succeeded"
            assert first_worker["domain_status"] == "review_required"
            text_status = client.get(
                f"/api/mobile/inbox/drafts/{text_id}/status",
                headers={"Authorization": f"Bearer {connected['access_token']}"},
            )
            assert text_status.json()["processing_state"] == "needs_review"

            targets = client.get(
                "/api/mobile/inbox/options",
                headers={"Authorization": f"Bearer {connected['access_token']}"},
            ).json()["hotel_targets"]
            assert len(targets) == 1
            hotel_target = {
                key: targets[0][key]
                for key in (
                    "session_id", "trip_id", "trip_version_id", "plan_hash",
                    "area_id", "context_hash",
                )
            } | {
                "source_platform": "ctrip",
                "captured_at": _now(),
            }
            hotel_id, hotel_body = _submission(
                connected["server_id"], purpose="hotel_list", text=None,
                image_bytes=_image_bytes(), hotel=hotel_target,
            )
            hotel_receipt_response = _post(client, connected, hotel_id, hotel_body)
            assert hotel_receipt_response.status_code == 200, hotel_receipt_response.text
            hotel_receipt = hotel_receipt_response.json()
            hotel_worker = _run_one(client)
            assert hotel_worker["processed"] is True
            assert hotel_worker["event"]["job_id"] == hotel_receipt["initial_job_id"]
            assert hotel_worker["event"]["job_type"] == "hotel_list_process"
            assert hotel_worker["job"]["status"] == "succeeded"
            assert hotel_worker["domain_status"] in {"shortlist_ready", "review_required"}
            hotel_status = client.get(
                f"/api/mobile/inbox/drafts/{hotel_id}/status",
                headers={"Authorization": f"Bearer {connected['access_token']}"},
            )
            assert hotel_status.json()["processing_state"] in {"succeeded", "needs_review"}

            state = client.get("/__fixture/inbox-state").json()
            assert state["providers"]["real_provider_calls"] == 0
            assert state["providers"]["fake_calls"]["knowledge_extract"] == 1
            assert state["providers"]["fake_calls"]["hotel_ocr"] >= 1
            assert state["providers"]["fake_calls"]["hotel_extract"] == 1
            assert state["worker"]["background_started"] is False
            assert state["worker"]["run_once_calls"] == 2
            assert state["m1_m2_current"] == state["m1_m2_baseline"]
            assert len(state["receipts"]) == 2
            assert len(state["knowledge_artifacts"]) >= 2
            assert len(state["hotel_slices"]) >= 1
    finally:
        del app
        gc.collect()
