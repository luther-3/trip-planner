"""Same-origin M6 HTTP fixture with the production app and a local Fake Planner.

Start it only after the final frontend dist has been built by its owner:

    .venv\\Scripts\\python.exe -I -X utf8 backend\\tests\\planning_m6_real_server.py --dist <final-dist>

The fixture listens only on 127.0.0.1:8146 and refuses an occupied port. It
uses a temporary SQLite/data root, an absent temporary env-file path, Cookie
authentication, the real plan-request routes, and the app's shared JobWorker.
The Fake Planner blocks on a controllable gate and makes no provider calls.
Playwright can use route.fetch() for the real plan-request POST, then abort the
browser-facing response after /api/__qa/state confirms it was durably accepted.
No production API route or application module is modified by this fixture.
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import closing
from datetime import date, timedelta
import gc
import ipaddress
import os
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
from threading import Event, Lock
from typing import Any
from urllib.parse import unquote, urlsplit

from fastapi import BackgroundTasks, Depends, HTTPException, Request, Response

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
BACKEND_ROOT = REPOSITORY_ROOT / "backend"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

QA_HOST = "127.0.0.1"
QA_PORT = 8146
QA_PASSWORD = "m6-isolated-qa-password"
FAKE_SUGGESTIONS = "M6隔离Fake Planner的固定原始结果"
ADVANCED_SUGGESTIONS = "M6隔离夹具创建的后续当前子版本"


class _FakePlannerState:
    """Thread-safe shared counters and gate shared by each per-job Planner copy."""

    def __init__(self) -> None:
        self.lock = Lock()
        self.child_lock = Lock()
        self.factory_calls = 0
        self.planner_calls = 0
        self.last_run_id: str | None = None
        self.gate_entered = Event()
        self.gate_released = Event()
        self.advanced_versions: dict[str, dict[str, Any]] = {}

    def planner_factory(self) -> "_FakePlanner":
        with self.lock:
            self.factory_calls += 1
        return _FakePlanner(self)

    def record_planner_call(self, run_id: str) -> None:
        with self.lock:
            self.planner_calls += 1
            self.last_run_id = run_id

    def snapshot(self) -> dict[str, object]:
        with self.lock:
            return {
                "factory_calls": self.factory_calls,
                "planner_calls": self.planner_calls,
                "last_run_id": self.last_run_id,
                "gate_entered": self.gate_entered.is_set(),
                "gate_released": self.gate_released.is_set(),
                "planner_mode": "local_fake",
            }


class _FakePlanner:
    def __init__(self, state: _FakePlannerState) -> None:
        self.state = state
        # PlanningRequestHandler replaces this on its shallow per-job copy with
        # the lease-fenced writer used by the real Planner.
        self.planning_repository = None

    def plan_trip_with_metadata(
        self, request: TripRequest, *, run_id: str
    ) -> PlanningResult:
        from app.models.planning import PlanningResult, PlanningRunStatus
        from app.models.schemas import Attraction, DayPlan, Location, TripPlan

        if request.travel_days != 2:
            raise ValueError("M6 isolated fixture requires a two-day TripRequest")
        self.state.record_planner_call(run_id)
        self.state.gate_entered.set()
        if not self.state.gate_released.wait(timeout=120):
            raise TimeoutError("isolated M6 Fake Planner gate was not released")

        start = date.fromisoformat(request.start_date)
        days = []
        for index in range(2):
            plan_date = (start + timedelta(days=index)).isoformat()
            days.append(
                DayPlan(
                    date=plan_date,
                    day_index=index,
                    description=f"隔离Fake第{index + 1}日",
                    transportation=request.transportation,
                    accommodation=request.accommodation,
                    attractions=[
                        Attraction(
                            name=f"M6隔离Fake景点{index + 1}",
                            address=f"{request.city}隔离地址{index + 1}",
                            location=Location(
                                longitude=120.1 + index * 0.01,
                                latitude=30.2 + index * 0.01,
                            ),
                            visit_duration=75,
                            description="固定本地Fake内容，没有调用Provider",
                            poi_id=f"m6-fake-poi-{index + 1}",
                        )
                    ],
                )
            )
        plan = TripPlan(
            city=request.city,
            start_date=request.start_date,
            end_date=request.end_date,
            days=days,
            overall_suggestions=FAKE_SUGGESTIONS,
        )
        return PlanningResult(
            plan=plan,
            run_id=run_id,
            status=PlanningRunStatus.SUCCESS,
            sources=(),
            call_budget=8,
            calls_used=0,
        )


class _FixtureNoStoreASGI:
    """Set no-store even for auth and validation errors on fixture-only routes."""

    def __init__(self, app, planner_state: _FakePlannerState) -> None:
        self.app = app
        self.planner_state = planner_state

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") == "lifespan":
            async def release_on_shutdown():
                message = await receive()
                if message.get("type") == "lifespan.shutdown":
                    self.planner_state.gate_released.set()
                return message

            await self.app(scope, release_on_shutdown, send)
            return

        path = scope.get("path", "")
        if scope.get("type") != "http" or not (
            path == "/api/__qa" or path.startswith("/api/__qa/")
        ):
            await self.app(scope, receive, send)
            return

        async def send_no_store(message) -> None:
            if message.get("type") == "http.response.start":
                headers = [
                    (name, value)
                    for name, value in message.get("headers", [])
                    if name.lower() not in {b"cache-control", b"pragma"}
                ]
                headers.extend(
                    [(b"cache-control", b"no-store"), (b"pragma", b"no-cache")]
                )
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_no_store)


def _isolate_settings_environment(
    data_dir: Path, env_file: Path, settings_type
) -> None:
    """Keep the import-time compatibility app away from user env/data files."""
    setting_names = {name.casefold() for name in settings_type.model_fields}
    for key in list(os.environ):
        if key.casefold() in setting_names:
            os.environ.pop(key, None)
    # This file is deliberately absent. create_app below receives an explicit
    # Settings object, while main.py's module-level compatibility app sees only
    # this isolated path and data directory.
    os.environ["TRIP_PLANNER_ENV_FILE"] = str(env_file)
    os.environ["APP_DATA_DIR"] = str(data_dir.resolve())


class _IsolationAudit:
    """Minimal fixture guard against formal files and non-loopback sockets."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._formal_file_attempts = 0
        self._external_connect_attempts = 0
        self._formal_env_aliases = self._path_aliases(str(BACKEND_ROOT / ".env"))
        self._formal_data_aliases = self._path_aliases(str(BACKEND_ROOT / "data"))

    @staticmethod
    def _path_aliases(value: str) -> set[str]:
        absolute = os.path.abspath(value)
        return {
            os.path.normcase(os.path.normpath(absolute)),
            os.path.normcase(os.path.normpath(os.path.realpath(absolute))),
        }

    @staticmethod
    def _path_value(value: object) -> str | None:
        if not isinstance(value, (str, bytes, os.PathLike)):
            return None
        try:
            raw = os.fsdecode(os.fspath(value))
        except (TypeError, ValueError):
            return None
        if raw.startswith("file:"):
            parsed = urlsplit(raw)
            raw = unquote(parsed.path)
            if (
                os.name == "nt"
                and len(raw) >= 3
                and raw[0] == "/"
                and raw[1].isalpha()
                and raw[2] == ":"
            ):
                raw = raw[1:]
            if parsed.netloc and parsed.netloc.casefold() not in {"", "localhost"}:
                raw = f"//{parsed.netloc}{raw}"
        if raw in {"", ":memory:"}:
            return None
        return raw

    def _is_formal_path(self, value: object) -> bool:
        raw = self._path_value(value)
        if raw is None:
            return False
        candidates = self._path_aliases(raw)
        if not os.path.isabs(raw):
            candidates.update(self._path_aliases(str(REPOSITORY_ROOT / raw)))
            candidates.update(self._path_aliases(str(BACKEND_ROOT / raw)))
        for candidate in candidates:
            if candidate in self._formal_env_aliases:
                return True
            for data_root in self._formal_data_aliases:
                if candidate == data_root or candidate.startswith(data_root + os.sep):
                    return True
        return False

    @staticmethod
    def _is_loopback_address(address: object) -> bool:
        # Unix-domain sockets do not leave the local machine. Network sockets
        # are allowed only for literal loopback IPs or the localhost alias;
        # resolving arbitrary names here would itself risk external access.
        if isinstance(address, str):
            return True
        if not isinstance(address, tuple) or not address:
            return False
        host = address[0]
        if isinstance(host, bytes):
            host = os.fsdecode(host)
        if not isinstance(host, str):
            return False
        if host.casefold() == "localhost":
            return True
        try:
            return ipaddress.ip_address(host).is_loopback
        except ValueError:
            return False

    def __call__(self, event: str, args: tuple[object, ...]) -> None:
        if event == "open" and args and self._is_formal_path(args[0]):
            with self._lock:
                self._formal_file_attempts += 1
            raise PermissionError("M6 fixture blocked formal file access")
        if event == "sqlite3.connect" and args and self._is_formal_path(args[0]):
            with self._lock:
                self._formal_file_attempts += 1
            raise PermissionError("M6 fixture blocked formal SQLite access")
        if (
            event == "socket.connect"
            and len(args) > 1
            and not self._is_loopback_address(args[1])
        ):
            with self._lock:
                self._external_connect_attempts += 1
            raise PermissionError("M6 fixture blocked non-loopback connection")

    def public_counts(self) -> dict[str, int]:
        with self._lock:
            return {
                "formal_file_attempts": self._formal_file_attempts,
                "external_connect_attempts": self._external_connect_attempts,
            }


