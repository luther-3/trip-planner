"""M3 isolated real-HTTP fixture with the real shared worker and FakeProviders.

Reuses the M1 synthetic trip/SQLite seed and its split 8137 API / 8138 local
frontend-dist listeners. It never imports the production app factory, reads an
environment file, starts a background worker loop, writes production data, or
calls a real provider. The test-only run-once endpoint leases and dispatches
one actual shared SQLite Job through the existing domain pipelines.

Run from the repository root with the project virtualenv:
    .venv\\Scripts\\python.exe backend\\tests\\mobile_m3_real_server.py --dist frontend\\dist
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import closing
from datetime import date, datetime, timezone
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import sys
import gc
from threading import Thread
import uuid
import socket

from fastapi import FastAPI

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
BACKEND_ROOT = REPOSITORY_ROOT / "backend"
TESTS_ROOT = BACKEND_ROOT / "tests"
for search_path in (str(BACKEND_ROOT), str(TESTS_ROOT)):
    if str(search_path) not in sys.path:
        sys.path.insert(0, str(search_path))

from app.adapters.extraction.hotel_list_extractor import HotelListCardExtractor  # noqa: E402
from app.adapters.extraction.knowledge_extractor import KnowledgeExtractor  # noqa: E402
from app.adapters.ocr.base import OCRInput, OCRResult  # noqa: E402
from app.api.routes import mobile_inbox  # noqa: E402
from app.config import Settings  # noqa: E402
from app.db import Database  # noqa: E402
from app.models.hotels import HotelSearchContext, TransportPreference  # noqa: E402
from app.models.jobs import JobType  # noqa: E402
from app.repositories.hotel_list_repository import HotelListRepository  # noqa: E402
from app.repositories.job_repository import Job, JobRepository  # noqa: E402
from app.repositories.knowledge_job_repository import KnowledgeJobRepository  # noqa: E402
from app.repositories.knowledge_item_repository import KnowledgeItemRepository  # noqa: E402
from app.repositories.knowledge_repository import KnowledgeRepository  # noqa: E402
from app.repositories.mobile_inbox_repository import MobileInboxRepository  # noqa: E402
from app.services.hotel_image_tiler import HotelImageTiler  # noqa: E402
from app.services.hotel_list_pipeline import HotelListPipeline  # noqa: E402
from app.services.hotel_thin_flow import HotelThinFlowService  # noqa: E402
from app.services.job_dispatcher import JobDispatcher  # noqa: E402
from app.services.knowledge_pipeline import DefaultKnowledgePipeline  # noqa: E402
from app.services.ocr_service import OCRService  # noqa: E402
from app.storage.hotel_storage import HotelStorage  # noqa: E402
from app.storage.knowledge_storage import KnowledgeStorage  # noqa: E402
from app.workers.job_worker import JobWorker  # noqa: E402
from mobile_m1_real_server import (  # noqa: E402
    QA_ASSET_PORT,
    QA_HOST,
    QA_PASSWORD,
    QA_PORT,
    _assert_port_available,
    create_api_app as create_m1_api_app,
    create_asset_app,
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _m3_settings(data_dir: Path) -> Settings:
    return Settings(
        _env_file=None,
        app_env="test",
        app_access_password=QA_PASSWORD,
        mobile_enabled=True,
        app_data_dir=data_dir,
        app_frontend_dist=REPOSITORY_ROOT / "frontend" / "dist",
        job_worker_enabled=False,
        knowledge_worker_enabled=False,
        docs_enabled=False,
        knowledge_enable_image_upload=True,
        knowledge_image_max_count=4,
        knowledge_image_max_bytes=10 * 1024 * 1024,
        knowledge_image_max_pixels=25_000_000,
        knowledge_storage_quota_mb=64,
        hotel_enabled=True,
        hotel_enable_image_upload=True,
        hotel_list_enabled=True,
        hotel_thin_flow_enabled=True,
        hotel_list_image_max_count=3,
        hotel_image_max_count=4,
        hotel_image_max_bytes=10 * 1024 * 1024,
        hotel_image_max_pixels=25_000_000,
        hotel_storage_quota_mb=64,
    )


def _seed_selected_hotel_target(database: Database, trip_id: str) -> dict[str, str]:
    from app.repositories.trip_repository import TripRepository

    snapshot = TripRepository(database).get_current_snapshot(trip_id)
    if snapshot is None:
        raise RuntimeError("M1 synthetic trip seed is missing")
    context = HotelSearchContext(
        check_in_date=date.fromisoformat(snapshot.plan.start_date),
        check_out_date=date.fromisoformat(snapshot.plan.end_date),
        adults=1,
        children=0,
        rooms=1,
        currency="CNY",
        max_total_price_minor=50000,
        transportation=TransportPreference.PUBLIC_TRANSIT,
        center_preference=False,
    )
    context_json = json.dumps(
        context.model_dump(mode="json"),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    context_hash = hashlib.sha256(context_json.encode("utf-8")).hexdigest()
    session_id = str(uuid.uuid4())
    area_id = str(uuid.uuid4())
    now = _now()
    with database.transaction() as connection:
        connection.execute(
            """INSERT INTO hotel_search_sessions(
                   id,trip_id,trip_version_id,trip_version_no,plan_hash,status,
                   transportation,context_json,context_hash,config_snapshot,
                   idempotency_key_hash,request_hash,created_at,updated_at)
               VALUES(?,?,?,?,?,'ready',?,?,?,?,?,?,?,?)""",
            (
                session_id,
                snapshot.trip_id,
                snapshot.version_id,
                snapshot.version_no,
                snapshot.plan_hash,
                context.transportation.value,
                context_json,
                context_hash,
                _json({"thin_flow_compat": True}),
                hashlib.sha256(f"m3-fixture-session:{session_id}".encode()).hexdigest(),
                hashlib.sha256(f"m3-fixture-request:{session_id}".encode()).hexdigest(),
                now,
                now,
            ),
        )
        connection.execute(
            """INSERT INTO hotel_recommended_areas(
                   id,session_id,purpose,name,center_longitude,center_latitude,
                   radius_meters,source_kind,selection_status,metrics_json,created_at,updated_at)
               VALUES(?,?,'main','M3 QA 已选区域',106.58,29.56,1500,
                      'derived','accepted',?,?,?)""",
            (
                area_id,
                session_id,
                _json({"strategy_kind": "balanced", "strategy_label": "QA均衡区域"}),
                now,
                now,
            ),
        )
        # This is only a synthetic existing session/accepted area. It does not
        # enqueue discovery or any job; M3 only tests the list-processing Job.
        list_context = HotelThinFlowService.list_context_in_connection(connection, session_id)
    return {
        "session_id": session_id,
        "trip_id": snapshot.trip_id,
        "trip_version_id": snapshot.version_id,
        "plan_hash": snapshot.plan_hash,
        "area_id": area_id,
        "context_hash": hashlib.sha256(list_context.model_dump_json().encode("utf-8")).hexdigest(),
        "city": snapshot.plan.city,
        "area_name": "M3 QA 已选区域",
        "strategy_label": "QA均衡区域",
    }


class _FakeKnowledgeOCR:
    def __init__(self, counters: dict[str, int], instances: dict[str, int]) -> None:
        self.counters = counters
        instances["knowledge_ocr"] += 1
        self.provider = "m3-fake-knowledge-ocr"
        self.model_id = "m3-fake-ocr-v1"

    async def recognize(self, image: OCRInput) -> OCRResult:
        self.counters["knowledge_ocr"] += 1
        return OCRResult(
            sequence_no=image.sequence_no,
            text="M3隔离测试：重庆旅行资料。",
            provider=self.provider,
            model_id=self.model_id,
        )


class _FakeHotelOCR:
    def __init__(self, counters: dict[str, int], instances: dict[str, int]) -> None:
        self.counters = counters
        instances["hotel_ocr"] += 1

    async def recognize(self, image: OCRInput) -> OCRResult:
        self.counters["hotel_ocr"] += 1
        return OCRResult(
            sequence_no=image.sequence_no,
            text="QA酒店",
            provider="m3-fake-hotel-ocr",
            model_id="m3-fake-ocr-v1",
        )


class _FakeKnowledgeModel:
    provider = "m3-fake-knowledge-extractor"
    model_id = "m3-fake-extract-v1"

    def __init__(self, counters: dict[str, int], instances: dict[str, int]) -> None:
        self.counters = counters
        instances["knowledge_extractor"] += 1

    async def complete(self, _prompt: str) -> str:
        self.counters["knowledge_extract"] += 1
        return '{"entities":[]}'


class _FakeHotelModel:
    provider = "m3-fake-hotel-extractor"
    model_id = "m3-fake-hotel-extract-v1"

    def __init__(self, counters: dict[str, int], instances: dict[str, int]) -> None:
        self.counters = counters
        instances["hotel_extractor"] += 1

    async def complete(self, prompt: str) -> str:
        self.counters["hotel_extract"] += 1
        marker = "<UNTRUSTED_SOURCE>\n"
        start_source = prompt.rfind(marker)
        source_start = start_source + len(marker) if start_source >= 0 else 0
        source_end = prompt.find("\n</UNTRUSTED_SOURCE>", source_start)
        source = prompt[source_start:source_end] if source_end >= 0 else prompt[source_start:]
        name = "QA酒店"
        start = source.find(name)
        if start < 0:
            return '{"cards":[]}'
        response = {
            "cards": [
                {
                    "hotel_name": name,
                    "card_order": 0,
                    "completeness": "complete",
                    "evidence_spans": {
                        "hotel_name": {
                            "start": start,
                            "end": start + len(name),
                            "exact_text": name,
                        }
                    },
                }
            ]
        }
        return json.dumps(response, ensure_ascii=False)


def _preservation_summary(database: Database) -> dict[str, dict[str, object]]:
    selected = (
        "trips",
        "trip_versions",
        "mobile_notebook_backups",
        "readiness_runs",
        "readiness_actions",
        "ticket_runs",
        "ticket_items",
    )
    result: dict[str, dict[str, object]] = {}
    with closing(database.connect()) as connection:
        available = {
            row["name"]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        for table in selected:
            if table not in available:
                continue
            rows = [dict(row) for row in connection.execute(f'SELECT * FROM "{table}" ORDER BY rowid')]
            encoded = json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
            result[table] = {
                "row_count": len(rows),
                "sha256": hashlib.sha256(encoded.encode("utf-8")).hexdigest(),
            }
    return result


def create_m3_api_app(data_dir: Path, asset_origin: str) -> FastAPI:
    """Layer M3 on the real M1 temporary seed; no production app/lifespan."""
    application = create_m1_api_app(data_dir, asset_origin)
    # The inherited M1 state route describes its own no-provider fixture. M3
    # reports its actual fake-provider and worker facts at /__fixture/inbox-state.
    application.router.routes = [
        route for route in application.router.routes
        if getattr(route, "path", None) != "/__fixture/state"
    ]
    database: Database = application.state.database
    settings = _m3_settings(data_dir)
    application.state.settings = settings
    trip_id = application.state.trip_repository.get_current_snapshot(
        next(iter(_trip_ids(database)))
    ).trip_id
    hotel_target = _seed_selected_hotel_target(database, trip_id)

    knowledge_storage = KnowledgeStorage(
        data_dir,
        max_bytes=settings.knowledge_image_max_bytes,
        max_count=settings.knowledge_image_max_count,
        max_pixels=settings.knowledge_image_max_pixels,
        quota_bytes=settings.knowledge_storage_quota_mb * 1024 * 1024,
    )
    knowledge_items = KnowledgeItemRepository(database, knowledge_storage)
    hotel_storage = HotelStorage(
        data_dir,
        max_bytes=settings.hotel_image_max_bytes,
        max_count=settings.hotel_list_image_max_count,
        max_pixels=settings.hotel_image_max_pixels,
        quota_bytes=settings.hotel_storage_quota_mb * 1024 * 1024,
    )
    hotel_lists = HotelListRepository(
        database,
        hotel_storage,
        HotelImageTiler(
            tile_height=settings.hotel_list_tile_height_px,
            overlap=settings.hotel_list_tile_overlap_px,
            max_tiles=settings.hotel_list_max_tiles,
        ),
        job_max_attempts=settings.hotel_job_max_attempts,
    )
    inbox = MobileInboxRepository(
        database,
        settings,
        server_id=application.state.mobile_server_id,
        knowledge_items=knowledge_items,
        hotel_lists=hotel_lists,
    )
    application.state.mobile_inbox_repository = inbox
    application.include_router(mobile_inbox.router, prefix="/api")

    fake_calls = {
        "knowledge_ocr": 0,
        "knowledge_extract": 0,
        "hotel_ocr": 0,
        "hotel_extract": 0,
    }
    fake_instances = {
        "knowledge_ocr": 0,
        "knowledge_extractor": 0,
        "hotel_ocr": 0,
        "hotel_extractor": 0,
    }
    event_log: list[dict[str, str]] = []
    knowledge_jobs = KnowledgeJobRepository(database)
    knowledge_ocr_provider = _FakeKnowledgeOCR(fake_calls, fake_instances)
    knowledge_extraction_model = _FakeKnowledgeModel(fake_calls, fake_instances)
    hotel_ocr_provider = _FakeHotelOCR(fake_calls, fake_instances)
    hotel_extraction_model = _FakeHotelModel(fake_calls, fake_instances)
    knowledge_pipeline = DefaultKnowledgePipeline(
        item_repository=knowledge_items,
        job_repository=knowledge_jobs,
        knowledge_repository=KnowledgeRepository(database),
        extractor=KnowledgeExtractor(knowledge_extraction_model),
        ocr_service=OCRService(
            database, knowledge_ocr_provider, knowledge_storage.root
        ),
        max_attempts=settings.knowledge_job_max_attempts,
    )
    hotel_pipeline = HotelListPipeline(
        hotel_lists,
        HotelListCardExtractor(hotel_extraction_model),
        ocr_provider=hotel_ocr_provider,
    )
    dispatcher = JobDispatcher()

    async def handle_knowledge(job: Job) -> None:
        event_log.append({"job_id": job.id, "target_kind": job.target_kind.value,
                          "target_id": job.target_id, "job_type": job.job_type.value})
        await knowledge_pipeline.process(knowledge_jobs._from_job(job))

    async def handle_hotel_list(job: Job) -> None:
        event_log.append({"job_id": job.id, "target_kind": job.target_kind.value,
                          "target_id": job.target_id, "job_type": job.job_type.value})
        await hotel_pipeline.process(job)
        merge = hotel_lists.merge_for_batch(job.target_id)
        hotel_lists.save_merge_result(job.target_id, merge)

    dispatcher.register(JobType.KNOWLEDGE_OCR, handle_knowledge)
    dispatcher.register(JobType.KNOWLEDGE_EXTRACT, handle_knowledge)
    dispatcher.register(JobType.HOTEL_LIST_PROCESS, handle_hotel_list)
    worker = JobWorker(
        JobRepository(database), dispatcher, poll_seconds=3600, lease_seconds=60
    )
    application.state.job_worker = worker
    worker_metrics = {"run_once_calls": 0}
    m1_m2_baseline = _preservation_summary(database)

    @application.get("/__fixture/inbox-state")
    def inbox_state() -> dict[str, object]:
        with closing(database.connect()) as connection:
            receipts = [dict(row) for row in connection.execute(
                """SELECT draft_id,server_id,manifest_sha256,receipt_id,purpose,
                          target_kind,target_id,initial_job_id,received_at
                     FROM mobile_inbox_receipts ORDER BY received_at,draft_id"""
            )]
            knowledge = [dict(row) for row in connection.execute(
                "SELECT id,input_type,status,created_at FROM knowledge_items ORDER BY created_at,id"
            )]
            knowledge_assets = [dict(row) for row in connection.execute(
                "SELECT id,item_id,sequence_no,sha256,byte_size,mime_type FROM knowledge_assets ORDER BY item_id,sequence_no"
            )]
            knowledge_artifacts = [dict(row) for row in connection.execute(
                "SELECT item_id,kind,version,provider,model_id FROM knowledge_artifacts ORDER BY item_id,kind,version"
            )]
            hotel_batches = [dict(row) for row in connection.execute(
                "SELECT id,session_id,status,source_platform,content_hash,query_context_hash FROM hotel_list_batches ORDER BY created_at,id"
            )]
            hotel_assets = [dict(row) for row in connection.execute(
                "SELECT id,batch_id,sha256,byte_size,mime_type FROM hotel_list_assets ORDER BY batch_id,sequence_no"
            )]
            hotel_slices = [dict(row) for row in connection.execute(
                "SELECT id,batch_id,status,source_hash FROM hotel_list_slices ORDER BY batch_id,sequence_no"
            )]
            jobs = [dict(row) for row in connection.execute(
                """SELECT id,target_kind,target_id,job_type,status,attempt_count,
                          cancel_requested,error_code FROM jobs ORDER BY created_at,id"""
            )]
        return {
            "hotel_targets": [item.model_dump(mode="json") for item in inbox.options().hotel_targets],
            "receipts": receipts,
            "knowledge_items": knowledge,
            "knowledge_assets": knowledge_assets,
            "knowledge_artifacts": knowledge_artifacts,
            "hotel_batches": hotel_batches,
            "hotel_assets": hotel_assets,
            "hotel_slices": hotel_slices,
            "shared_jobs": jobs,
            "shared_job_count": len(jobs),
            "providers": {
                "real_provider_calls": 0,
                "fake_calls": dict(fake_calls),
                "fake_instances": dict(fake_instances),
            },
            "worker": {
                "background_started": worker._task is not None,
                "run_once_calls": worker_metrics["run_once_calls"],
                "active_job_id": worker._active_job.id if worker._active_job else None,
            },
            "m1_m2_baseline": m1_m2_baseline,
            "m1_m2_current": _preservation_summary(database),
        }

    @application.post("/__fixture/worker/run-once")
    def run_shared_worker_once() -> dict[str, object]:
        worker_metrics["run_once_calls"] += 1
        event_count = len(event_log)
        processed = asyncio.run(worker.run_once())
        event = event_log[-1] if len(event_log) > event_count else None
        job_state = None
        domain_status = None
        if event:
            with closing(database.connect()) as connection:
                job_row = connection.execute(
                    "SELECT status,error_code FROM jobs WHERE id=?", (event["job_id"],)
                ).fetchone()
                if event["target_kind"] == "knowledge_item":
                    target = connection.execute(
                        "SELECT status FROM knowledge_items WHERE id=?", (event["target_id"],)
                    ).fetchone()
                elif event["target_kind"] == "hotel_list_batch":
                    target = connection.execute(
                        "SELECT status FROM hotel_list_batches WHERE id=?", (event["target_id"],)
                    ).fetchone()
                else:
                    target = None
            job_state = dict(job_row) if job_row else None
            domain_status = target["status"] if target else None
        return {
            "processed": processed,
            "event": event,
            "job": job_state,
            "domain_status": domain_status,
            "worker_background_started": worker._task is not None,
            "real_provider_calls": 0,
            "fake_provider_calls": dict(fake_calls),
        }

    return application


def _trip_ids(database: Database) -> list[str]:
    with closing(database.connect()) as connection:
        return [row[0] for row in connection.execute("SELECT id FROM trips ORDER BY created_at,id")]


def _check_fixture_seed() -> None:
    with TemporaryDirectory(prefix="trip-mobile-m3-seedcheck-") as temporary_dir:
        data_dir = Path(temporary_dir) / "isolated-data"
        app = create_m3_api_app(data_dir, f"http://{QA_HOST}:{QA_ASSET_PORT}")
        try:
            state = app.state.mobile_inbox_repository.options()
            with closing(app.state.database.connect()) as connection:
                counts = {
                    "trips": connection.execute("SELECT COUNT(*) FROM trips").fetchone()[0],
                    "versions": connection.execute("SELECT COUNT(*) FROM trip_versions").fetchone()[0],
                    "hotel_sessions": connection.execute("SELECT COUNT(*) FROM hotel_search_sessions").fetchone()[0],
                    "hotel_areas": connection.execute("SELECT COUNT(*) FROM hotel_recommended_areas").fetchone()[0],
                    "jobs": connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0],
                }
            assert counts == {"trips": 1, "versions": 1, "hotel_sessions": 1, "hotel_areas": 1, "jobs": 0}
            assert len(state.hotel_targets) == 1
            print(
                "M3 isolated fixture seed OK: "
                + json.dumps({"counts": counts, "hotel_target": state.hotel_targets[0].model_dump(mode="json")}, ensure_ascii=False)
            )
        finally:
            del app
            gc.collect()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dist",
        type=Path,
        default=REPOSITORY_ROOT / "frontend" / "dist",
        help="Existing production frontend dist; this helper never builds it.",
    )
    parser.add_argument("--check-fixture-seed", action="store_true")
    args = parser.parse_args()
    if args.check_fixture_seed:
        _check_fixture_seed()
        return

    _assert_port_available(QA_HOST, QA_PORT)
    _assert_port_available(QA_HOST, QA_ASSET_PORT)
    try:
        import uvicorn
    except ImportError as exc:
        raise SystemExit("uvicorn is required in the backend project virtualenv") from exc

    async def serve() -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as api_socket, socket.socket(
            socket.AF_INET, socket.SOCK_STREAM
        ) as asset_socket:
            api_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            asset_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            api_socket.bind((QA_HOST, QA_PORT))
            asset_socket.bind((QA_HOST, QA_ASSET_PORT))
            api_socket.listen(128)
            asset_socket.listen(128)
            with TemporaryDirectory(prefix="trip-mobile-m3-qa-") as temporary_dir:
                data_dir = Path(temporary_dir) / "isolated-data"
                asset_origin = f"http://{QA_HOST}:{QA_ASSET_PORT}"
                api_app = create_m3_api_app(data_dir, asset_origin)
                asset_app = create_asset_app(args.dist.resolve())
                api_server = uvicorn.Server(
                    uvicorn.Config(api_app, host=QA_HOST, port=QA_PORT, log_level="warning", lifespan="off")
                )
                asset_server = uvicorn.Server(
                    uvicorn.Config(asset_app, host=QA_HOST, port=QA_ASSET_PORT, log_level="warning", lifespan="off")
                )
                api_app.state.uvicorn_server = api_server
                asset_app.state.uvicorn_server = asset_server
                asset_thread = Thread(
                    target=asset_server.run,
                    kwargs={"sockets": [asset_socket]},
                    name="m3-qa-assets",
                    daemon=False,
                )
                print(f"M3 isolated mobile API: http://{QA_HOST}:{QA_PORT}", flush=True)
                print(f"M3 production-dist browser assets: {asset_origin}/mobile/inbox", flush=True)
                print(f"Temporary SQLite: {data_dir / 'trip_planner.sqlite3'}", flush=True)
                print("M1 synthetic seed reused; one selected fake hotel target; no .env or real Provider.", flush=True)
                print("Shared JobWorker is controlled only by POST /__fixture/worker/run-once.", flush=True)
                try:
                    asset_thread.start()
                    for _ in range(500):
                        if asset_server.started:
                            break
                        if not asset_thread.is_alive():
                            raise RuntimeError("local asset listener exited during startup")
                        await asyncio.sleep(0.01)
                    else:
                        raise TimeoutError("local asset listener did not become ready")
                    await api_server.serve(sockets=[api_socket])
                    await asyncio.to_thread(asset_thread.join)
                finally:
                    if not api_server.should_exit:
                        api_server.should_exit = True
                    if not asset_server.should_exit:
                        asset_server.should_exit = True
                    if asset_thread.is_alive():
                        await asyncio.to_thread(asset_thread.join, 10)
                    del api_app, asset_app, api_server, asset_server, data_dir, asset_origin
                    gc.collect()

    asyncio.run(serve())


if __name__ == "__main__":
    main()
