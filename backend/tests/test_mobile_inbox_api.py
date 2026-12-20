from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, datetime, timezone
import base64
import hashlib
import json
from pathlib import Path
import uuid

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
import pytest

from app.api.routes import mobile, mobile_inbox
from app.config import Settings
from app.db import Database, DatabaseError
from app.models.hotels import HotelSearchContext, TransportPreference
from app.models.schemas import TripPlan
from app.repositories.hotel_list_repository import HotelListRepository
from app.repositories.hotel_session_repository import HotelSessionRepository
from app.repositories.knowledge_item_repository import KnowledgeItemRepository
from app.repositories.mobile_inbox_repository import MobileInboxError, MobileInboxRepository
from app.repositories.server_identity_repository import ServerIdentityRepository
from app.repositories.session_repository import SessionRepository
from app.repositories.trip_repository import TripRepository
from app.services.hotel_image_tiler import HotelImageTiler
from app.services.hotel_thin_flow import HotelThinFlowService, compatibility_context
from app.storage.hotel_storage import HotelStorage
from app.storage.image_storage import ImageUpload
from app.storage.knowledge_storage import KnowledgeStorage


PASSWORD = "mobile-inbox-test-password"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _image() -> bytes:
    from io import BytesIO

    stream = BytesIO()
    Image.new("RGB", (18, 12), "#bf6a42").save(stream, format="PNG")
    return stream.getvalue()


def _settings(data_dir: Path) -> Settings:
    return Settings(
        _env_file=None,
        app_env="test",
        app_access_password=PASSWORD,
        mobile_enabled=True,
        app_data_dir=data_dir,
        app_frontend_dist=data_dir / "unused-dist",
        job_worker_enabled=False,
        knowledge_worker_enabled=False,
        knowledge_enable_image_upload=True,
        hotel_enabled=True,
        hotel_list_enabled=True,
        hotel_thin_flow_enabled=True,
        hotel_enable_image_upload=True,
        hotel_image_max_count=4,
        hotel_list_image_max_count=3,
        knowledge_image_max_count=4,
        knowledge_storage_quota_mb=5,
        hotel_storage_quota_mb=5,
        docs_enabled=False,
    )


def _sample_plan() -> TripPlan:
    return TripPlan(
        city="重庆",
        start_date="2026-11-06",
        end_date="2026-11-07",
        days=[],
        overall_suggestions="M3隔离测试用合成行程，不是旅行建议。",
    )


def mobile_client(data_dir: Path, *, hotel_target: bool = False):
    database = Database(data_dir)
    database.initialize()
    settings = _settings(data_dir)
    app = FastAPI()
    app.state.settings = settings
    app.state.database = database
    app.state.login_failures = defaultdict(deque)
    app.state.server_identity_repository = ServerIdentityRepository(database)
    app.state.mobile_server_id = app.state.server_identity_repository.get_or_create()
    app.state.session_repository = SessionRepository(
        database, password=PASSWORD, server_id=app.state.mobile_server_id,
    )
    app.state.trip_repository = TripRepository(database)
    knowledge_storage = KnowledgeStorage(
        data_dir,
        max_bytes=settings.knowledge_image_max_bytes,
        max_count=settings.knowledge_image_max_count,
        max_pixels=settings.knowledge_image_max_pixels,
        quota_bytes=settings.knowledge_storage_quota_mb * 1024 * 1024,
    )
    app.state.knowledge_item_repository = KnowledgeItemRepository(database, knowledge_storage)
    hotel_storage = HotelStorage(
        data_dir,
        max_bytes=settings.hotel_image_max_bytes,
        max_count=settings.hotel_list_image_max_count,
        max_pixels=settings.hotel_image_max_pixels,
        quota_bytes=settings.hotel_storage_quota_mb * 1024 * 1024,
    )
    app.state.hotel_list_repository = HotelListRepository(
        database, hotel_storage, HotelImageTiler(tile_height=800, overlap=120, max_tiles=10)
    )
    app.state.mobile_inbox_repository = MobileInboxRepository(
        database,
        settings,
        server_id=app.state.mobile_server_id,
        knowledge_items=app.state.knowledge_item_repository,
        hotel_lists=app.state.hotel_list_repository,
    )
    app.include_router(mobile.router, prefix="/api")
    app.include_router(mobile_inbox.router, prefix="/api")

    trip_id = app.state.trip_repository.save(_sample_plan())
    current = app.state.trip_repository.get_current_snapshot(trip_id)
    hotel = None
    if hotel_target:
        context = HotelSearchContext(
            check_in_date=date(2026, 11, 6),
            check_out_date=date(2026, 11, 7),
            adults=1,
            children=0,
            rooms=1,
            currency="CNY",
            max_total_price_minor=50000,
            transportation=TransportPreference.PUBLIC_TRANSIT,
            center_preference=False,
        )
        session_repo = HotelSessionRepository(database, app.state.trip_repository)
        created = session_repo.create(
            trip_id,
            context,
            idempotency_key="m3-test-hotel-session",
            trip_version_id=current.version_id,
            config_snapshot={"thin_flow_compat": True},
        )
        area_id = str(uuid.uuid4())
        with database.transaction() as connection:
            connection.execute(
                "UPDATE hotel_search_sessions SET status='ready' WHERE id=?",
                (created.session_id,),
            )
            connection.execute(
                """INSERT INTO hotel_recommended_areas(
                       id,session_id,purpose,name,center_longitude,center_latitude,
                       radius_meters,source_kind,selection_status,metrics_json,created_at,updated_at)
                   VALUES(?,?, 'main','QA已选区域',106.58,29.56,1500,'derived','accepted',?,?,?)""",
                (area_id, created.session_id, json.dumps({"strategy_kind": "balanced", "strategy_label": "均衡"}), _now(), _now()),
            )
        context_for_list = HotelThinFlowService.list_context_in_connection
        with closing(database.connect()) as connection:
            list_context = context_for_list(connection, created.session_id)
        hotel = {
            "session_id": created.session_id,
            "trip_id": trip_id,
            "trip_version_id": current.version_id,
            "plan_hash": current.plan_hash,
            "area_id": area_id,
            "context_hash": hashlib.sha256(list_context.model_dump_json().encode("utf-8")).hexdigest(),
            "source_platform": "ctrip",
            "captured_at": _now(),
        }
    return TestClient(app), hotel