def _configure_exclusive_socket(sock: socket.socket) -> None:
    if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    else:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)


def _assert_port_available(host: str, port: int) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        _configure_exclusive_socket(probe)
        try:
            probe.bind((host, port))
        except OSError as exc:
            raise RuntimeError(
                f"M6 QA port {host}:{port} is already in use; refusing to stop or reuse it."
            ) from exc


def _fixture_state(
    request, planner_state: _FakePlannerState, isolation_audit: _IsolationAudit
) -> dict[str, object]:
    application = request.app
    database = application.state.database
    with closing(database.connect()) as connection:
        rows = connection.execute(
            """SELECT r.id AS request_id,r.job_id,r.planning_run_id,r.trip_id,
                      r.trip_version_id,r.private_request_json IS NULL AS private_input_cleared,
                      r.started_at,r.finished_at,j.status AS job_status,
                      run.status AS run_status,run.trip_id AS run_trip_id,
                      run.trip_version_id AS run_trip_version_id,
                      version.version_no AS bound_version_no,
                      version.created_by_job_id AS result_created_by_job_id,
                      version.planning_run_id AS result_run_id,
                      trip.current_version_id AS current_version_id
                 FROM planning_requests r
                 LEFT JOIN jobs j ON j.id=r.job_id
                 LEFT JOIN planning_runs run ON run.id=r.planning_run_id
                 LEFT JOIN trip_versions version
                   ON version.id=r.trip_version_id AND version.trip_id=r.trip_id
                 LEFT JOIN trips trip ON trip.id=r.trip_id
                ORDER BY r.created_at,r.id"""
        ).fetchall()
        counts = {
            "planning_requests": connection.execute(
                "SELECT COUNT(*) FROM planning_requests"
            ).fetchone()[0],
            "trip_plan_jobs": connection.execute(
                "SELECT COUNT(*) FROM jobs WHERE target_kind='planning_request' AND job_type='trip_plan'"
            ).fetchone()[0],
            "trips": connection.execute("SELECT COUNT(*) FROM trips").fetchone()[0],
            "trip_versions": connection.execute(
                "SELECT COUNT(*) FROM trip_versions"
            ).fetchone()[0],
            "planning_runs": connection.execute(
                "SELECT COUNT(*) FROM planning_runs"
            ).fetchone()[0],
        }
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        foreign_keys = [
            list(row) for row in connection.execute("PRAGMA foreign_key_check")
        ]

    safe_requests = [
        {
            "request_id": row["request_id"],
            "job_id": row["job_id"],
            "planning_run_id": row["planning_run_id"],
            "status": row["job_status"],
            "trip_id": row["trip_id"],
            "trip_version_id": row["trip_version_id"],
            "private_input_cleared": bool(row["private_input_cleared"]),
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "run_status": row["run_status"],
            "run_trip_id": row["run_trip_id"],
            "run_trip_version_id": row["run_trip_version_id"],
            "bound_version_no": row["bound_version_no"],
            "result_created_by_job_id": row["result_created_by_job_id"],
            "result_run_id": row["result_run_id"],
            "current_version_id": row["current_version_id"],
        }
        for row in rows
    ]
    worker = application.state.job_worker
    return {
        "schema_version": 1,
        "counts": counts,
        "worker_is_running": worker.is_running,
        "planner": planner_state.snapshot(),
        "isolation_audit": isolation_audit.public_counts(),
        "requests": safe_requests,
        "integrity_check": integrity,
        "foreign_key_violations": foreign_keys,
    }


