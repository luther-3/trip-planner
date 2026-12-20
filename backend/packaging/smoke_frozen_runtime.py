"""Run the D1 frozen backend smoke against a portable-runtime copy.

Invoke with the repository venv, for example:
    .venv/Scripts/python.exe backend/packaging/smoke_frozen_runtime.py \
        --runtime-root desktop/build/runtime-<stage>/backend-runtime \
        --frontend-dist frontend/dist

The script copies the onedir runtime into a fresh Chinese/space-containing
temporary install root, uses only an already initialized temporary SQLite
database, and points every model request at a loopback fake OpenAI endpoint.
It never reads project .env files or writes user data.
"""

from __future__ import annotations

import argparse
from collections import deque
from contextlib import closing
import http.cookiejar
import http.server
import json
import os
from pathlib import Path
import queue
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener


REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_ROOT = REPO_ROOT / "backend"
sys.path.insert(0, str(BACKEND_ROOT))
from app.db import Database  # noqa: E402


FAKE_EXTRACTION = {
    "entities": [
        {
            "entity_type": "itinerary_tip",
            "name": "路线提示",
            "city": "重庆",
            "claims": [
                {
                    "predicate": "pitfall_tip",
                    "value": "避开拥挤路段",
                    "evidence_text": "避开拥挤路段",
                    "evidence_start": 0,
                    "evidence_end": 6,
                    "fact_type": "soft",
                    # Deliberately below the existing publication threshold so
                    # the isolated item remains review_required.
                    "model_confidence": 0.5,
                }
            ],
        }
    ]
}


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _minimal_environment(temp_root: Path, *, nonce: str | None = None) -> dict[str, str]:
    inherited = os.environ
    allowed = (
        "SystemRoot",
        "WINDIR",
        "SystemDrive",
        "COMSPEC",
        "PATHEXT",
        "USERPROFILE",
    )
    environment = {name: inherited[name] for name in allowed if inherited.get(name)}
    windows_root = environment.get("SystemRoot") or environment.get("WINDIR")
    if not windows_root:
        raise RuntimeError("Windows SystemRoot is unavailable")
    environment["PATH"] = os.pathsep.join((str(Path(windows_root) / "System32"), windows_root))
    environment["TEMP"] = str(temp_root)
    environment["TMP"] = str(temp_root)
    # httpx may discover the Windows registry proxy even when proxy env vars
    # are absent. Keep this isolated acceptance fake on loopback without
    # changing the user's machine or production HTTP client behavior.
    environment["NO_PROXY"] = "127.0.0.1,localhost"
    if nonce is not None:
        environment["TRIP_DESKTOP_NONCE"] = nonce
    return environment


def _protocol_line(stdout: str) -> dict[str, Any]:
    lines = [line for line in stdout.splitlines() if line.strip()]
    if len(lines) != 1:
        raise RuntimeError("Frozen inspect did not emit exactly one protocol line")
    try:
        event = json.loads(lines[0])
    except json.JSONDecodeError as exc:
        raise RuntimeError("Frozen inspect emitted a non-JSON protocol line") from exc
    if not isinstance(event, dict):
        raise RuntimeError("Frozen inspect protocol event is not an object")
    return event