def _connect(client: TestClient) -> dict:
    response = client.post("/api/mobile/connect", json={"password": PASSWORD})
    assert response.status_code == 200
    return response.json()


def _manifest(
    connected: dict,
    *,
    purpose: str = "knowledge_text",
    draft_id: str | None = None,
    text: str | None = "重庆隔离收件测试资料",
    image_bytes: bytes | None = None,
    hotel: dict | None = None,
) -> tuple[dict, str, dict, list[dict]]:
    draft_id = draft_id or str(uuid.uuid4())
    images: list[dict] = []
    request_images: list[dict] = []
    if image_bytes is not None:
        with Image.open(__import__("io").BytesIO(image_bytes)) as image:
            width, height = image.size
            mime_type = "image/png" if image.format == "PNG" else "image/jpeg"
        asset_id = str(uuid.uuid4())
        images.append({
            "asset_id": asset_id,
            "sha256": hashlib.sha256(image_bytes).hexdigest(),
            "byte_size": len(image_bytes),
            "mime_type": mime_type,
            "pixel_width": width,
            "pixel_height": height,
        })
        request_images.append({
            "asset_id": asset_id,
            "data_base64": base64.b64encode(image_bytes).decode("ascii"),
        })
    manifest = {
        "schema_version": 1,
        "draft_id": draft_id,
        "server_id": connected["server_id"],
        "purpose": purpose,
        "created_at": _now(),
        "text": text,
        "images": images,
        "knowledge": {"city_hint": "重庆", "source_url": None, "user_note": "QA synthetic"}
        if purpose.startswith("knowledge_") else None,
        "hotel": hotel if purpose == "hotel_list" else None,
    }
    manifest_json = json.dumps(manifest, ensure_ascii=False, separators=(",", ":"))
    body = {
        "schema_version": 1,
        "manifest_json": manifest_json,
        "manifest_sha256": hashlib.sha256(manifest_json.encode("utf-8")).hexdigest(),
        "images": request_images,
    }
    return manifest, manifest_json, body, request_images


def _post(client: TestClient, connected: dict, draft_id: str, body: dict):
    return client.post(
        f"/api/mobile/inbox/drafts/{draft_id}",
        json=body,
        headers={"Authorization": f"Bearer {connected['access_token']}"},
    )


