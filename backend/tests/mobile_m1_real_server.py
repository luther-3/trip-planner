"""Small, isolated real-HTTP server for the M1 mobile browser acceptance spec.

This fixture intentionally does not call the production ``create_app`` or enter
its lifespan: it uses a fresh temporary SQLite database and mounts the actual
mobile router on 127.0.0.1:8137. The already-built frontend ``dist`` is served
separately on 127.0.0.1:8138; keeping that listener alive after stopping the
API stands in for app-bundled local resources, not a native-device test. No
environment file, Provider, production database, or Worker is read or started.

Run from the repository root with the backend virtualenv:
    .venv\\Scripts\\python.exe backend\\tests\\mobile_m1_real_server.py
"""

from __future__ import annotations

import argparse
import asyncio
from collections import defaultdict, deque
from contextlib import closing
from datetime import datetime, timezone
import gc
import hashlib
import json
import socket
import sys
from threading import Thread
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
BACKEND_ROOT = REPOSITORY_ROOT / "backend"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.api.routes import mobile  # noqa: E402
from app.db import Database  # noqa: E402
from app.models.schemas import (  # noqa: E402
    Attraction,
    DayPlan,
    Hotel,
    Location,
    Meal,
    TripPlan,
)
from app.repositories.server_identity_repository import ServerIdentityRepository  # noqa: E402
from app.repositories.session_repository import SessionRepository  # noqa: E402
from app.repositories.trip_repository import TripRepository  # noqa: E402
from app.services.mobile_snapshot_reader import MobileSnapshotReader  # noqa: E402


QA_HOST = "127.0.0.1"
QA_PORT = 8137
QA_ASSET_PORT = 8138
QA_PASSWORD = "m1-isolated-qa-password"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _build_plan(version: int = 1) -> TripPlan:
    suffix = "" if version == 1 else f" v{version}"
    day_one = "2026-11-06"
    day_two = "2026-11-07"
    hotel_name = "QA酒店·山城中心旅店"
    hotel_address = "重庆市渝中区测试路 10 号"
    return TripPlan(
        city="重庆",
        start_date=day_one,
        end_date=day_two,
        days=[
            DayPlan(
                date=day_one,
                day_index=0,
                description="M1隔离验收用合成行程；不是实际旅行建议。",
                transportation="步行与地铁（QA合成文本）",
                accommodation=hotel_name,
                hotel=Hotel(
                    name=hotel_name,
                    address=hotel_address,
                    location=Location(longitude=106.579, latitude=29.558),
                    price_range="QA合成价格",
                    rating="QA数据",
                    type="QA样例",
                ),
                attractions=[
                    Attraction(
                        name=f"QA景点·洪崖洞体验区{suffix}",
                        address="重庆市渝中区嘉滨路 QA 入口",
                        location=Location(longitude=106.573, latitude=29.563),
                        visit_duration=90,
                        description="M1验收景点 A：合成文本，用于检查离线落盘。",
                        category="QA景点",
                        poi_id="qa-attraction-001",
                    ),
                    Attraction(
                        name=f"QA景点·解放碑步行区{suffix}",
                        address="重庆市渝中区民族路 QA 入口",
                        location=Location(longitude=106.581, latitude=29.558),
                        visit_duration=75,
                        description="M1验收景点 B：合成文本，用于检查完整清单。",
                        category="QA景点",
                        poi_id="qa-attraction-002",
                    ),
                ],
                meals=[
                    Meal(
                        type="breakfast",
                        name="QA早餐·酒店简餐",
                        address=hotel_address,
                        description="测试提示：早餐信息为合成数据。",
                    ),
                    Meal(
                        type="lunch",
                        name="QA餐厅·山城小面馆",
                        address="重庆市渝中区测试街 1 号",
                        description="测试餐食 A：合成数据。",
                    ),
                    Meal(
                        type="dinner",
                        name="QA餐厅·江边家常菜",
                        address="重庆市渝中区测试街 2 号",
                        description="测试餐食 B：合成数据。",
                    ),
                ],
            ),
            DayPlan(
                date=day_two,
                day_index=1,
                description="第二天完整性校验用合成安排。",
                transportation="地铁（QA合成文本）",
                accommodation=hotel_name,
                hotel=Hotel(
                    name=hotel_name,
                    address=hotel_address,
                    location=Location(longitude=106.579, latitude=29.558),
                    price_range="QA合成价格",
                    rating="QA数据",
                    type="QA样例",
                ),
                attractions=[
                    Attraction(
                        name=f"QA景点·长江索道观察点{suffix}",
                        address="重庆市渝中区新华路 QA 入口",
                        location=Location(longitude=106.582, latitude=29.554),
                        visit_duration=60,
                        description="M1验收景点 C：合成文本。",
                        category="QA景点",
                        poi_id="qa-attraction-003",
                    )
                ],
                meals=[
                    Meal(
                        type="breakfast",
                        name="QA早餐·酒店简餐",
                        address=hotel_address,
                        description="测试提示：早餐信息为合成数据。",
                    ),
                    Meal(
                        type="lunch",
                        name="QA餐厅·测试火锅店",
                        address="重庆市渝中区测试路 3 号",
                        description="测试餐食 C：合成数据。",
                    ),
                    Meal(
                        type="dinner",
                        name="QA餐厅·测试烧烤店",
                        address="重庆市渝中区测试路 4 号",
                        description="测试餐食 D：合成数据。",
                    ),
                ],
            ),
        ],
        overall_suggestions="仅用于M1隔离HTTP验收，不含真实交通、营业或票价核验。",
    )