def _run_inspect(
    executable: Path,
    config: Path,
    install_root: Path,
    frontend_dist: Path,
    temp_root: Path,
) -> tuple[int, dict[str, Any]]:
    completed = subprocess.run(
        [
            str(executable),
            "inspect",
            "--config",
            str(config),
            "--frontend-dist",
            str(frontend_dist),
            "--packaged-root",
            str(install_root),
        ],
        cwd=install_root,
        env=_minimal_environment(temp_root),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return completed.returncode, _protocol_line(completed.stdout)


def _write_config(
    path: Path,
    *,
    data_dir: Path,
    frontend_dist: Path,
    port: int,
    fake_llm_url: str,
    worker_enabled: bool,
) -> None:
    values = {
        "APP_ENV": "production",
        "APP_ACCESS_PASSWORD": "D1 临时验收密码-不复用",
        "APP_DATA_DIR": str(data_dir),
        "APP_FRONTEND_DIST": str(frontend_dist),
        "APP_COOKIE_SECURE": "false",
        "APP_ENABLE_DOCS": "false",
        "HOST": "127.0.0.1",
        "PORT": str(port),
        "MOBILE_ENABLED": "false",
        "AMAP_API_KEY": "",
        "UNSPLASH_ACCESS_KEY": "",
        "UNSPLASH_SECRET_KEY": "",
        "OPENAI_API_KEY": "",
        "LLM_API_KEY": "d1-local-fake-only",
        "LLM_BASE_URL": fake_llm_url,
        "LLM_MODEL_ID": "d1-local-planner-smoke",
        "KNOWLEDGE_WORKER_ENABLED": str(worker_enabled).lower(),
        "JOB_WORKER_ENABLED": str(worker_enabled).lower(),
        "EXTRACTION_BASE_URL": fake_llm_url,
        "EXTRACTION_API_KEY": "d1-local-fake-only",
        "EXTRACTION_MODEL_ID": "d1-local-extraction-smoke",
        "AUDIT_ENABLED": "false",
        "READINESS_ENABLED": "false",
        "RESTAURANT_ENABLED": "false",
        "TICKET_ENABLED": "false",
        "HOTEL_ENABLED": "false",
        "HOTEL_LIST_ENABLED": "false",
        "HOTEL_THIN_FLOW_ENABLED": "false",
        "LOG_LEVEL": "WARNING",
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{key}={value}\n" for key, value in values.items()), encoding="utf-8")


class _FakeLLMHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        try:
            request_payload = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            request_payload = None
        self.server.calls.append({"path": self.path, "payload": request_payload})  # type: ignore[attr-defined]
        content = json.dumps(FAKE_EXTRACTION, ensure_ascii=False, separators=(",", ":"))
        response = {
            "id": "chatcmpl-d1-local-smoke",
            "object": "chat.completion",
            "created": 0,
            "model": request_payload.get("model", "d1-local-extraction-smoke")
            if isinstance(request_payload, dict)
            else "d1-local-extraction-smoke",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }
        encoded = json.dumps(response, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(encoded)
        self.close_connection = True

    def log_message(self, _format: str, *_args: object) -> None:
        return


class _FakeLLMServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        super().__init__(("127.0.0.1", 0), _FakeLLMHandler)


class _FrozenChild:
    def __init__(
        self,
        executable: Path,
        config: Path,
        install_root: Path,
        data_dir: Path,
        frontend_dist: Path,
        port: int,
        temp_root: Path,
    ) -> None:
        self.nonce = os.urandom(32).hex()
        self.events: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self.stderr_tail: deque[str] = deque(maxlen=40)
        self.process = subprocess.Popen(
            [
                str(executable),
                "serve",
                "--config",
                str(config),
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--data-dir",
                str(data_dir),
                "--frontend-dist",
                str(frontend_dist),
                "--packaged-root",
                str(install_root),
            ],
            cwd=install_root,
            env=_minimal_environment(temp_root, nonce=self.nonce),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert self.process.stdout is not None
        assert self.process.stderr is not None
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()

    def _read_stdout(self) -> None:
        assert self.process.stdout is not None
        for line in self.process.stdout:
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                self.events.put({"protocol_error": True})
                continue
            if isinstance(payload, dict):
                self.events.put(payload)
            else:
                self.events.put({"protocol_error": True})
        self.events.put(None)

    def _read_stderr(self) -> None:
        assert self.process.stderr is not None
        for line in self.process.stderr:
            self.stderr_tail.append(line.rstrip())

    def wait_for(self, event_types: set[str], timeout: float = 60) -> list[dict[str, Any]]:
        deadline = time.monotonic() + timeout
        seen: list[dict[str, Any]] = []
        while time.monotonic() < deadline:
            try:
                event = self.events.get(timeout=min(0.25, deadline - time.monotonic()))
            except queue.Empty:
                if self.process.poll() is not None:
                    break
                continue
            if event is None:
                break
            if event.get("protocol_error"):
                raise RuntimeError("Frozen child wrote a non-JSON line to protocol stdout")
            seen.append(event)
            if event.get("type") in event_types:
                return seen
        summary = ",".join(str(event.get("type", "invalid")) for event in seen)
        detail = " | ".join(self.stderr_tail)
        raise RuntimeError(
            f"Frozen child did not emit {sorted(event_types)} before exit/timeout; "
            f"returncode={self.process.poll()}, protocol={summary}, stderr_tail={detail}"
        )

    def ready(self) -> dict[str, Any]:
        seen = self.wait_for({"ready", "error"})
        ready_event = next((event for event in seen if event.get("type") == "ready"), None)
        if ready_event is None:
            error = next(event for event in seen if event.get("type") == "error")
            raise RuntimeError(
                f"Frozen child failed before ready: stage={error.get('stage')} code={error.get('code')}"
            )
        if ready_event.get("nonce") != self.nonce or ready_event.get("pid") != self.process.pid:
            raise RuntimeError("Frozen child ready event does not match the owned nonce/PID")
        return ready_event

    def stop(self, *, by_eof: bool) -> None:
        if self.process.poll() is not None:
            raise RuntimeError(f"Frozen child exited before requested shutdown: {self.process.returncode}")
        assert self.process.stdin is not None
        if by_eof:
            self.process.stdin.close()
        else:
            self.process.stdin.write(
                json.dumps({"protocol": 1, "type": "stop", "nonce": self.nonce}) + "\n"
            )
            self.process.stdin.flush()
        events = self.wait_for({"stopped", "error"}, timeout=60)
        if not any(event.get("type") == "stopped" and event.get("pid") == self.process.pid for event in events):
            error = next((event for event in events if event.get("type") == "error"), {})
            raise RuntimeError(
                f"Frozen child did not confirm stop: stage={error.get('stage')} code={error.get('code')}"
            )
        try:
            code = self.process.wait(timeout=30)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Frozen child confirmed stop but did not exit") from exc
        if code != 0:
            raise RuntimeError(f"Frozen child exited with status {code} after graceful stop")

    def close_stdin_for_cleanup(self) -> None:
        if self.process.poll() is None and self.process.stdin is not None and not self.process.stdin.closed:
            self.process.stdin.close()
            try:
                self.process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                # Preserve the exact process for an operator to diagnose; do
                # not silently force-kill a possibly active Worker.
                pass


def _request_json(
    opener,
    url: str,
    *,
    method: str = "GET",
    payload: object | None = None,
    origin: str | None = None,
):
    body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Accept": "application/json"}
    if origin is not None:
        headers["Origin"] = origin
    if body is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
    request = Request(url, data=body, headers=headers, method=method)
    try:
        with opener.open(request, timeout=10) as response:
            content_type = response.headers.get_content_type()
            body_bytes = response.read()
            return response.status, content_type, body_bytes
    except HTTPError as exc:
        return exc.code, exc.headers.get_content_type(), exc.read()
    except URLError as exc:
        raise RuntimeError("Loopback HTTP smoke request failed") from exc


def _json_body(status: int, content_type: str, body: bytes) -> dict[str, Any]:
    if not 200 <= status < 300 or content_type != "application/json":
        raise RuntimeError(f"Expected JSON HTTP success, received status={status}")
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Loopback API returned invalid JSON") from exc
    if not isinstance(payload, dict):
        raise RuntimeError("Loopback API returned a non-object JSON body")
    return payload


def _database_snapshot(path: Path, item_id: str) -> dict[str, Any]:
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        foreign_keys = connection.execute("PRAGMA foreign_key_check").fetchall()
        identity = connection.execute("SELECT server_id FROM server_identity WHERE id=1").fetchone()
        item = connection.execute(
            "SELECT status,input_type FROM knowledge_items WHERE id=?", (item_id,)
        ).fetchone()
        jobs = connection.execute(
            "SELECT status,job_type FROM knowledge_jobs WHERE item_id=? ORDER BY created_at,id",
            (item_id,),
        ).fetchall()
        artifacts = connection.execute(
            "SELECT kind,provider,model_id,version FROM knowledge_artifacts WHERE item_id=? "
            "ORDER BY kind,version",
            (item_id,),
        ).fetchall()
    if integrity != "ok" or foreign_keys:
        raise RuntimeError("SQLite integrity/foreign-key validation failed")
    if identity is None or item is None:
        raise RuntimeError("SQLite is missing the persisted server identity or knowledge item")
    artifact_rows = [tuple(row) for row in artifacts]
    if not {"normalized_text", "extraction_json"}.issubset({row[0] for row in artifact_rows}):
        raise RuntimeError("Knowledge worker did not persist both expected artifacts")
    if not jobs or not any(row["status"] == "succeeded" for row in jobs):
        raise RuntimeError("Knowledge job did not reach a persisted succeeded status")
    if item["status"] != "review_required" or item["input_type"] != "text":
        raise RuntimeError("Extracted knowledge item did not reach review_required")
    return {
        "server_id": identity["server_id"],
        "item_status": item["status"],
        "job_statuses": [row["status"] for row in jobs],
        "artifact_rows": artifact_rows,
        "integrity": integrity,
        "foreign_key_violations": len(foreign_keys),
    }


def _run_backup_workflow(temp_root: Path, data_dir: Path, baseline: dict[str, Any]) -> None:
    backup_script = BACKEND_ROOT / "scripts" / "backup_project.py"
    backup_path = temp_root / "停写后的隔离备份"
    restored_data = temp_root / "恢复后的隔离资料"
    environment = _minimal_environment(temp_root)
    commands = (
        [sys.executable, "-I", str(backup_script), "create", "--database", str(data_dir / "trip_planner.sqlite3"), "--destination", str(backup_path)],
        [sys.executable, "-I", str(backup_script), "verify", str(backup_path)],
        [sys.executable, "-I", str(backup_script), "restore", str(backup_path), "--destination", str(restored_data)],
        [sys.executable, "-I", str(backup_script), "verify", str(backup_path)],
    )
    for command in commands:
        completed = subprocess.run(
            command,
            cwd=REPO_ROOT,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=120,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if completed.returncode != 0:
            raise RuntimeError(f"Existing backup_project.py command failed with code {completed.returncode}")
    restored = _database_snapshot(restored_data / "trip_planner.sqlite3", _find_smoke_item_id(data_dir))
    if restored != baseline:
        raise RuntimeError("Restored SQLite state does not match the stopped frozen runtime snapshot")


def _find_smoke_item_id(data_dir: Path) -> str:
    database = (data_dir / "trip_planner.sqlite3").resolve()
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
        row = connection.execute(
            "SELECT id FROM knowledge_items WHERE original_text='避开拥挤路段' ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
    if row is None:
        raise RuntimeError("Smoke knowledge item is missing after service shutdown")
    return str(row[0])


def _assert_port_closed(port: int) -> None:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.3):
            raise RuntimeError("Owned backend TCP listener remained open after process exit")
    except (ConnectionRefusedError, TimeoutError, OSError):
        return


def _run_smoke(runtime_root: Path, frontend_source: Path) -> dict[str, Any]:
    if sys.platform != "win32" or sys.maxsize <= 2**32:
        raise RuntimeError("The frozen D1 smoke requires 64-bit Windows")
    runtime_root = runtime_root.resolve(strict=True)
    frontend_source = frontend_source.resolve(strict=True)
    if not runtime_root.is_dir() or not (runtime_root / "trip-backend.exe").is_file():
        raise ValueError("--runtime-root must contain the onedir trip-backend.exe")
    if not frontend_source.is_dir() or not (frontend_source / "index.html").is_file():
        raise ValueError("--frontend-dist must contain index.html")

    with tempfile.TemporaryDirectory(prefix="行旅计划 D1 冻结验收 ") as raw_temp:
        temp_root = Path(raw_temp)
        install_root = temp_root / "可移动程序 根目录"
        resources_root = install_root / "resources"
        packaged_runtime = resources_root / "backend-runtime"
        packaged_frontend = resources_root / "frontend-dist"
        packaged_runtime.parent.mkdir(parents=True)
        shutil.copytree(runtime_root, packaged_runtime)
        shutil.copytree(frontend_source, packaged_frontend)
        install_root = install_root.resolve(strict=True)
        executable = packaged_runtime / "trip-backend.exe"
        config_dir = temp_root / "外置配置 与 资料"
        data_dir = config_dir / "用户资料 data"
        data_dir.mkdir(parents=True)
        config_path = config_dir / "desktop.env"

        # Explicitly seed a fresh QA-only schema before the packaged inspect;
        # packaged startup must never create a replacement empty database.
        Database(data_dir).initialize()
        database_path = data_dir / "trip_planner.sqlite3"
        if not database_path.is_file():
            raise RuntimeError("Explicit QA database pre-seeding failed")

        fake_server = _FakeLLMServer()
        fake_thread = threading.Thread(target=fake_server.serve_forever, daemon=True)
        fake_thread.start()
        fake_url = f"http://127.0.0.1:{fake_server.server_address[1]}/v1"
        port = _free_port()
        _write_config(
            config_path,
            data_dir=data_dir,
            frontend_dist=packaged_frontend,
            port=port,
            fake_llm_url=fake_url,
            worker_enabled=True,
        )

        try:
            before_inspect = database_path.stat()
            inspect_code, inspect_event = _run_inspect(
                executable, config_path, install_root, packaged_frontend, temp_root
            )
            if inspect_code != 0 or inspect_event.get("type") != "inspect":
                raise RuntimeError("Frozen inspect rejected the explicit external QA configuration")
            if inspect_event.get("protocol") != 1 or not inspect_event.get("config_valid"):
                raise RuntimeError("Frozen inspect omitted its valid D1 metadata")
            if inspect_event.get("frontend_dist") != str(packaged_frontend.resolve()):
                raise RuntimeError("Frozen inspect did not use resources/frontend-dist")
            if inspect_event.get("data_dir") != str(data_dir.resolve()) or inspect_event.get("amap_configured") is not False:
                raise RuntimeError("Frozen inspect exposed wrong data root or enabled a real Amap provider")
            after_inspect = database_path.stat()
            if (before_inspect.st_size, before_inspect.st_mtime_ns) != (
                after_inspect.st_size,
                after_inspect.st_mtime_ns,
            ):
                raise RuntimeError("Packaged inspect unexpectedly modified the pre-seeded SQLite database")

            missing_config = config_dir / "missing.env"
            missing_code, missing_event = _run_inspect(
                executable, missing_config, install_root, packaged_frontend, temp_root
            )
            if missing_code != 2 or set(missing_event) != {"protocol", "type", "stage", "code"}:
                raise RuntimeError("Packaged missing-config error did not use the exact four-field protocol")
            if missing_event.get("type") != "inspect_error" or missing_event.get("code") != "config_not_found":
                raise RuntimeError("Packaged missing config did not fail with config_not_found")

            missing_data = temp_root / "丢失 SQLite 资料"
            missing_db_config = config_dir / "missing-db.env"
            _write_config(
                missing_db_config,
                data_dir=missing_data,
                frontend_dist=packaged_frontend,
                port=port,
                fake_llm_url=fake_url,
                worker_enabled=False,
            )
            missing_db_code, missing_db_event = _run_inspect(
                executable, missing_db_config, install_root, packaged_frontend, temp_root
            )
            if missing_db_code != 2 or set(missing_db_event) != {"protocol", "type", "stage", "code"}:
                raise RuntimeError("Packaged missing-database error did not use the exact four-field protocol")
            if missing_db_event.get("type") != "inspect_error" or missing_db_event.get("code") != "app_data_dir_missing":
                raise RuntimeError("Packaged missing database did not fail closed")
            if missing_data.exists() or (missing_data / "trip_planner.sqlite3").exists():
                raise RuntimeError("Packaged inspect created a missing external data root or empty database")

            failed_server = _FrozenChild(
                executable, missing_db_config, install_root, missing_data, packaged_frontend, port, temp_root
            )
            failed_events = failed_server.wait_for({"error"}, timeout=60)
            if failed_server.process.wait(timeout=30) != 1:
                raise RuntimeError("Packaged serve with missing SQLite did not exit with failure")
            error_event = next(event for event in failed_events if event.get("type") == "error")
            if error_event.get("stage") != "config" or error_event.get("code") != "app_data_dir_missing":
                raise RuntimeError("Packaged serve did not reject a missing external database before bind")
            if missing_data.exists():
                raise RuntimeError("Packaged serve created a missing external data directory")
            _assert_port_closed(port)

            child = _FrozenChild(
                executable, config_path, install_root, data_dir, packaged_frontend, port, temp_root
            )
            ready = child.ready()
            if ready.get("origin") != f"http://127.0.0.1:{port}" or ready.get("port") != port:
                raise RuntimeError("Frozen ready event does not match the requested loopback origin")

            origin = f"http://127.0.0.1:{port}"
            no_cookie_opener = build_opener(ProxyHandler({}))
            unauth_status, _, _ = _request_json(no_cookie_opener, origin + "/api/knowledge/items")
            if unauth_status != 401:
                raise RuntimeError("Protected same-origin API accepted a request without a session cookie")
            home_status, home_type, home_body = _request_json(no_cookie_opener, origin + "/")
            if home_status != 200 or home_type != "text/html" or b"<!doctype html" not in home_body[:200].lower():
                raise RuntimeError("Packaged backend did not serve the included frontend on its own origin")

            cookie_jar = http.cookiejar.CookieJar()
            opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(cookie_jar))
            login_status, login_type, login_body = _request_json(
                opener,
                origin + "/api/auth/login",
                method="POST",
                payload={"password": "D1 临时验收密码-不复用"},
                origin=origin,
            )
            if _json_body(login_status, login_type, login_body).get("authenticated") is not True:
                raise RuntimeError("Frozen same-origin login failed to set an authenticated session")
            session_status, session_type, session_body = _request_json(opener, origin + "/api/auth/session")
            if _json_body(session_status, session_type, session_body).get("authenticated") is not True:
                raise RuntimeError("Frozen same-origin cookie session did not authenticate")

            trip_health_status, trip_health_type, trip_health_body = _request_json(
                opener, origin + "/api/trip/health"
            )
            trip_health = _json_body(trip_health_status, trip_health_type, trip_health_body)
            if trip_health.get("status") != "healthy" or not trip_health.get("agent_name"):
                raise RuntimeError("Existing trip health route could not construct the local fake-LLM SDK")
            if fake_server.calls:
                raise RuntimeError("Planner health unexpectedly made an external model request")

            item_status, item_type, item_body = _request_json(
                opener,
                origin + "/api/knowledge/items/text",
                method="POST",
                payload={"text": "避开拥挤路段", "city_hint": "重庆"},
                origin=origin,
            )
            item_payload = _json_body(item_status, item_type, item_body)
            item_id = item_payload.get("item_id")
            if not isinstance(item_id, str) or not item_id:
                raise RuntimeError("Frozen knowledge submission did not create a persisted item id")

            deadline = time.monotonic() + 90
            item_detail: dict[str, Any] | None = None
            while time.monotonic() < deadline:
                detail_status, detail_type, detail_body = _request_json(
                    opener, origin + f"/api/knowledge/items/{item_id}"
                )
                item_detail = _json_body(detail_status, detail_type, detail_body)
                jobs = item_detail.get("jobs", [])
                if any(isinstance(job, dict) and job.get("status") in {"succeeded", "failed"} for job in jobs):
                    break
                time.sleep(0.3)
            if item_detail is None:
                raise RuntimeError("Frozen knowledge submission could not be read back")
            jobs = item_detail.get("jobs", [])
            if not any(isinstance(job, dict) and job.get("status") == "succeeded" for job in jobs):
                job_errors = [
                    {"status": job.get("status"), "error_code": job.get("error_code")}
                    for job in jobs
                    if isinstance(job, dict)
                ]
                fake_calls = [
                    {
                        "path": call.get("path"),
                        "model": call.get("payload", {}).get("model")
                        if isinstance(call.get("payload"), dict)
                        else None,
                    }
                    for call in fake_server.calls
                ]
                raise RuntimeError(
                    "Real shared Worker did not complete the frozen knowledge extraction job; "
                    f"job_errors={job_errors}, loopback_fake_calls={fake_calls}"
                )
            if item_detail.get("item", {}).get("status") != "review_required":
                raise RuntimeError(
                    "Frozen knowledge extraction did not persist review_required state; "
                    f"status={item_detail.get('item', {}).get('status')}"
                )
            if len(fake_server.calls) != 1 or fake_server.calls[0].get("path") != "/v1/chat/completions":
                raise RuntimeError("Frozen worker did not make exactly one loopback OpenAI-compatible call")
            if fake_server.calls[0]["payload"].get("model") != "d1-local-extraction-smoke":
                raise RuntimeError("Frozen worker did not use the configured fake extraction model")

            snapshot = _database_snapshot(database_path, item_id)
            child.stop(by_eof=False)
            _assert_port_closed(port)

            restarted = _FrozenChild(
                executable, config_path, install_root, data_dir, packaged_frontend, port, temp_root
            )
            restarted_ready = restarted.ready()
            restart_snapshot = _database_snapshot(database_path, item_id)
            if restart_snapshot["server_id"] != snapshot["server_id"]:
                raise RuntimeError("Server identity changed after restarting the frozen runtime")
            persisted_status, persisted_type, persisted_body = _request_json(
                opener, origin + f"/api/knowledge/items/{item_id}"
            )
            persisted = _json_body(persisted_status, persisted_type, persisted_body)
            if persisted.get("item", {}).get("status") != "review_required":
                raise RuntimeError("Same-origin cookie or extracted item did not persist across restart")
            restarted.stop(by_eof=True)
            _assert_port_closed(port)

            stopped_snapshot = _database_snapshot(database_path, item_id)
            if stopped_snapshot != snapshot:
                raise RuntimeError("Frozen stop/restart changed the extracted item/job/artifact state")
            _run_backup_workflow(temp_root, data_dir, stopped_snapshot)

            return {
                "status": "passed",
                "inspect_read_only": True,
                "missing_config_and_database_fail_closed": True,
                "exact_owned_pid": child.process.pid == ready.get("pid")
                and restarted.process.pid == restarted_ready.get("pid"),
                "normal_stop_and_eof_close_listener": True,
                "cookie_session_survives_restart": True,
                "server_identity_survives_restart_and_restore": True,
                "shared_worker_job": "succeeded",
                "persisted_artifacts": sorted({row[0] for row in stopped_snapshot["artifact_rows"]}),
                "loopback_fake_openai_calls": len(fake_server.calls),
                "real_external_provider_calls": 0,
                "sqlite_integrity": stopped_snapshot["integrity"],
                "foreign_key_violations": stopped_snapshot["foreign_key_violations"],
                "existing_backup_create_verify_restore": "passed",
            }
        finally:
            # On assertion failure, prefer the protocol's EOF drain; never
            # silently taskkill a child that might still own an active Worker.
            for candidate in (locals().get("child"), locals().get("restarted")):
                if isinstance(candidate, _FrozenChild):
                    candidate.close_stdin_for_cleanup()
            fake_server.shutdown()
            fake_server.server_close()
            fake_thread.join(timeout=5)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-root", required=True, type=Path)
    parser.add_argument("--frontend-dist", required=True, type=Path)
    arguments = parser.parse_args()
    result = _run_smoke(arguments.runtime_root, arguments.frontend_dist)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