def test_text_receipt_is_atomic_idempotent_and_survives_target_job_purge(tmp_path: Path):
    client, _hotel = mobile_client(tmp_path)
    with client:
        connected = _connect(client)
        manifest, manifest_json, body, _ = _manifest(connected)
        draft_id = manifest["draft_id"]
        first = _post(client, connected, draft_id, body)
        assert first.status_code == 200
        receipt = first.json()
        assert receipt["status"] == "received"
        assert receipt["purpose"] == "knowledge_text"
        assert receipt["target_kind"] == "knowledge_item"
        assert receipt["manifest_sha256"] == hashlib.sha256(manifest_json.encode()).hexdigest()
        assert first.headers["cache-control"] == "no-store"

        with closing(client.app.state.database.connect()) as connection:
            assert connection.execute("SELECT COUNT(*) FROM mobile_inbox_receipts").fetchone()[0] == 1
            assert connection.execute("SELECT COUNT(*) FROM knowledge_items").fetchone()[0] == 1
            job = connection.execute(
                "SELECT * FROM jobs WHERE id=?", (receipt["initial_job_id"],)
            ).fetchone()
            assert job["target_kind"] == "knowledge_item"
            assert job["target_id"] == receipt["target_id"]
            assert job["job_type"] == "knowledge_extract"
            assert job["status"] == "queued"

        retry = _post(client, connected, draft_id, body)
        assert retry.status_code == 200 and retry.json() == receipt
        changed = dict(body)
        changed_manifest = dict(manifest)
        changed_manifest["text"] = "同一个草稿不同内容"
        changed_json = json.dumps(changed_manifest, ensure_ascii=False, separators=(",", ":"))
        changed["manifest_json"] = changed_json
        changed["manifest_sha256"] = hashlib.sha256(changed_json.encode()).hexdigest()
        conflict = _post(client, connected, draft_id, changed)
        assert conflict.status_code == 409
        assert conflict.json()["detail"]["error_code"] == "mobile_inbox_conflict"

        with client.app.state.database.transaction() as connection:
            connection.execute("DELETE FROM jobs WHERE id=?", (receipt["initial_job_id"],))
            connection.execute("DELETE FROM knowledge_items WHERE id=?", (receipt["target_id"],))
        receipt_after_purge = client.get(
            f"/api/mobile/inbox/drafts/{draft_id}/receipt",
            headers={"Authorization": f"Bearer {connected['access_token']}"},
        )
        status_after_purge = client.get(
            f"/api/mobile/inbox/drafts/{draft_id}/status",
            headers={"Authorization": f"Bearer {connected['access_token']}"},
        )
        assert receipt_after_purge.status_code == 200 and receipt_after_purge.json() == receipt
        assert status_after_purge.status_code == 200
        assert status_after_purge.json()["processing_state"] == "deleted"
        replay_after_purge = _post(client, connected, draft_id, body)
        assert replay_after_purge.status_code == 200 and replay_after_purge.json() == receipt
        with closing(client.app.state.database.connect()) as connection:
            assert connection.execute("SELECT COUNT(*) FROM knowledge_items").fetchone()[0] == 0
            assert connection.execute("SELECT COUNT(*) FROM jobs WHERE target_id=?", (receipt["target_id"],)).fetchone()[0] == 0
            assert connection.execute("SELECT COUNT(*) FROM mobile_inbox_receipts").fetchone()[0] == 1
            foreign_keys = connection.execute("PRAGMA foreign_key_list(mobile_inbox_receipts)").fetchall()
            assert {row["table"] for row in foreign_keys} == {"server_identity"}


def test_concurrent_same_draft_creates_one_receipt_item_and_initial_job(tmp_path: Path):
    client, _hotel = mobile_client(tmp_path)
    with client:
        connected = _connect(client)
        manifest, _manifest_json, body, _ = _manifest(connected)
        draft_id = manifest["draft_id"]
        with ThreadPoolExecutor(max_workers=5) as executor:
            responses = list(executor.map(lambda _index: _post(client, connected, draft_id, body), range(5)))
        assert [response.status_code for response in responses] == [200] * 5
        receipts = [response.json() for response in responses]
        assert len({receipt["receipt_id"] for receipt in receipts}) == 1
        with closing(client.app.state.database.connect()) as connection:
            assert connection.execute("SELECT COUNT(*) FROM mobile_inbox_receipts").fetchone()[0] == 1
            assert connection.execute("SELECT COUNT(*) FROM knowledge_items").fetchone()[0] == 1
            assert connection.execute(
                "SELECT COUNT(*) FROM jobs WHERE target_kind='knowledge_item' AND target_id=?",
                (receipts[0]["target_id"],),
            ).fetchone()[0] == 1