def _seed_readiness_and_ticket(
    database: Database,
    *,
    trip_id: str,
    version_id: str,
    version_no: int,
    plan_hash: str,
) -> tuple[str, str]:
    """Add completed same-version read models; no producer/job is invoked."""
    now = _now()
    readiness_id = str(uuid.uuid4())
    readiness_action_id = str(uuid.uuid4())
    ticket_run_id = str(uuid.uuid4())
    ticket_item_id = str(uuid.uuid4())
    item_key = hashlib.sha256(f"m1-qa-{readiness_id}".encode()).hexdigest()
    request_hash = hashlib.sha256(f"m1-qa-request-{readiness_id}".encode()).hexdigest()

    with database.transaction() as connection:
        connection.execute(
            """INSERT INTO readiness_runs(
                id,trip_id,trip_version_id,trip_version_no,plan_hash,
                producer_versions_json,config_snapshot,status,idempotency_key_hash,
                request_hash,summary_json,created_at,finished_at,updated_at
            ) VALUES(?,?,?,?,?,?,?,'ready',?,?,?,?,?,?)""",
            (
                readiness_id,
                trip_id,
                version_id,
                version_no,
                plan_hash,
                _json({"fixture": "m1-real-http-qa"}),
                _json({"fixture": True}),
                item_key,
                request_hash,
                _json({"fixture": "synthetic readiness"}),
                now,
                now,
                now,
            ),
        )
        connection.execute(
            """INSERT INTO readiness_actions(
                id,readiness_run_id,action_key,origin,domain,action_type,
                target_kind,target_pointer,target_label,target_hash,title,description,
                severity,official_open_at,official_deadline,suggested_check_at,
                deadline_kind,trusted_url,materials_json,source_rule,source_rule_version,created_at
            ) VALUES(?,?,?,'system','manual','document_prepare','attraction',?,?,?,?,?,
                     'important',NULL,NULL,?,'suggested','https://qa.invalid/readiness',?,
                     'm1-qa-fixture','m1-qa-v1',?)""",
            (
                readiness_action_id,
                readiness_id,
                "m1-qa-prepare-identity",
                "/days/0/attractions/0",
                "QA景点·洪崖洞体验区",
                hashlib.sha256(b"qa-attraction-001").hexdigest(),
                "QA准备事项·随身证件",
                "用于核对同版本准备清单是否随快照落盘；不是实际要求。",
                (datetime(2026, 11, 5, 10, tzinfo=timezone.utc)).isoformat(),
                _json(["QA清单材料"]),
                now,
            ),
        )
        connection.execute(
            """INSERT INTO readiness_action_evidence(
                id,action_id,source_kind,source_ref,authority,title,excerpt,
                fact_snapshot_json,captured_at,valid_until,content_hash,created_at
            ) VALUES(?,?,'official_page','m1-qa-readiness','official',?,?,?,?,?,?,?)""",
            (
                str(uuid.uuid4()),
                readiness_action_id,
                "QA合成来源",
                "仅用于验收；不得当作真实官方信息。",
                _json({"fixture": True}),
                now,
                (datetime(2026, 11, 20, tzinfo=timezone.utc)).isoformat(),
                hashlib.sha256(b"qa-readiness-evidence").hexdigest(),
                now,
            ),
        )
        connection.execute(
            """INSERT INTO ticket_runs(
                id,trip_id,trip_version_id,trip_version_no,plan_hash,
                config_snapshot,provider_budget_json,extractor_version,rules_version,
                status,idempotency_key_hash,request_hash,summary_json,created_at,
                started_at,finished_at,updated_at
            ) VALUES(?,?,?,?,?,?,?,'m1-qa-extractor','m1-qa-rules','ready',?,?,?,?,?,?,?)""",
            (
                ticket_run_id,
                trip_id,
                version_id,
                version_no,
                plan_hash,
                _json({"fixture": True}),
                _json({"fixture": True, "calls": 0}),
                hashlib.sha256(f"m1-ticket-{ticket_run_id}".encode()).hexdigest(),
                hashlib.sha256(f"m1-ticket-request-{ticket_run_id}".encode()).hexdigest(),
                _json({"fixture": "synthetic ticket"}),
                now,
                now,
                now,
                now,
            ),
        )
        connection.execute(
            """INSERT INTO ticket_items(
                id,run_id,target_pointer,target_label,target_hash,visit_date,
                requirement,real_name_status,release_rule_json,official_open_at,
                official_deadline,suggested_check_at,official_url,materials_json,
                ticket_price_text,rule_text,status,checked_at,valid_until,item_version
            ) VALUES(?,?,?,? ,?,'2026-11-06','paid_ticket','unknown',?,NULL,NULL,?, ?,?,
                     'QA合成价格','QA合成票务规则（非真实）','confirmed',?,?,1)""",
            (
                ticket_item_id,
                ticket_run_id,
                "/days/0/attractions/0",
                "QA景点·洪崖洞体验区",
                hashlib.sha256(b"qa-attraction-001").hexdigest(),
                _json({"kind": "unknown", "timezone": "Asia/Shanghai"}),
                (datetime(2026, 11, 5, 10, tzinfo=timezone.utc)).isoformat(),
                "https://qa.invalid/tickets",
                _json(["QA合成材料"]),
                now,
                (datetime(2026, 11, 20, tzinfo=timezone.utc)).isoformat(),
            ),
        )
        connection.execute(
            """INSERT INTO ticket_evidence(
                id,item_id,source_kind,authority,source_ref,source_url,title,excerpt,
                fact_json,captured_at,valid_until,content_hash,is_stale
            ) VALUES(?,?,'official','official','m1-qa-ticket','https://qa.invalid/tickets',
                    'QA合成票务来源','非真实官方资料，仅供快照验收。',?,?,?,?,0)""",
            (
                str(uuid.uuid4()),
                ticket_item_id,
                _json({"fixture": True}),
                now,
                (datetime(2026, 11, 20, tzinfo=timezone.utc)).isoformat(),
                hashlib.sha256(b"qa-ticket-evidence").hexdigest(),
            ),
        )

    return readiness_id, ticket_run_id


