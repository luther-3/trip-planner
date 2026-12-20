"""Same-origin isolated M5 HTTP fixture using the production FastAPI factory.

Run from the repository root after the frontend build has completed:
    .venv\\Scripts\\python.exe backend\\tests\\mobile_m5_real_server.py --dist frontend\\dist

The fixture uses a temporary SQLite/data directory, one loopback API+SPA
listener, a local rejecting OCR endpoint (expected to receive zero requests),
and a fixed synthetic password. It never reads the repository/backend .env,
contacts a real provider, or writes production data.
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import closing
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import gc
import os
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
from threading import Lock, Thread

from fastapi import BackgroundTasks, Request

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
BACKEND_ROOT = REPOSITORY_ROOT / "backend"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.config import Settings  # noqa: E402

QA_HOST = "127.0.0.1"
QA_PORT = 8140
QA_PASSWORD = "m5-isolated-qa-password"


class _RejectingOCRHandler(BaseHTTPRequestHandler):
    counters: dict[str, int] = {"requests": 0}
    counter_lock = Lock()

    def parse_request(self) -> bool:
        # Count every HTTP method/path, not only the OpenAI-compatible POST
        # currently used by the OCR adapter.
        parsed = super().parse_request()
        if parsed:
            with self.counter_lock:
                self.counters["requests"] += 1
        return parsed

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        length = int(self.headers.get("Content-Length", "0"))
        if length:
            self.rfile.read(length)
        body = b'{"error":"isolated_fixture_provider_disabled"}'
        self.send_response(503)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, _format: str, *_args: object) -> None:
        # Avoid logging request bodies, authorization headers, or image bytes.
        return


class _RejectingOCRServer:
    def __init__(self) -> None:
        handler = type(
            "M5RejectingOCRHandler",
            (_RejectingOCRHandler,),
            {"counters": {"requests": 0}, "counter_lock": Lock()},
        )
        self.server = ThreadingHTTPServer((QA_HOST, 0), handler)
        self.server.daemon_threads = True
        self.thread = Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.1},
            name="m5-isolated-rejecting-ocr",
            daemon=True,
        )

    @property
    def origin(self) -> str:
        return f"http://{QA_HOST}:{self.server.server_port}/v1"

    @property
    def requests(self) -> int:
        handler = self.server.RequestHandlerClass
        with handler.counter_lock:
            return handler.counters["requests"]

    def start(self) -> None:
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def _isolate_settings_environment(data_dir: Path, env_file: Path) -> None:
    """Prevent the app module's import-time factory from reading user config."""
    setting_names = {name.casefold() for name in Settings.model_fields}
    for key in list(os.environ):
        if key.casefold() in setting_names:
            os.environ.pop(key, None)
    # This path intentionally does not exist. Only explicit Settings below are
    # used by the served app; the module-level compatibility app gets an
    # innocuous development configuration with an isolated data root.
    os.environ["TRIP_PLANNER_ENV_FILE"] = str(env_file)
    os.environ["APP_DATA_DIR"] = str(data_dir.resolve())


def _assert_port_available(host: str, port: int) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        _configure_exclusive_loopback_socket(probe)
        try:
            probe.bind((host, port))
        except OSError as exc:
            raise RuntimeError(
                f"M5 QA port {host}:{port} is already in use; refusing to stop or reuse it."
            ) from exc


def _configure_exclusive_loopback_socket(sock: socket.socket) -> None:
    if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    else:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)


def _fixture_state(request: Request, fake_ocr: _RejectingOCRServer) -> dict[str, object]:
    application = request.app
    database = application.state.database
    storage = application.state.knowledge_storage
    with closing(database.connect()) as connection:
        items = [
            dict(row)
            for row in connection.execute(
                "SELECT id,input_type,status,city_hint FROM knowledge_items ORDER BY created_at,id"
            )
        ]
        asset_rows = [
            dict(row)
            for row in connection.execute(
                """SELECT id,item_id,sequence_no,sha256,byte_size,mime_type,relative_path
                     FROM knowledge_assets ORDER BY item_id,sequence_no"""
            )
        ]
        jobs = [
            dict(row)
            for row in connection.execute(
                """SELECT id,item_id,job_type,status,attempt_count,max_attempts,error_code
                     FROM knowledge_jobs ORDER BY created_at,id"""
            )
        ]
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        foreign_key_violations = [
            list(row) for row in connection.execute("PRAGMA foreign_key_check")
        ]

    assets: list[dict[str, object]] = []
    storage_root = storage.root.resolve()
    for row in asset_rows:
        asset_path = (storage_root / row.pop("relative_path")).resolve()
        try:
            asset_path.relative_to(storage_root)
        except ValueError as exc:
            raise RuntimeError("fixture asset escaped its isolated storage root") from exc
        content = asset_path.read_bytes()
        assets.append(
            {
                **row,
                "actual_byte_size": len(content),
                "actual_sha256": sha256(content).hexdigest(),
            }
        )

    worker = application.state.job_worker
    return {
        "items": items,
        "assets": assets,
        "jobs": jobs,
        "integrity_check": integrity,
        "foreign_key_violations": foreign_key_violations,
        "worker_background_started": worker._task is not None,
        "fake_provider_requests": fake_ocr.requests,
    }