def test_image_submission_keeps_raw_hash_and_cleans_own_files_on_rollback(tmp_path: Path, monkeypatch):
    client, _hotel = mobile_client(tmp_path)
    with client:
        connected = _connect(client)
        picture = _image()
        manifest, _manifest_json, body, _ = _manifest(
            connected, purpose="knowledge_images", text=None, image_bytes=picture
        )
        response = _post(client, connected, manifest["draft_id"], body)
        assert response.status_code == 200
        receipt = response.json()
        with closing(client.app.state.database.connect()) as connection:
            asset = connection.execute(
                "SELECT * FROM knowledge_assets WHERE item_id=?", (receipt["target_id"],)
            ).fetchone()
            assert asset["sha256"] == manifest["images"][0]["sha256"]
            assert asset["byte_size"] == len(picture)
        stored_path = client.app.state.knowledge_item_repository.storage.root / asset["relative_path"]
        assert stored_path.read_bytes() == picture
        client.app.state.settings.knowledge_enable_image_upload = False
        replay_with_disabled_feature = _post(client, connected, manifest["draft_id"], body)
        assert replay_with_disabled_feature.status_code == 200
        assert replay_with_disabled_feature.json() == receipt
        client.app.state.settings.knowledge_enable_image_upload = True

        failing_manifest, _manifest_json, failing_body, _ = _manifest(
            connected, purpose="knowledge_images", text=None, image_bytes=picture
        )
        repository = client.app.state.mobile_inbox_repository

        def fail_initial_job(*_args, **_kwargs):
            raise MobileInboxError("mobile_inbox_invalid")

        monkeypatch.setattr(repository, "_validate_initial_job_in_connection", fail_initial_job)
        failed = _post(client, connected, failing_manifest["draft_id"], failing_body)
        assert failed.status_code == 400
        with closing(client.app.state.database.connect()) as connection:
            assert connection.execute("SELECT COUNT(*) FROM knowledge_items").fetchone()[0] == 1
            assert connection.execute("SELECT COUNT(*) FROM mobile_inbox_receipts").fetchone()[0] == 1
        owner_dirs = [path for path in repository.knowledge_items.storage.root.iterdir() if path.is_dir()]
        assert len(owner_dirs) == 1
        assert owner_dirs[0].name == receipt["target_id"]


def test_manifest_and_image_limits_return_413(tmp_path: Path):
    client, _hotel = mobile_client(tmp_path)
    with client:
        connected = _connect(client)
        text_manifest, _manifest_json, text_body, _ = _manifest(connected)
        text_manifest["text"] = "x" * 200_001
        oversized_text_json = json.dumps(text_manifest, ensure_ascii=False, separators=(",", ":"))
        text_body["manifest_json"] = oversized_text_json
        text_body["manifest_sha256"] = hashlib.sha256(oversized_text_json.encode()).hexdigest()
        oversized_text = _post(client, connected, text_manifest["draft_id"], text_body)
        assert oversized_text.status_code == 413

        picture = _image()
        image_manifest, _manifest_json, image_body, _ = _manifest(
            connected, purpose="knowledge_images", text=None, image_bytes=picture
        )
        image_manifest["images"][0]["byte_size"] = 10 * 1024 * 1024 + 1
        oversized_image_json = json.dumps(image_manifest, ensure_ascii=False, separators=(",", ":"))
        image_body["manifest_json"] = oversized_image_json
        image_body["manifest_sha256"] = hashlib.sha256(oversized_image_json.encode()).hexdigest()
        oversized_image = _post(client, connected, image_manifest["draft_id"], image_body)
        assert oversized_image.status_code == 413

        total_manifest, _manifest_json, total_body, request_images = _manifest(
            connected, purpose="knowledge_images", text=None, image_bytes=picture
        )
        second_image = dict(total_manifest["images"][0])
        second_image["asset_id"] = str(uuid.uuid4())
        second_image["byte_size"] = 10 * 1024 * 1024
        total_manifest["images"][0]["byte_size"] = 10 * 1024 * 1024
        total_manifest["images"].append(second_image)
        second_payload = dict(request_images[0]) | {"asset_id": second_image["asset_id"]}
        total_body["images"].append(second_payload)
        total_json = json.dumps(total_manifest, ensure_ascii=False, separators=(",", ":"))
        total_body["manifest_json"] = total_json
        total_body["manifest_sha256"] = hashlib.sha256(total_json.encode()).hexdigest()
        total_too_large = _post(client, connected, total_manifest["draft_id"], total_body)
        assert total_too_large.status_code == 413

        with closing(client.app.state.database.connect()) as connection:
            assert connection.execute("SELECT COUNT(*) FROM mobile_inbox_receipts").fetchone()[0] == 0
            assert connection.execute("SELECT COUNT(*) FROM knowledge_items").fetchone()[0] == 0


def test_auth_is_rechecked_inside_receipt_transaction(tmp_path: Path, monkeypatch):
    client, _hotel = mobile_client(tmp_path)
    with client:
        connected = _connect(client)
        manifest, _manifest_json, body, _ = _manifest(connected)
        import app.api.routes.mobile_inbox as mobile_inbox_route

        original_read = mobile_inbox_route._read_bounded_body

        async def revoke_after_auth(request):
            client.app.state.session_repository.revoke(
                mobile.hash_mobile_token(connected["access_token"])
            )
            return await original_read(request)

        monkeypatch.setattr(mobile_inbox_route, "_read_bounded_body", revoke_after_auth)
        denied = _post(client, connected, manifest["draft_id"], body)
        assert denied.status_code == 401
        assert denied.json()["detail"]["error_code"] == "mobile_session_invalid"
        with closing(client.app.state.database.connect()) as connection:
            assert connection.execute("SELECT COUNT(*) FROM mobile_inbox_receipts").fetchone()[0] == 0
            assert connection.execute("SELECT COUNT(*) FROM knowledge_items").fetchone()[0] == 0