def _insert_next_version(database: Database, trip_id: str) -> dict[str, str | int]:
    plan = _build_plan(version=2)
    plan_json = _json(plan.model_dump(mode="json"))
    plan_hash = hashlib.sha256(plan_json.encode("utf-8")).hexdigest()
    now = _now()
    version_id = str(uuid.uuid4())
    with database.transaction() as connection:
        current = connection.execute(
            """SELECT t.current_version_id,v.version_no FROM trips t
               JOIN trip_versions v ON v.id=t.current_version_id WHERE t.id=?""",
            (trip_id,),
        ).fetchone()
        if current is None:
            raise HTTPException(status_code=404, detail="fixture trip not found")
        version_no = int(current["version_no"]) + 1
        connection.execute(
            """INSERT INTO trip_versions(
                id,trip_id,version_no,parent_version_id,plan_schema_version,plan_hash,
                city,start_date,end_date,plan_json,created_at,generation_source,planning_run_id
            ) VALUES(?,?,?, ?,1,?,?,?,?,?,?,'legacy',NULL)""",
            (
                version_id,
                trip_id,
                version_no,
                current["current_version_id"],
                plan_hash,
                plan.city,
                plan.start_date,
                plan.end_date,
                plan_json,
                now,
            ),
        )
        connection.execute(
            """UPDATE trips SET current_version_id=?,updated_at=?,schema_version=1,
               city=?,start_date=?,end_date=?,plan_json=? WHERE id=?""",
            (version_id, now, plan.city, plan.start_date, plan.end_date, plan_json, trip_id),
        )
    return {
        "trip_id": trip_id,
        "trip_version_id": version_id,
        "version_no": version_no,
        "plan_hash": plan_hash,
    }


