"""M2 isolated real-HTTP fixture layered on the M1 synthetic trip fixture.

This wrapper reuses M1's temporary SQLite seed, actual M0/M1 mobile router, and
production-dist asset app. It injects only the M2 repository and backup router;
it never calls the production app factory or starts a Worker/Provider.

Run from the repository root with the project virtualenv:
    .venv\\Scripts\\python.exe backend\\tests\\mobile_m2_real_server.py
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import closing
import gc
import socket
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from fastapi import FastAPI

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
BACKEND_ROOT = REPOSITORY_ROOT / "backend"
TESTS_ROOT = BACKEND_ROOT / "tests"
for search_path in (str(BACKEND_ROOT), str(TESTS_ROOT)):
    if search_path not in sys.path:
        sys.path.insert(0, search_path)

from app.api.routes import mobile_notebooks  # noqa: E402
from app.repositories.mobile_notebook_repository import MobileNotebookRepository  # noqa: E402
from mobile_m1_real_server import (  # noqa: E402
    QA_ASSET_PORT,
    QA_HOST,
    QA_PORT,
    _assert_port_available,
    create_api_app as create_m1_api_app,
    create_asset_app,
)


def create_m2_api_app(data_dir: Path, asset_origin: str) -> FastAPI:
    """Reuse M1's synthetic plan/readiness/ticket DB and add the real M2 router."""
    application = create_m1_api_app(data_dir, asset_origin)
    database = application.state.database
    application.state.mobile_notebook_repository = MobileNotebookRepository(database)
    application.include_router(mobile_notebooks.router, prefix="/api")

    @application.get("/__fixture/notebook-state")
    def notebook_fixture_state() -> dict[str, object]:
        # This endpoint is test-only and reads only this helper's disposable DB.
        with closing(database.connect()) as connection:
            rows = connection.execute(
                """SELECT notebook_id,revision,payload_sha256,receipt_id,received_at
                     FROM mobile_notebook_backups ORDER BY notebook_id,revision"""
            ).fetchall()
            job_count = connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        return {
            "backups": [dict(row) for row in rows],
            "backup_count": len(rows),
            "job_count": job_count,
            "worker_started": False,
            "providers_instantiated": False,
        }

    return application


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dist",
        type=Path,
        default=REPOSITORY_ROOT / "frontend" / "dist",
        help="Existing production frontend dist; this helper never builds it.",
    )
    args = parser.parse_args()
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
            with TemporaryDirectory(prefix="trip-mobile-m2-qa-") as temporary_dir:
                data_dir = Path(temporary_dir) / "isolated-data"
                asset_origin = f"http://{QA_HOST}:{QA_ASSET_PORT}"
                api_app = create_m2_api_app(data_dir, asset_origin)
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
                    name="m2-qa-assets",
                    daemon=False,
                )
                print(f"M2 isolated mobile API: http://{QA_HOST}:{QA_PORT}", flush=True)
                print(f"M2 production-dist browser assets: {asset_origin}/mobile", flush=True)
                print(f"Temporary SQLite: {data_dir / 'trip_planner.sqlite3'}", flush=True)
                print("M1 synthetic trip seed reused; no production lifespan, Provider, or Worker.", flush=True)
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
                    # The assets listener stands in for bundled app resources after API shutdown.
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