def test_auth_revoked_after_receipt_preflight_is_rechecked_before_domain_write(
    tmp_path: Path, monkeypatch
):
    client, _hotel = mobile_client(tmp_path)
    with client:
        connected = _connect(client)
        manifest, _manifest_json, body, _ = _manifest(connected)
        repository = client.app.state.knowledge_item_repository
        original_prepare = repository.prepare_text

        def revoke_after_preflight(*args, **kwargs):
            prepared = original_prepare(*args, **kwargs)
            client.app.state.session_repository.revoke(
                mobile.hash_mobile_token(connected["access_token"])
            )
            return prepared

        monkeypatch.setattr(repository, "prepare_text", revoke_after_preflight)
        denied = _post(client, connected, manifest["draft_id"], body)
        assert denied.status_code == 401
        assert denied.json()["detail"]["error_code"] == "mobile_session_invalid"
        with closing(client.app.state.database.connect()) as connection:
            assert connection.execute("SELECT COUNT(*) FROM mobile_inbox_receipts").fetchone()[0] == 0
            assert connection.execute("SELECT COUNT(*) FROM knowledge_items").fetchone()[0] == 0
            assert connection.execute(
                "SELECT COUNT(*) FROM jobs WHERE target_kind='knowledge_item'"
            ).fetchone()[0] == 0


def test_hotel_options_atomic_context_validation_and_deleted_receipt(tmp_path: Path):
    client, hotel = mobile_client(tmp_path, hotel_target=True)
    with client:
        connected = _connect(client)
        options = client.get(
            "/api/mobile/inbox/options",
            headers={"Authorization": f"Bearer {connected['access_token']}"},
        )
        assert options.status_code == 200
        assert options.headers["cache-control"] == "no-store"
        assert options.json()["hotel_images_enabled"] is True
        targets = options.json()["hotel_targets"]
        assert len(targets) == 1
        assert targets[0]["session_id"] == hotel["session_id"]
        hotel_manifest = dict(hotel)
        hotel_manifest["captured_at"] = _now()
        manifest, _manifest_json, body, _ = _manifest(
            connected,
            purpose="hotel_list",
            text=None,
            image_bytes=_image(),
            hotel=hotel_manifest,
        )
        accepted = _post(client, connected, manifest["draft_id"], body)
        assert accepted.status_code == 200
        receipt = accepted.json()
        assert receipt["target_kind"] == "hotel_list_batch"
        with closing(client.app.state.database.connect()) as connection:
            batch = connection.execute(
                "SELECT * FROM hotel_list_batches WHERE id=?", (receipt["target_id"],)
            ).fetchone()
            assets = connection.execute(
                "SELECT * FROM hotel_list_assets WHERE batch_id=?", (receipt["target_id"],)
            ).fetchall()
            slices = connection.execute(
                "SELECT * FROM hotel_list_slices WHERE batch_id=?", (receipt["target_id"],)
            ).fetchall()
            job = connection.execute(
                "SELECT * FROM jobs WHERE id=?", (receipt["initial_job_id"],)
            ).fetchone()
            assert batch["status"] == "received"
            assert len(assets) == len(slices) == 1
            assert assets[0]["sha256"] != manifest["images"][0]["sha256"] or assets[0]["byte_size"] == manifest["images"][0]["byte_size"]
            assert job["target_kind"] == "hotel_list_batch"
            assert job["job_type"] == "hotel_list_process"
            assert job["status"] == "queued"
        status_response = client.get(
            f"/api/mobile/inbox/drafts/{manifest['draft_id']}/status",
            headers={"Authorization": f"Bearer {connected['access_token']}"},
        )
        assert status_response.json()["processing_state"] == "queued"
        assert client.get(
            "/api/mobile/inbox/options",
            headers={"Authorization": f"Bearer {connected['access_token']}"},
        ).json()["hotel_targets"] == []

        with client.app.state.database.transaction() as connection:
            connection.execute("DELETE FROM hotel_search_sessions WHERE id=?", (hotel["session_id"],))
        after_delete = client.get(
            f"/api/mobile/inbox/drafts/{manifest['draft_id']}/receipt",
            headers={"Authorization": f"Bearer {connected['access_token']}"},
        )
        assert after_delete.status_code == 200 and after_delete.json() == receipt
        replay = _post(client, connected, manifest["draft_id"], body)
        assert replay.status_code == 200 and replay.json() == receipt
        with closing(client.app.state.database.connect()) as connection:
            assert connection.execute("SELECT COUNT(*) FROM hotel_list_batches").fetchone()[0] == 0
            assert connection.execute("SELECT COUNT(*) FROM mobile_inbox_receipts").fetchone()[0] == 1
            assert connection.execute(
                "SELECT COUNT(*) FROM jobs WHERE id=?", (receipt["initial_job_id"],)
            ).fetchone()[0] == 1