def create_api_app(data_dir: Path, asset_origin: str) -> FastAPI:
    database = Database(data_dir)
    database.initialize()
    trips = TripRepository(database)
    trip_id = trips.save(_build_plan())
    snapshot = trips.get_current_snapshot(trip_id)
    assert snapshot is not None
    readiness_id, ticket_run_id = _seed_readiness_and_ticket(
        database,
        trip_id=trip_id,
        version_id=snapshot.version_id,
        version_no=snapshot.version_no,
        plan_hash=snapshot.plan_hash,
    )

    application = FastAPI(title="M1 isolated real-HTTP QA fixture")
    # These are the only dependencies read by the actual mobile router. They
    # point exclusively at this helper's temp SQLite and synthetic fixture.
    application.state.settings = SimpleNamespace(
        mobile_enabled=True,
        readiness_enabled=True,
        ticket_enabled=True,
        app_access_password=QA_PASSWORD,
        app_session_days=1,
    )
    application.state.database = database
    application.state.trip_repository = trips
    application.state.mobile_server_id = ServerIdentityRepository(database).get_or_create()
    application.state.session_repository = SessionRepository(
        database, password=QA_PASSWORD, server_id=application.state.mobile_server_id,
    )
    application.state.login_failures = defaultdict(deque)
    application.include_router(mobile.router, prefix="/api")
    application.add_middleware(
        CORSMiddleware,
        allow_origins=[asset_origin],
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
    )
    application.state.uvicorn_server = None

    @application.get("/__fixture/state")
    def fixture_state() -> dict[str, object]:
        with closing(database.connect()) as connection:
            job_count = connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
            current = connection.execute(
                "SELECT current_version_id FROM trips WHERE id=?", (trip_id,)
            ).fetchone()
        return {
            "trip_id": trip_id,
            "version_id": current["current_version_id"] if current else None,
            "readiness_run_id": readiness_id,
            "ticket_run_id": ticket_run_id,
            "job_count": job_count,
            "providers_instantiated": False,
            "worker_started": False,
            "database_path": str(database.path),
        }

    @application.post("/__fixture/advance")
    def advance_fixture() -> dict[str, str | int]:
        """Publish another synthetic immutable version to exercise failed sync."""
        return _insert_next_version(database, trip_id)

    @application.post("/__fixture/stop-api")
    def stop_api(background_tasks: BackgroundTasks) -> dict[str, bool]:
        """Stop only this isolated API listener after returning the response."""
        server = application.state.uvicorn_server
        if server is None:
            raise HTTPException(status_code=503, detail="fixture server not ready")
        background_tasks.add_task(_request_server_stop, server)
        return {"stopping": True}

    return application


def _request_server_stop(server) -> None:
    server.should_exit = True


def create_asset_app(dist_dir: Path) -> FastAPI:
    if not dist_dir.is_dir() or not (dist_dir / "index.html").is_file():
        raise FileNotFoundError(
            f"Production frontend dist is not ready: {dist_dir}; ask root to finish npm build first."
        )

    application = FastAPI(title="M1 isolated production-dist asset fixture")
    application.state.uvicorn_server = None
    assets_dir = dist_dir / "assets"
    if assets_dir.is_dir():
        application.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

    @application.get("/")
    def root() -> FileResponse:
        return FileResponse(dist_dir / "index.html")

    @application.post("/__fixture/stop-assets")
    def stop_assets(background_tasks: BackgroundTasks) -> dict[str, bool]:
        """Stop the local asset stand-in after the cold-reopen assertion."""
        server = application.state.uvicorn_server
        if server is None:
            raise HTTPException(status_code=503, detail="fixture server not ready")
        background_tasks.add_task(_request_server_stop, server)
        return {"stopping": True}

    @application.get("/{frontend_path:path}", include_in_schema=False)
    def spa_fallback(frontend_path: str) -> FileResponse:
        if frontend_path.startswith(("api/", "__fixture/", "assets/")):
            raise HTTPException(status_code=404, detail="Not Found")
        if "." in frontend_path.rsplit("/", 1)[-1]:
            raise HTTPException(status_code=404, detail="Static asset not found")
        return FileResponse(dist_dir / "index.html")

    return application