def _add_fixture_routes(application, fake_ocr: _RejectingOCRServer, server_holder: dict[str, object]) -> None:
    def state(request: Request) -> dict[str, object]:
        return _fixture_state(request, fake_ocr)

    def stop(background_tasks: BackgroundTasks) -> dict[str, bool]:
        server = server_holder.get("server")
        if server is None:
            raise RuntimeError("fixture server is not ready")
        background_tasks.add_task(setattr, server, "should_exit", True)
        return {"stopping": True}

    application.add_api_route(
        "/__fixture/state", state, methods=["GET"], include_in_schema=False
    )
    application.add_api_route(
        "/__fixture/stop", stop, methods=["POST"], include_in_schema=False
    )
    fixture_routes = [
        route
        for route in application.router.routes
        if getattr(route, "path", None) in {"/__fixture/state", "/__fixture/stop"}
    ]
    spa_route = next(
        (
            route
            for route in application.router.routes
            if getattr(route, "path", None) == "/{frontend_path:path}"
        ),
        None,
    )
    if spa_route is not None:
        for route in fixture_routes:
            application.router.routes.remove(route)
        insert_at = application.router.routes.index(spa_route)
        application.router.routes[insert_at:insert_at] = fixture_routes


def _build_settings(data_dir: Path, dist_dir: Path, fake_ocr: _RejectingOCRServer) -> Settings:
    return Settings(
        _env_file=None,
        app_name="M5隔离验收",
        app_env="production",
        app_access_password=QA_PASSWORD,
        mobile_enabled=True,
        app_session_days=1,
        app_data_dir=data_dir.resolve(),
        app_frontend_dist=dist_dir.resolve(),
        app_cookie_secure=False,
        host=QA_HOST,
        port=QA_PORT,
        knowledge_enable_image_upload=True,
        knowledge_storage_quota_mb=64,
        knowledge_image_max_count=4,
        knowledge_image_max_bytes=2 * 1024 * 1024,
        knowledge_image_max_pixels=25_000_000,
        knowledge_worker_enabled=False,
        job_worker_enabled=False,
        ocr_base_url=fake_ocr.origin,
        ocr_api_key="m5-isolated-fake-key",
        ocr_model_id="m5-isolated-fake-model",
        audit_enabled=False,
        readiness_enabled=False,
        restaurant_enabled=False,
        ticket_enabled=False,
        hotel_enabled=False,
        hotel_enable_image_upload=False,
        hotel_list_enabled=False,
        hotel_thin_flow_enabled=False,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dist",
        type=Path,
        default=REPOSITORY_ROOT / "frontend" / "dist",
        help="Existing frontend build output. This helper never builds it.",
    )
    args = parser.parse_args()
    dist_dir = args.dist.resolve()
    if not (dist_dir / "index.html").is_file():
        raise SystemExit(
            f"Production frontend dist is not ready: {dist_dir}; build it before starting this fixture."
        )
    _assert_port_available(QA_HOST, QA_PORT)

    try:
        import uvicorn
    except ImportError as exc:
        raise SystemExit("uvicorn is required in the backend project virtualenv") from exc

    with TemporaryDirectory(prefix="trip-mobile-m5-qa-") as temporary_dir:
        root = Path(temporary_dir)
        data_dir = root / "isolated-data"
        env_file = root / "do-not-read.env"
        _isolate_settings_environment(data_dir, env_file)

        # Import only after redirecting the module-level compatibility app away
        # from backend/.env and backend/data. create_app(settings) below is the
        # actual production factory and receives a fully explicit QA config.
        from app.api.main import create_app  # noqa: PLC0415

        fake_ocr = _RejectingOCRServer()
        fake_ocr.start()
        api_server = None
        application = None
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as api_socket:
                _configure_exclusive_loopback_socket(api_socket)
                api_socket.bind((QA_HOST, QA_PORT))
                api_socket.listen(128)
                settings = _build_settings(data_dir, dist_dir, fake_ocr)
                application = create_app(settings)
                server_holder: dict[str, object] = {}
                _add_fixture_routes(application, fake_ocr, server_holder)
                api_server = uvicorn.Server(
                    uvicorn.Config(
                        application,
                        host=QA_HOST,
                        port=QA_PORT,
                        log_level="warning",
                        access_log=False,
                    )
                )
                application.state.uvicorn_server = api_server
                server_holder["server"] = api_server
                print(f"M5 same-origin API + production-dist: http://{QA_HOST}:{QA_PORT}", flush=True)
                print(f"Temporary SQLite: {data_dir / 'trip_planner.sqlite3'}", flush=True)
                print(
                    f"Local rejecting OCR endpoint: {fake_ocr.origin}/chat/completions; requests must remain 0.",
                    flush=True,
                )
                print(
                    "Background Worker disabled; same-origin cookie auth, mobile Bearer auth, and knowledge upload use production routes.",
                    flush=True,
                )
                asyncio.run(api_server.serve(sockets=[api_socket]))
        finally:
            if api_server is not None and not api_server.should_exit:
                api_server.should_exit = True
            try:
                fake_ocr.close()
            finally:
                application = None
                api_server = None
                gc.collect()


if __name__ == "__main__":
    main()