def test_hotel_manifest_stale_version_or_area_writes_nothing(tmp_path: Path):
    client, hotel = mobile_client(tmp_path, hotel_target=True)
    with client:
        connected = _connect(client)
        hotel_manifest = dict(hotel)
        hotel_manifest["captured_at"] = _now()
        manifest, _manifest_json, body, _ = _manifest(
            connected,
            purpose="hotel_list",
            text=None,
            image_bytes=_image(),
            hotel=hotel_manifest,
        )
        with closing(client.app.state.database.connect()) as connection:
            current = connection.execute(
                "SELECT current_version_id FROM trips WHERE id=?", (hotel["trip_id"],)
            ).fetchone()[0]
        snapshot = client.app.state.trip_repository.get_current_snapshot(hotel["trip_id"])
        client.app.state.trip_repository.create_finalized_child_version(
            hotel["trip_id"], expected_version_id=snapshot.version_id,
            expected_plan_hash=snapshot.plan_hash, plan=snapshot.plan, job_id=None,
        )
        assert current == hotel["trip_version_id"]
        stale = _post(client, connected, manifest["draft_id"], body)
        assert stale.status_code == 409
        assert stale.json()["detail"]["error_code"] == "mobile_inbox_context_stale"
        with closing(client.app.state.database.connect()) as connection:
            assert connection.execute("SELECT COUNT(*) FROM mobile_inbox_receipts").fetchone()[0] == 0
            assert connection.execute("SELECT COUNT(*) FROM hotel_list_batches").fetchone()[0] == 0
            assert connection.execute(
                "SELECT COUNT(*) FROM jobs WHERE target_kind='hotel_list_batch'"
            ).fetchone()[0] == 0


def test_legacy_mobile_hotel_manifest_defaults_to_balanced_and_replays(tmp_path: Path):
    client, hotel = mobile_client(tmp_path, hotel_target=True)
    with client:
        connected = _connect(client)
        with closing(client.app.state.database.connect()) as connection:
            current_context = HotelThinFlowService.list_context_in_connection(
                connection, hotel["session_id"],
            )
        # Model an unsubmitted M3 draft from before ranking_preference existed.
        hotel["context_hash"] = hashlib.sha256(
            current_context.model_dump_json(exclude={"ranking_preference"}).encode("utf-8")
        ).hexdigest()
        manifest, _manifest_json, body, _ = _manifest(
            connected,
            purpose="hotel_list",
            text=None,
            image_bytes=_image(),
            hotel=hotel,
        )
        accepted = _post(client, connected, manifest["draft_id"], body)
        assert accepted.status_code == 200, accepted.text
        receipt = accepted.json()
        with closing(client.app.state.database.connect()) as connection:
            batch = connection.execute(
                "SELECT query_context_json,strategy_kind,strategy_area_id FROM hotel_list_batches WHERE id=?",
                (receipt["target_id"],),
            ).fetchone()
            stored_context = json.loads(batch["query_context_json"])
            assert stored_context["ranking_preference"] == "balanced"
            assert stored_context["strategy_kind"] == batch["strategy_kind"] == "balanced"
            assert stored_context["strategy_area_id"] == batch["strategy_area_id"] == hotel["area_id"]
        replay = _post(client, connected, manifest["draft_id"], body)
        assert replay.status_code == 200 and replay.json() == receipt


def test_all_mobile_inbox_endpoints_reject_cookie_auth_and_disabled_mobile_before_body_read(
    tmp_path: Path, monkeypatch
):
    import app.api.routes.mobile_inbox as mobile_inbox_route

    client, _hotel = mobile_client(tmp_path)
    draft_id = str(uuid.uuid4())
    calls = {"body_reader": 0}

    async def count_body_reads(_request):
        calls["body_reader"] += 1
        return b"{}"

    monkeypatch.setattr(mobile_inbox_route, "_read_bounded_body", count_body_reads)
    with client:
        client.cookies.set("session", "web-cookie-is-not-mobile-auth")
        paths = [
            ("GET", "/api/mobile/inbox/options"),
            ("POST", f"/api/mobile/inbox/drafts/{draft_id}"),
            ("GET", f"/api/mobile/inbox/drafts/{draft_id}/receipt"),
            ("GET", f"/api/mobile/inbox/drafts/{draft_id}/status"),
        ]
        for method, path in paths:
            response = client.request(method, path, content=b"{}")
            assert response.status_code == 401
            assert response.headers["cache-control"] == "no-store"
            assert response.json()["detail"]["error_code"] == "mobile_session_invalid"
        assert calls["body_reader"] == 0

        client.app.state.settings.mobile_enabled = False
        for method, path in paths:
            response = client.request(method, path, content=b"{}")
            assert response.status_code == 503
            assert response.headers["cache-control"] == "no-store"
            assert response.json()["detail"]["error_code"] == "mobile_disabled"
        assert calls["body_reader"] == 0