def _assert_port_available(host: str, port: int) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((host, port))
        except OSError as exc:
            raise RuntimeError(
                f"QA port {host}:{port} is already in use; refusing to start. "
                "Do not stop or restart the process occupying it."
            ) from exc


def check_fixture_seed() -> None:
    """Validate only the synthetic DB fixture without opening a listener."""
    with TemporaryDirectory(prefix="trip-mobile-m1-seedcheck-") as temporary_dir:
        application = create_api_app(
            Path(temporary_dir) / "isolated-data",
            f"http://{QA_HOST}:{QA_ASSET_PORT}",
        )
        database = application.state.database
        with closing(database.connect()) as connection:
            trip_count = connection.execute("SELECT COUNT(*) FROM trips").fetchone()[0]
            readiness_count = connection.execute("SELECT COUNT(*) FROM readiness_runs").fetchone()[0]
            readiness_actions = connection.execute("SELECT COUNT(*) FROM readiness_actions").fetchone()[0]
            ticket_count = connection.execute("SELECT COUNT(*) FROM ticket_runs").fetchone()[0]
            ticket_items = connection.execute("SELECT COUNT(*) FROM ticket_items").fetchone()[0]
            job_count = connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
            current_trip = connection.execute(
                "SELECT id,current_version_id FROM trips"
            ).fetchone()
        original_version_id = current_trip["current_version_id"]
        server_id = application.state.mobile_server_id
        reader = MobileSnapshotReader(database)
        original_wire = reader.snapshot(
            server_id=server_id,
            trip_id=current_trip["id"],
            version_id=original_version_id,
            readiness_enabled=True,
            ticket_enabled=True,
        )
        original_payload = json.loads(original_wire.payload_json)
        assert len(original_payload["readiness"]["items"]) == 1
        assert len(original_payload["tickets"]["items"]) == 1
        advanced = _insert_next_version(database, current_trip["id"])
        advanced_wire = reader.snapshot(
            server_id=server_id,
            trip_id=current_trip["id"],
            version_id=str(advanced["trip_version_id"]),
            readiness_enabled=True,
            ticket_enabled=True,
        )
        advanced_payload = json.loads(advanced_wire.payload_json)
        assert advanced_payload["readiness"]["state"] == "absent"
        assert advanced_payload["tickets"]["state"] == "absent"
        print(
            "Isolated fixture seed OK: "
            f"trips={trip_count}, readiness_runs={readiness_count}, "
            f"readiness_actions={readiness_actions}, ticket_runs={ticket_count}, "
            f"ticket_items={ticket_items}, jobs={job_count}, same_version_items=2, "
            "new_version_checks=absent, "
            f"advanced_version_no={advanced['version_no']}."
        )
        del reader, current_trip, application, database
        gc.collect()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check-fixture-seed",
        action="store_true",
        help="Create/validate the synthetic temporary SQLite fixture, then exit without HTTP listeners.",
    )
    parser.add_argument(
        "--dist",
        type=Path,
        default=REPOSITORY_ROOT / "frontend" / "dist",
        help="Existing production frontend dist directory; this helper never builds it.",
    )
    args = parser.parse_args()
    if args.check_fixture_seed:
        check_fixture_seed()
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
            with TemporaryDirectory(prefix="trip-mobile-m1-qa-") as temporary_dir:
                data_dir = Path(temporary_dir) / "isolated-data"
                asset_origin = f"http://{QA_HOST}:{QA_ASSET_PORT}"
                api_app = create_api_app(data_dir, asset_origin)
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
                    name="m1-qa-assets",
                    daemon=False,
                )
                print(f"M1 isolated mobile API: http://{QA_HOST}:{QA_PORT}", flush=True)
                print(f"M1 production-dist browser assets: {asset_origin}/mobile", flush=True)
                print(f"Temporary SQLite: {data_dir / 'trip_planner.sqlite3'}", flush=True)
                print(f"Synthetic shared password: {QA_PASSWORD}", flush=True)
                print(
                    "Only the mini API listener can be stopped; the asset listener stands in "
                    "for app-bundled local resources. No Provider or Worker is running.",
                    flush=True,
                )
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
                    # The browser needs local bundle assets after the API is
                    # stopped. Wait until the spec explicitly stops that listener.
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