def _add_fixture_routes(
    application,
    planner_state: _FakePlannerState,
    isolation_audit: _IsolationAudit,
    server_holder: dict,
):
    from app.api.dependencies import require_session
    from app.models.planning_request import PlanningRequestStatus

    def state(request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        return _fixture_state(request, planner_state, isolation_audit)

    def release_planner(response: Response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        planner_state.gate_released.set()
        return {"released": True}

    def advance_current_version(request_id: str, request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        try:
            snapshot = request.app.state.planning_request_repository.get(request_id)
        except Exception:
            raise HTTPException(
                status_code=404,
                detail={"error_code": "fixture_result_missing"},
            ) from None
        if (
            snapshot is None
            or snapshot.status != PlanningRequestStatus.SUCCEEDED
            or not snapshot.trip_id
            or not snapshot.trip_version_id
            or not snapshot.result_available
        ):
            raise HTTPException(
                status_code=409,
                detail={"error_code": "fixture_result_not_ready"},
            )

        with planner_state.child_lock:
            existing = planner_state.advanced_versions.get(request_id)
            if existing is not None:
                return dict(existing)
            trips = request.app.state.trip_repository
            bound = trips.get_version(snapshot.trip_id, snapshot.trip_version_id)
            if (
                bound is None
                or bound.created_by_job_id != snapshot.job_id
                or bound.planning_run_id != snapshot.planning_run_id
            ):
                raise HTTPException(
                    status_code=404,
                    detail={"error_code": "fixture_result_missing"},
                )
            current = trips.get_current_snapshot(snapshot.trip_id)
            if current is None:
                raise HTTPException(
                    status_code=404,
                    detail={"error_code": "fixture_trip_missing"},
                )
            child_plan = current.plan.model_copy(
                update={"overall_suggestions": ADVANCED_SUGGESTIONS}
            )
            child = trips.create_finalized_child_version(
                snapshot.trip_id,
                expected_version_id=current.version_id,
                expected_plan_hash=current.plan_hash,
                plan=child_plan,
                job_id=None,
            )
            result = {
                "trip_id": snapshot.trip_id,
                "parent_version_id": current.version_id,
                "current_version_id": child.version_id,
                "current_version_no": child.version_no,
                "request_result_version_id": snapshot.trip_version_id,
            }
            planner_state.advanced_versions[request_id] = result
            return dict(result)

    def stop_fixture(background_tasks: BackgroundTasks, response: Response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        planner_state.gate_released.set()
        server = server_holder.get("server")
        if server is None:
            raise HTTPException(
                status_code=503,
                detail={"error_code": "fixture_server_not_ready"},
            )
        background_tasks.add_task(setattr, server, "should_exit", True)
        return {"stopping": True}

    protected = [Depends(require_session)]
    application.add_api_route(
        "/api/__qa/state", state, methods=["GET"], dependencies=protected,
        include_in_schema=False,
    )
    application.add_api_route(
        "/api/__qa/planner/release", release_planner, methods=["POST"],
        dependencies=protected, include_in_schema=False,
    )
    application.add_api_route(
        "/api/__qa/trips/{request_id}/advance-current", advance_current_version,
        methods=["POST"], dependencies=protected, include_in_schema=False,
    )
    application.add_api_route(
        "/api/__qa/stop", stop_fixture, methods=["POST"], dependencies=protected,
        include_in_schema=False,
    )

    fixture_paths = {
        "/api/__qa/state",
        "/api/__qa/planner/release",
        "/api/__qa/trips/{request_id}/advance-current",
        "/api/__qa/stop",
    }
    fixture_routes = [
        route
        for route in application.router.routes
        if getattr(route, "path", None) in fixture_paths
    ]
    spa_route = next(
        (
            route
            for route in application.router.routes
            if getattr(route, "path", None) == "/{frontend_path:path}"
        ),
        None,
    )
    if spa_route is None:
        raise RuntimeError("production SPA fallback route was not registered")
    for route in fixture_routes:
        application.router.routes.remove(route)
    insert_at = application.router.routes.index(spa_route)
    application.router.routes[insert_at:insert_at] = fixture_routes


def _build_settings(settings_type, data_dir: Path, dist_dir: Path):
    return settings_type(
        _env_file=None,
        app_name="M6隔离HTTP验收",
        app_env="production",
        app_access_password=QA_PASSWORD,
        mobile_enabled=False,
        app_session_days=1,
        app_data_dir=data_dir.resolve(),
        app_frontend_dist=dist_dir.resolve(),
        app_cookie_secure=False,
        app_enable_docs=False,
        host=QA_HOST,
        port=QA_PORT,
        cors_origins=f"http://{QA_HOST}:{QA_PORT}",
        knowledge_enable_image_upload=False,
        knowledge_worker_enabled=False,
        audit_enabled=False,
        readiness_enabled=False,
        restaurant_enabled=False,
        ticket_enabled=False,
        hotel_enabled=False,
        hotel_enable_image_upload=False,
        hotel_list_enabled=False,
        hotel_thin_flow_enabled=False,
        job_worker_enabled=True,
        knowledge_worker_poll_seconds=0.05,
        knowledge_job_lease_seconds=30,
        planning_max_external_calls=8,
        amap_api_key="",
        llm_api_key="",
        openai_api_key="",
        ocr_api_key="",
        extraction_api_key="",
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dist",
        type=Path,
        required=True,
        help="Final frontend dist directory; this fixture never builds it.",
    )
    args = parser.parse_args()
    dist_dir = args.dist.resolve()
    if not (dist_dir / "index.html").is_file():
        raise SystemExit(f"Production frontend dist is not ready: {dist_dir}")
    _assert_port_available(QA_HOST, QA_PORT)

    with TemporaryDirectory(prefix="trip-planner-m6-qa-") as temporary_dir:
        root = Path(temporary_dir).resolve()
        data_dir = root / "isolated-data"
        env_file = root / "do-not-read.env"
        isolation_audit = _IsolationAudit()
        sys.addaudithook(isolation_audit)

        try:
            import uvicorn
            from app.config import Settings  # noqa: PLC0415
            _isolate_settings_environment(data_dir, env_file, Settings)
            # Import the app factory only after installing the formal-path and
            # external-socket guard and redirecting the compatibility app's
            # env/data paths to this TemporaryDirectory.
            from app.api.main import create_app  # noqa: PLC0415
        except PermissionError:
            print(
                "M6 fixture startup blocked by isolation guard; audit counts: "
                f"{isolation_audit.public_counts()}",
                file=sys.stderr,
                flush=True,
            )
            raise SystemExit("M6 fixture refused an out-of-scope access") from None

        application = create_app(_build_settings(Settings, data_dir, dist_dir))
        planner_state = _FakePlannerState()
        application.state.trip_planner_factory = planner_state.planner_factory
        application.state.m6_fixture_planner_state = planner_state
        server_holder: dict[str, Any] = {}
        application.state.m6_fixture_isolation_audit = isolation_audit
        _add_fixture_routes(application, planner_state, isolation_audit, server_holder)

        server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        _configure_exclusive_socket(server_socket)
        api_server = None
        try:
            try:
                server_socket.bind((QA_HOST, QA_PORT))
            except OSError as exc:
                raise SystemExit(
                    f"M6 QA port {QA_HOST}:{QA_PORT} is already in use; refusing to stop or reuse it."
                ) from exc
            server_socket.listen(128)
            api_server = uvicorn.Server(
                uvicorn.Config(
                    _FixtureNoStoreASGI(application, planner_state),
                    host=QA_HOST,
                    port=QA_PORT,
                    log_level="error",
                    access_log=False,
                )
            )
            application.state.uvicorn_server = api_server
            server_holder["server"] = api_server
            print(f"M6 same-origin API + final dist: http://{QA_HOST}:{QA_PORT}", flush=True)
            print(f"Temporary SQLite: {data_dir / 'trip_planner.sqlite3'}", flush=True)
            print(
                "Synthetic Cookie password is defined in this fixture; all planning uses the gated local Fake Planner.",
                flush=True,
            )
            print(
                f"Isolation audit counters: {isolation_audit.public_counts()}",
                flush=True,
            )
            asyncio.run(api_server.serve(sockets=[server_socket]))
        finally:
            planner_state.gate_released.set()
            if api_server is not None and not api_server.should_exit:
                api_server.should_exit = True
            server_socket.close()
            application = None
            api_server = None
            gc.collect()


if __name__ == "__main__":
    main()