def test_raw_body_limit_ignores_forged_small_content_length(tmp_path: Path):
    from app.models.mobile_inbox import MAX_RAW_BODY_BYTES

    client, _hotel = mobile_client(tmp_path)
    with client:
        connected = _connect(client)
        raw = b" " * (MAX_RAW_BODY_BYTES + 1)
        response = client.post(
            f"/api/mobile/inbox/drafts/{uuid.uuid4()}",
            content=raw,
            headers={
                "Authorization": f"Bearer {connected['access_token']}",
                "Content-Type": "application/json",
                "Content-Length": "1",
            },
        )
        assert response.status_code == 413
        assert response.headers["cache-control"] == "no-store"
        assert response.json()["detail"]["error_code"] == "mobile_inbox_too_large"


def test_invalid_base64_manifest_hash_and_unknown_fields_are_400(tmp_path: Path):
    client, _hotel = mobile_client(tmp_path)
    with client:
        connected = _connect(client)
        picture = _image()
        manifest, _manifest_json, body, _ = _manifest(
            connected, purpose="knowledge_images", text=None, image_bytes=picture
        )
        draft_id = manifest["draft_id"]
        bad_base64 = json.loads(json.dumps(body))
        bad_base64["images"][0]["data_base64"] = "not-base64!"
        response = _post(client, connected, draft_id, bad_base64)
        assert response.status_code == 400
        assert response.json()["detail"]["error_code"] == "mobile_inbox_invalid"

        bad_hash = dict(body) | {"manifest_sha256": "0" * 64}
        response = _post(client, connected, draft_id, bad_hash)
        assert response.status_code == 400
        assert response.json()["detail"]["error_code"] == "mobile_inbox_invalid"

        unknown_outer = dict(body) | {"future": True}
        response = _post(client, connected, draft_id, unknown_outer)
        assert response.status_code == 400
        assert response.json()["detail"]["error_code"] == "mobile_inbox_invalid"

        manifest_json = body["manifest_json"]
        manifest = json.loads(manifest_json)
        manifest["unexpected"] = "forbidden"
        changed = json.dumps(manifest, ensure_ascii=False, separators=(",", ":"))
        unknown_inner = dict(body) | {
            "manifest_json": changed,
            "manifest_sha256": hashlib.sha256(changed.encode()).hexdigest(),
        }
        response = _post(client, connected, draft_id, unknown_inner)
        assert response.status_code == 400
        assert response.json()["detail"]["error_code"] == "mobile_inbox_invalid"
        with closing(client.app.state.database.connect()) as connection:
            assert connection.execute("SELECT COUNT(*) FROM mobile_inbox_receipts").fetchone()[0] == 0
            assert connection.execute("SELECT COUNT(*) FROM knowledge_items").fetchone()[0] == 0


def test_persisted_receipt_hash_and_shape_corruption_return_no_store_500(tmp_path: Path):
    client, _hotel = mobile_client(tmp_path)
    with client:
        connected = _connect(client)
        manifests = []
        receipts = []
        for text in ("receipt corruption hash", "receipt corruption shape"):
            manifest, _manifest_json, body, _ = _manifest(connected, text=text)
            response = _post(client, connected, manifest["draft_id"], body)
            assert response.status_code == 200
            manifests.append(manifest)
            receipts.append(response.json())
        with client.app.state.database.transaction() as connection:
            connection.execute("DROP TRIGGER mobile_inbox_receipts_no_update")
            connection.execute(
                "UPDATE mobile_inbox_receipts SET manifest_sha256=? WHERE draft_id=?",
                ("b" * 64, manifests[0]["draft_id"]),
            )
            malformed = json.dumps({"schema_version": 1, "unexpected": "shape"}, separators=(",", ":"))
            connection.execute(
                "UPDATE mobile_inbox_receipts SET manifest_json=?,manifest_sha256=? WHERE draft_id=?",
                (malformed, hashlib.sha256(malformed.encode()).hexdigest(), manifests[1]["draft_id"]),
            )
        headers = {"Authorization": f"Bearer {connected['access_token']}"}
        for draft in manifests:
            for suffix in ("receipt", "status"):
                response = client.get(
                    f"/api/mobile/inbox/drafts/{draft['draft_id']}/{suffix}", headers=headers
                )
                assert response.status_code == 500
                assert response.headers["cache-control"] == "no-store"
                assert response.json()["detail"]["error_code"] == "mobile_inbox_invalid"


def test_database_error_after_successful_commit_recovers_receipt_without_deleting_image(
    tmp_path: Path, monkeypatch
):
    from contextlib import contextmanager

    client, _hotel = mobile_client(tmp_path)
    with client:
        connected = _connect(client)
        picture = _image()
        manifest, _manifest_json, body, _ = _manifest(
            connected, purpose="knowledge_images", text=None, image_bytes=picture
        )
        database = client.app.state.database
        original_transaction = database.transaction
        counter = {"value": 0}

        @contextmanager
        def commit_then_report_ambiguous():
            counter["value"] += 1
            current = counter["value"]
            with original_transaction() as connection:
                yield connection
            if current == 3:
                raise DatabaseError("simulated lost commit acknowledgement")

        monkeypatch.setattr(database, "transaction", commit_then_report_ambiguous)
        response = _post(client, connected, manifest["draft_id"], body)
        assert response.status_code == 200
        receipt = response.json()
        assert counter["value"] == 3
        with closing(database.connect()) as connection:
            asset = connection.execute(
                "SELECT relative_path,sha256 FROM knowledge_assets WHERE item_id=?",
                (receipt["target_id"],),
            ).fetchone()
            assert asset["sha256"] == manifest["images"][0]["sha256"]
            assert connection.execute("SELECT COUNT(*) FROM mobile_inbox_receipts").fetchone()[0] == 1
        path = client.app.state.knowledge_item_repository.storage.root / asset["relative_path"]
        assert path.read_bytes() == picture


def test_migration_25_to_current_preserves_m2_and_existing_rows(tmp_path: Path, monkeypatch):
    import app.db as db_module

    migrations = db_module.MIGRATIONS
    latest = db_module.LATEST_SCHEMA_VERSION
    before_inbox_migration = tuple(item for item in migrations if item[0] < 26)
    monkeypatch.setattr(db_module, "MIGRATIONS", before_inbox_migration)
    monkeypatch.setattr(db_module, "LATEST_SCHEMA_VERSION", 25)
    database = Database(tmp_path)
    database.initialize()
    trip_id = TripRepository(database).save(_sample_plan())
    server_id = ServerIdentityRepository(database).get_or_create()
    now = _now()
    notebook_id = str(uuid.uuid4())
    receipt_id = str(uuid.uuid4())
    with database.transaction() as connection:
        connection.execute(
            """INSERT INTO mobile_notebook_backups(
                   notebook_id,trip_id,revision,server_id,payload_json,payload_sha256,
                   receipt_id,received_at) VALUES(?,?,1,?,'{}',?,?,?)""",
            (notebook_id, trip_id, server_id, "a" * 64, receipt_id, now),
        )
    with closing(database.connect()) as connection:
        before_trip = dict(connection.execute("SELECT * FROM trips WHERE id=?", (trip_id,)).fetchone())
        before_version = dict(connection.execute("SELECT * FROM trip_versions WHERE trip_id=?", (trip_id,)).fetchone())
        before_notebook = dict(connection.execute("SELECT * FROM mobile_notebook_backups").fetchone())

    monkeypatch.setattr(db_module, "MIGRATIONS", migrations)
    monkeypatch.setattr(db_module, "LATEST_SCHEMA_VERSION", latest)
    database.initialize()
    with closing(database.connect()) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == latest
        assert dict(connection.execute("SELECT * FROM trips WHERE id=?", (trip_id,)).fetchone()) == before_trip
        assert dict(connection.execute("SELECT * FROM trip_versions WHERE trip_id=?", (trip_id,)).fetchone()) == before_version
        assert dict(connection.execute("SELECT * FROM mobile_notebook_backups").fetchone()) == before_notebook
        assert connection.execute("SELECT server_id FROM server_identity WHERE id=1").fetchone()[0] == server_id
        assert connection.execute("SELECT COUNT(*) FROM mobile_inbox_receipts").fetchone()[0] == 0
        assert {row["table"] for row in connection.execute("PRAGMA foreign_key_list(mobile_inbox_receipts)")} == {
            "server_identity"
        }
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


def test_migration_26_ddl_failure_rolls_back(tmp_path: Path, monkeypatch):
    import app.db as db_module

    migrations = db_module.MIGRATIONS
    before_inbox_migration = tuple(item for item in migrations if item[0] < 26)
    database = Database(tmp_path)
    monkeypatch.setattr(db_module, "MIGRATIONS", before_inbox_migration)
    monkeypatch.setattr(db_module, "LATEST_SCHEMA_VERSION", 25)
    database.initialize()
    monkeypatch.setattr(
        db_module,
        "MIGRATIONS",
        before_inbox_migration + ((26, "CREATE TABLE mobile_inbox_receipts(id TEXT PRIMARY KEY);\nINVALID DDL;"),),
    )
    monkeypatch.setattr(db_module, "LATEST_SCHEMA_VERSION", 26)
    with pytest.raises(DatabaseError):
        database.initialize()
    with closing(database.connect()) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 25
        assert connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='mobile_inbox_receipts'"
        ).fetchone() is None
