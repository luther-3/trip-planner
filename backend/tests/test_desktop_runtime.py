from __future__ import annotations

import io
import json
import os
from contextlib import closing
from pathlib import Path
import queue
import pytest
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any

import httpx

from app.config import Settings, get_settings, reset_settings_cache
from app.desktop_runtime import clear_settings_environment, emit_protocol_event, parse_control_message


PROJECT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = PROJECT_DIR / "backend"
DESKTOP_ENTRY = BACKEND_DIR / "desktop_entry.py"
FRONTEND_DIST = PROJECT_DIR / "frontend" / "dist"
VENV_SITE_PACKAGES = PROJECT_DIR / ".venv" / "Lib" / "site-packages"


def _runtime_python() -> Path:
    if os.name == "nt":
        config = PROJECT_DIR / ".venv" / "pyvenv.cfg"
        for line in config.read_text(encoding="utf-8").splitlines():
            key, separator, value = line.partition("=")
            if separator and key.strip().casefold() == "executable":
                candidate = Path(value.strip())
                assert candidate.is_file()
                return candidate
        raise AssertionError(".venv/pyvenv.cfg does not declare its base interpreter")
    return Path(sys.executable).resolve()


def _write_config(path: Path, *, data_dir: Path, port: int) -> Path:
    values = {
        "APP_ENV": "production",
        "APP_ACCESS_PASSWORD": "desktop-test-password",
        "APP_DATA_DIR": str(data_dir.resolve()),
        "APP_FRONTEND_DIST": str(FRONTEND_DIST.resolve()),
        "HOST": "127.0.0.1",
        "PORT": str(port),
        "APP_ENABLE_DOCS": "false",
        "MOBILE_ENABLED": "false",
        "JOB_WORKER_ENABLED": "false",
        "KNOWLEDGE_WORKER_ENABLED": "false",
        "AUDIT_ENABLED": "false",
        "READINESS_ENABLED": "false",
        "RESTAURANT_ENABLED": "false",
        "TICKET_ENABLED": "false",
        "HOTEL_ENABLED": "false",
        "HOTEL_LIST_ENABLED": "false",
        "HOTEL_THIN_FLOW_ENABLED": "false",
    }
    path.write_text("\n".join(f"{key}={value}" for key, value in values.items()) + "\n", encoding="utf-8")
    return path.resolve()


def _packaged_fixture(
    tmp_path: Path,
    *,
    config_inside_root: bool = False,
    data_inside_root: bool = False,
    database_exists: bool = True,
    raw_data_dir: str | None = None,
    include_data_dir: bool = True,
    data_dir_exists: bool = True,
    config_file_exists: bool = True,
):
    install_root = tmp_path / "便携 安装"
    resources = install_root / "resources"
    frontend_dist = resources / "frontend-dist"
    frontend_dist.mkdir(parents=True)
    (frontend_dist / "index.html").write_text("<html>trip-test</html>", encoding="utf-8")

    profile = tmp_path / "用户 数据"
    config_path = (
        resources / "config" / "desktop.env"
        if config_inside_root
        else profile / "config" / "desktop.env"
    )
    config_path.parent.mkdir(parents=True, exist_ok=True)
    default_data_dir = install_root / "user-data" if data_inside_root else profile / "trip-data"
    data_dir = profile / "missing-data" if raw_data_dir == "<missing>" else default_data_dir
    if data_dir_exists and raw_data_dir != "<missing>":
        data_dir.mkdir(parents=True, exist_ok=True)
    config_data_dir = raw_data_dir if raw_data_dir not in (None, "<missing>") else str(data_dir.resolve())
    values = {
        "APP_ENV": "production",
        "APP_ACCESS_PASSWORD": "packaged-test-password",
        "APP_FRONTEND_DIST": str(FRONTEND_DIST.resolve()),
        "HOST": "127.0.0.1",
        "PORT": "8793",
        "JOB_WORKER_ENABLED": "false",
        "KNOWLEDGE_WORKER_ENABLED": "false",
        "MOBILE_ENABLED": "false",
        "AUDIT_ENABLED": "false",
        "HOTEL_ENABLED": "false",
        "READINESS_ENABLED": "false",
        "RESTAURANT_ENABLED": "false",
        "TICKET_ENABLED": "false",
    }
    if include_data_dir:
        values["APP_DATA_DIR"] = config_data_dir
    if config_file_exists:
        config_path.write_text(
            "\n".join(f"{key}={value}" for key, value in values.items()) + "\n",
            encoding="utf-8",
        )
    db_path = data_dir / "trip_planner.sqlite3"
    if database_exists and data_dir_exists and raw_data_dir != "<missing>":
        db_path.write_bytes(b"temporary-database-sentinel")
    settings = Settings(
        _env_file=None,
        app_env="production",
        app_access_password="packaged-test-password",
        app_data_dir=data_dir,
        app_frontend_dist=frontend_dist,
        host="127.0.0.1",
        port=8793,
        job_worker_enabled=False,
        knowledge_worker_enabled=False,
        mobile_enabled=False,
        audit_enabled=False,
        hotel_enabled=False,
        readiness_enabled=False,
        restaurant_enabled=False,
        ticket_enabled=False,
    )
    return install_root, frontend_dist, config_path.resolve(), data_dir.resolve(), db_path, settings


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _settings_env(path: Path, *, poison: bool = False) -> dict[str, str]:
    env = os.environ.copy()
    env.pop("TRIP_PLANNER_ENV_FILE", None)
    env["PYTHONPATH"] = str(VENV_SITE_PACKAGES.resolve())
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["TRIP_DESKTOP_NONCE"] = "b" * 32
    if poison:
        # The entry point must discard inherited Settings variables before
        # loading the explicit config. These sentinels must never win.
        env["APP_ACCESS_PASSWORD"] = "inherited-poison-password"
        env["LLM_API_KEY"] = "inherited-poison-key"
        env["APP_DATA_DIR"] = str(path.parent / "wrong-inherited-data")
        env["PORT"] = "8000"
        env["TRIP_PLANNER_ENV_FILE"] = str(path.parent / "wrong-inherited.env")
    return env


def test_desktop_environment_cleanup_includes_browser_map_credentials() -> None:
    environ = {
        "AMAP_WEB_JS_KEY": "web-key-sentinel",
        "AMAP_SECURITY_JS_CODE": "security-code-sentinel",
        "UNRELATED_SETTING": "retained",
    }
    removed = clear_settings_environment(environ)
    assert removed == {"AMAP_WEB_JS_KEY", "AMAP_SECURITY_JS_CODE"}
    assert environ == {"UNRELATED_SETTING": "retained"}


class _Child:
    def __init__(self, process: subprocess.Popen[str]) -> None:
        self.process = process
        self.events: queue.Queue[dict[str, Any] | str | None] = queue.Queue()
        self.stderr_parts: list[str] = []
        self.reader = threading.Thread(target=self._read_stdout, daemon=True)
        self.stderr_reader = threading.Thread(target=self._read_stderr, daemon=True)
        self.reader.start()
        self.stderr_reader.start()

    def _read_stdout(self) -> None:
        assert self.process.stdout is not None
        for line in self.process.stdout:
            try:
                self.events.put(json.loads(line))
            except json.JSONDecodeError:
                self.events.put(line)
        self.events.put(None)

    def _read_stderr(self) -> None:
        assert self.process.stderr is not None
        self.stderr_parts.extend(self.process.stderr.readlines())

    def event(self, *, timeout: float = 20) -> dict[str, Any]:
        try:
            value = self.events.get(timeout=timeout)
        except queue.Empty as exc:
            raise AssertionError("desktop child did not emit a protocol event in time") from exc
        if value is None and self.process.poll() is None:
            try:
                self.process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
        assert value is not None, (
            f"desktop child stdout closed early (exit={self.process.poll()}, "
            f"stderr_tail={''.join(self.stderr_parts[-8:])!r})"
        )
        assert isinstance(value, dict), f"non-JSON stdout line: {value!r}"
        return value

    def wait_for(self, event_type: str, *, timeout: float = 20) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            event = self.event(timeout=max(0.1, deadline - time.monotonic()))
            if event.get("type") == event_type:
                return event
        raise AssertionError(f"desktop child did not emit {event_type!r}")

    def close(self) -> None:
        if self.process.poll() is None:
            if self.process.stdin is not None:
                try:
                    self.process.stdin.write(
                        json.dumps({"protocol": 1, "type": "stop", "nonce": "b" * 32}) + "\n"
                    )
                    self.process.stdin.flush()
                    self.process.stdin.close()
                    self.process.wait(timeout=20)
                except (BrokenPipeError, OSError, ValueError, subprocess.TimeoutExpired):
                    # This is a test-owned child only. Avoid leaving it behind
                    # if the assertion itself fails before lifecycle completes.
                    self.process.kill()
                    self.process.wait(timeout=5)
        self.reader.join(timeout=2)
        self.stderr_reader.join(timeout=2)
        for stream in (self.process.stdout, self.process.stderr):
            if stream is not None:
                stream.close()


def _spawn_child(config: Path, *, port: int, data_dir: Path, frontend_dist: Path = FRONTEND_DIST) -> _Child:
    command = [
        str(_runtime_python()),
        str(DESKTOP_ENTRY),
        "serve",
        "--config",
        str(config.resolve()),
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--data-dir",
        str(data_dir.resolve()),
        "--frontend-dist",
        str(frontend_dist.resolve()),
    ]
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    process = subprocess.Popen(
        command,
        cwd=PROJECT_DIR,
        env=_settings_env(config, poison=True),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        bufsize=1,
        shell=False,
        creationflags=creationflags,
    )
    return _Child(process)


def _ready(child: _Child, *, port: int) -> dict[str, Any]:
    starting = child.event()
    assert starting == {
        "protocol": 1,
        "type": "starting",
        "nonce": "b" * 32,
        "pid": child.process.pid,
    }, f"spawn handle PID differs from child protocol PID: handle={child.process.pid}, record={starting!r}, args={child.process.args!r}"
    ready = child.wait_for("ready")
    assert ready["protocol"] == 1
    assert ready["nonce"] == "b" * 32
    assert ready["pid"] == child.process.pid
    assert ready["host"] == "127.0.0.1"
    assert ready["port"] == port
    assert ready["origin"] == f"http://127.0.0.1:{port}"
    assert child.process.poll() is None
    return ready


def _assert_listener_closed(port: int) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client:
        client.settimeout(0.5)
        assert client.connect_ex(("127.0.0.1", port)) != 0


def test_get_settings_supports_explicit_external_env_file_without_changing_default(monkeypatch, tmp_path: Path) -> None:
    explicit = tmp_path / "desktop.env"
    explicit.write_text("APP_ENV=test\nAPP_ACCESS_PASSWORD=explicit-test-secret\n", encoding="utf-8")
    monkeypatch.setenv("TRIP_PLANNER_ENV_FILE", str(explicit.resolve()))
    monkeypatch.setenv("APP_ENV", "development")
    reset_settings_cache()
    try:
        settings = get_settings()
        assert settings.app_env == "development"  # ordinary Settings env precedence remains intact
        monkeypatch.delenv("APP_ENV")
        reset_settings_cache()
        settings = get_settings()
        assert settings.app_env == "test"
        assert settings.app_access_password == "explicit-test-secret"
    finally:
        reset_settings_cache()


def test_control_message_requires_exact_ascii_nonce_and_bounded_line() -> None:
    valid = json.dumps({"protocol": 1, "type": "stop", "nonce": "b" * 32})
    assert parse_control_message(valid, "b" * 32) is True
    assert parse_control_message(valid, "c" * 32) is False
    assert parse_control_message(
        json.dumps({"protocol": 1, "type": "stop", "nonce": "b" * 31 + "中"}),
        "b" * 32,
    ) is False
    assert parse_control_message(valid + " " * (16 * 1024), "b" * 32) is False
    assert parse_control_message(
        json.dumps({"protocol": 1, "type": "stop", "nonce": "b" * 32, "pid": 123}),
        "b" * 32,
    ) is False


def test_protocol_output_uses_utf8_bytes_even_with_ascii_text_stdout(monkeypatch) -> None:
    class StrictAsciiStream:
        encoding = "ascii"

        def __init__(self) -> None:
            self.buffer = io.BytesIO()

        def write(self, _value: str) -> None:
            raise AssertionError("real protocol pipes must not use locale text encoding")

        def flush(self) -> None:
            pass

    stream = StrictAsciiStream()
    monkeypatch.setattr(sys, "__stdout__", stream)
    emit_protocol_event({"protocol": 1, "type": "inspect", "path": "C:/用户 数据/行旅.env"})
    assert stream.buffer.getvalue() == (
        '{"protocol":1,"type":"inspect","path":"C:/用户 数据/行旅.env"}\n'.encode("utf-8")
    )


def test_inspect_reads_only_explicit_config_and_emits_no_secrets(tmp_path: Path) -> None:
    port = _free_loopback_port()
    config = _write_config(tmp_path / "desktop.env", data_dir=tmp_path / "data", port=port)
    env = _settings_env(config, poison=True)
    completed = subprocess.run(
        [str(_runtime_python()), str(DESKTOP_ENTRY), "inspect", "--config", str(config)],
        cwd=PROJECT_DIR,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        shell=False,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["protocol"] == 1
    assert payload["type"] == "inspect"
    assert payload["config_exists"] is True
    assert payload["config_valid"] is True
    assert payload["config_path"] == str(config.resolve())
    assert payload["host"] == "127.0.0.1"
    assert payload["port"] == port
    assert payload["origin"] == f"http://127.0.0.1:{port}"
    assert payload["data_dir"] == str((tmp_path / "data").resolve())
    assert payload["frontend_dist"] == str(FRONTEND_DIST.resolve())
    assert payload["llm_configured"] is False
    assert payload["amap_configured"] is False
    assert "desktop-test-password" not in completed.stdout
    assert "inherited-poison" not in completed.stdout
    assert not (tmp_path / "data" / "trip_planner.sqlite3").exists()
    assert not (tmp_path / "wrong-inherited-data").exists()


def test_inspect_requires_explicit_absolute_config_and_does_not_fall_back(tmp_path: Path) -> None:
    completed = subprocess.run(
        [str(_runtime_python()), str(DESKTOP_ENTRY), "inspect"],
        cwd=PROJECT_DIR,
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
        shell=False,
        check=False,
    )
    assert completed.returncode != 0
    assert completed.stdout == ""

    relative = subprocess.run(
        [str(_runtime_python()), str(DESKTOP_ENTRY), "inspect", "--config", "some.env"],
        cwd=PROJECT_DIR,
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
        shell=False,
        check=False,
    )
    assert relative.returncode != 0
    assert relative.stdout == ""


def test_bind_conflict_fails_before_creating_database_or_starting_app(tmp_path: Path) -> None:
    port = _free_loopback_port()
    config = _write_config(tmp_path / "desktop.env", data_dir=tmp_path / "data", port=port)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as held:
        held.bind(("127.0.0.1", port))
        held.listen(1)
        child = _spawn_child(config, port=port, data_dir=tmp_path / "data")
        try:
            starting = child.event(timeout=10)
            assert starting["type"] == "starting"
            error = child.wait_for("error", timeout=10)
            assert error["stage"] == "bind"
            assert error["code"] == "address_in_use"
            assert error["nonce"] == "b" * 32
            assert error["pid"] == child.process.pid
            assert child.process.wait(timeout=10) != 0
        finally:
            child.close()
    assert not (tmp_path / "data" / "trip_planner.sqlite3").exists()


def test_owned_child_ready_cookie_login_stop_and_persistent_identity(tmp_path: Path) -> None:
    assert (FRONTEND_DIST / "index.html").is_file(), "D0 requires the existing built frontend dist"
    data_dir = tmp_path / "data"
    first_port = _free_loopback_port()
    config = _write_config(tmp_path / "desktop.env", data_dir=data_dir, port=first_port)
    child = _spawn_child(config, port=first_port, data_dir=data_dir)
    try:
        ready = _ready(child, port=first_port)
        with httpx.Client(base_url=ready["origin"], timeout=5, trust_env=False) as client:
            page = client.get("/")
            assert page.status_code == 200
            assert client.get("/api/auth/session").status_code == 401
            login = client.post("/api/auth/login", json={"password": "desktop-test-password"})
            assert login.status_code == 200
            assert "httponly" in login.headers["set-cookie"].lower()
            assert client.get("/api/auth/session").json() == {"authenticated": True}
            disabled = client.get("/api/mobile/trips")
            assert disabled.status_code == 503
            assert disabled.json()["detail"]["error_code"] == "mobile_disabled"
        child.process.stdin.write(json.dumps({"protocol": 1, "type": "stop", "nonce": "c" * 32}) + "\n")
        child.process.stdin.flush()
        time.sleep(0.2)
        assert child.process.poll() is None  # an unknown nonce cannot stop the owned service
        child.process.stdin.write(json.dumps({"protocol": 1, "type": "stop", "nonce": "b" * 32}) + "\n")
        child.process.stdin.flush()
        assert child.wait_for("stop_accepted")["pid"] == child.process.pid
        assert child.wait_for("stopped")["pid"] == child.process.pid
        assert child.process.wait(timeout=20) == 0
    finally:
        child.close()
    _assert_listener_closed(first_port)

    database_path = data_dir / "trip_planner.sqlite3"
    assert database_path.is_file()
    with closing(sqlite3.connect(database_path)) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        first_identity = connection.execute("SELECT server_id FROM server_identity WHERE id=1").fetchone()[0]
    assert first_identity

    second_port = _free_loopback_port()
    second = _spawn_child(config, port=second_port, data_dir=data_dir)
    try:
        ready = _ready(second, port=second_port)
        with httpx.Client(base_url=ready["origin"], timeout=5, trust_env=False) as client:
            assert client.get("/health").json()["status"] == "healthy"
        second.process.stdin.write(json.dumps({"protocol": 1, "type": "stop", "nonce": "b" * 32}) + "\n")
        second.process.stdin.flush()
        second.wait_for("stop_accepted")
        second.wait_for("stopped")
        assert second.process.wait(timeout=20) == 0
    finally:
        second.close()
    _assert_listener_closed(second_port)
    with closing(sqlite3.connect(database_path)) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        persisted_identity = connection.execute("SELECT server_id FROM server_identity WHERE id=1").fetchone()[0]
    assert persisted_identity == first_identity


def test_owned_child_parent_eof_requests_graceful_shutdown(tmp_path: Path) -> None:
    port = _free_loopback_port()
    config = _write_config(tmp_path / "desktop.env", data_dir=tmp_path / "data", port=port)
    child = _spawn_child(config, port=port, data_dir=tmp_path / "data")
    try:
        _ready(child, port=port)
        child.process.stdin.close()
        assert child.wait_for("stop_accepted")["pid"] == child.process.pid
        assert child.wait_for("stopped")["pid"] == child.process.pid
        assert child.process.wait(timeout=20) == 0
    finally:
        child.close()
    _assert_listener_closed(port)


def test_packaged_guard_accepts_only_existing_external_config_data_and_db(tmp_path: Path) -> None:
    from app.desktop_runtime import validate_packaged_paths

    install_root, frontend_dist, config_path, data_dir, database_path, settings = _packaged_fixture(tmp_path)
    before = database_path.read_bytes()
    validate_packaged_paths(
        settings,
        config_path,
        packaged_root=install_root,
        frontend_dist=frontend_dist,
    )
    # Inspect only resolves and stats paths; it must not open, migrate, or
    # rewrite the already-present database.
    assert database_path.read_bytes() == before
    assert config_path.is_file()
    assert data_dir.is_dir()


@pytest.mark.parametrize(
    ("fixture_options", "expected_code"),
    [
        ({"config_inside_root": True}, "config_inside_resources"),
        ({"data_inside_root": True}, "data_dir_inside_resources"),
        ({"database_exists": False}, "database_missing"),
        ({"raw_data_dir": "relative-data"}, "app_data_dir_must_be_absolute"),
        ({"include_data_dir": False}, "app_data_dir_not_explicit"),
        ({"raw_data_dir": "<missing>"}, "app_data_dir_missing"),
    ],
)
def test_packaged_guard_refuses_config_data_and_db_failures(
    tmp_path: Path,
    fixture_options: dict[str, Any],
    expected_code: str,
) -> None:
    from app.desktop_runtime import DesktopRuntimeError, validate_packaged_paths

    install_root, frontend_dist, config_path, _data_dir, database_path, settings = _packaged_fixture(
        tmp_path, **fixture_options
    )
    with pytest.raises(DesktopRuntimeError) as error:
        validate_packaged_paths(
            settings,
            config_path,
            packaged_root=install_root,
            frontend_dist=frontend_dist,
        )
    assert error.value.stage == "config"
    assert error.value.code == expected_code
    if expected_code == "database_missing":
        assert not database_path.exists()


def test_packaged_guard_rejects_frontend_path_not_fixed_resource(tmp_path: Path) -> None:
    from app.desktop_runtime import DesktopRuntimeError, validate_packaged_paths

    install_root, _frontend_dist, config_path, _data_dir, _database_path, settings = _packaged_fixture(tmp_path)
    with pytest.raises(DesktopRuntimeError) as error:
        validate_packaged_paths(
            settings,
            config_path,
            packaged_root=install_root,
            frontend_dist=FRONTEND_DIST,
        )
    assert error.value.code == "frontend_dist_mismatch"


def test_packaged_guard_requires_existing_frontend_resource_and_install_root(tmp_path: Path) -> None:
    from app.desktop_runtime import DesktopRuntimeError, validate_packaged_paths

    install_root, frontend_dist, config_path, _data_dir, _database_path, settings = _packaged_fixture(tmp_path)
    (frontend_dist / "index.html").unlink()
    with pytest.raises(DesktopRuntimeError) as frontend_error:
        validate_packaged_paths(
            settings,
            config_path,
            packaged_root=install_root,
            frontend_dist=frontend_dist,
        )
    assert frontend_error.value.code == "frontend_dist_missing"

    with pytest.raises(DesktopRuntimeError) as root_error:
        validate_packaged_paths(settings, config_path, packaged_root=tmp_path / "does-not-exist")
    assert root_error.value.code == "packaged_root_invalid"

    with pytest.raises(DesktopRuntimeError) as missing_root_error:
        validate_packaged_paths(settings, config_path, packaged_root=None)
    assert missing_root_error.value.code == "packaged_root_required"


def test_packaged_guard_rejects_missing_config_without_opening_database(tmp_path: Path) -> None:
    from app.desktop_runtime import DesktopRuntimeError, validate_packaged_paths

    install_root, frontend_dist, config_path, _data_dir, database_path, settings = _packaged_fixture(
        tmp_path, config_file_exists=False
    )
    with pytest.raises(DesktopRuntimeError) as error:
        validate_packaged_paths(
            settings,
            config_path,
            packaged_root=install_root,
            frontend_dist=frontend_dist,
        )
    assert error.value.code == "config_not_found"
    assert database_path.read_bytes() == b"temporary-database-sentinel"


@pytest.mark.parametrize("database_target_in_root", [False, True])
def test_packaged_guard_rejects_database_symlink_escape(tmp_path: Path, database_target_in_root: bool) -> None:
    from app.desktop_runtime import DesktopRuntimeError, validate_packaged_paths

    install_root, frontend_dist, config_path, _data_dir, database_path, settings = _packaged_fixture(tmp_path)
    database_path.unlink()
    if database_target_in_root:
        target = install_root / "resources" / "foreign.sqlite3"
    else:
        target = tmp_path / "escaped.sqlite3"
    target.write_bytes(b"temporary-database-sentinel")
    try:
        database_path.symlink_to(target)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"host does not permit test symlink creation: {exc}")
    with pytest.raises(DesktopRuntimeError) as error:
        validate_packaged_paths(
            settings,
            config_path,
            packaged_root=install_root,
            frontend_dist=frontend_dist,
        )
    assert error.value.code == (
        "database_inside_resources" if database_target_in_root else "database_outside_data_dir"
    )


def test_packaged_guard_checks_realpath_of_config_and_data_symlinks(tmp_path: Path) -> None:
    from app.desktop_runtime import DesktopRuntimeError, validate_packaged_paths

    install_root, frontend_dist, config_path, _data_dir, _database_path, settings = _packaged_fixture(tmp_path)
    internal_config = install_root / "resources" / "internal.env"
    internal_config.write_text(config_path.read_text(encoding="utf-8"), encoding="utf-8")
    external_config = tmp_path / "profile" / "config-link.env"
    try:
        external_config.symlink_to(internal_config)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"host does not permit test symlink creation: {exc}")
    with pytest.raises(DesktopRuntimeError) as config_error:
        validate_packaged_paths(
            settings,
            external_config,
            packaged_root=install_root,
            frontend_dist=frontend_dist,
        )
    assert config_error.value.code == "config_inside_resources"

    internal_data = install_root / "user-data"
    internal_data.mkdir()
    data_link = tmp_path / "profile" / "data-link"
    try:
        data_link.symlink_to(internal_data, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"host does not permit test symlink creation: {exc}")
    settings.app_data_dir = data_link
    config_path.write_text(
        config_path.read_text(encoding="utf-8").replace(
            f"APP_DATA_DIR={_data_dir}", f"APP_DATA_DIR={data_link}"
        ),
        encoding="utf-8",
    )
    with pytest.raises(DesktopRuntimeError) as data_error:
        validate_packaged_paths(
            settings,
            config_path,
            packaged_root=install_root,
            frontend_dist=frontend_dist,
        )
    assert data_error.value.code == "data_dir_inside_resources"


@pytest.mark.skipif(os.name != "nt", reason="Windows directory junction semantics")
def test_packaged_guard_rejects_data_directory_junction_into_install_tree(tmp_path: Path) -> None:
    from app.desktop_runtime import DesktopRuntimeError, validate_packaged_paths

    install_root, frontend_dist, config_path, _data_dir, _database_path, settings = _packaged_fixture(tmp_path)
    internal_data = install_root / "user-data"
    internal_data.mkdir()
    junction = tmp_path / "用户 数据" / "data-junction"
    child_env = os.environ.copy()
    child_env["TRIP_TEST_JUNCTION_LINK"] = str(junction)
    child_env["TRIP_TEST_JUNCTION_TARGET"] = str(internal_data)
    command = (
        "$ErrorActionPreference='Stop'; "
        "New-Item -ItemType Junction -Path $env:TRIP_TEST_JUNCTION_LINK "
        "-Target $env:TRIP_TEST_JUNCTION_TARGET | Out-Null"
    )
    try:
        created = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
            env=child_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            shell=False,
            check=False,
        )
    except FileNotFoundError:
        pytest.skip("Windows PowerShell is unavailable for junction setup")
    if created.returncode != 0:
        detail = (created.stderr + created.stdout).strip()[-400:]
        pytest.skip(f"host could not create an isolated NTFS junction: {detail}")

    settings.app_data_dir = junction
    config_path.write_text(
        config_path.read_text(encoding="utf-8").replace(
            f"APP_DATA_DIR={_data_dir}", f"APP_DATA_DIR={junction}"
        ),
        encoding="utf-8",
    )
    try:
        with pytest.raises(DesktopRuntimeError) as error:
            validate_packaged_paths(
                settings,
                config_path,
                packaged_root=install_root,
                frontend_dist=frontend_dist,
            )
        assert error.value.code == "data_dir_inside_resources"
    finally:
        # Remove only the newly-created junction itself; its target stays put.
        os.rmdir(junction)


def test_packaged_inspect_error_is_safely_serialized_and_does_not_create_db(tmp_path: Path) -> None:
    install_root, frontend_dist, config_path, _data_dir, database_path, _settings = _packaged_fixture(
        tmp_path, database_exists=False
    )
    completed = subprocess.run(
        [
            str(_runtime_python()),
            str(DESKTOP_ENTRY),
            "inspect",
            "--config",
            str(config_path),
            "--frontend-dist",
            str(frontend_dist),
            "--packaged-root",
            str(install_root),
        ],
        cwd=PROJECT_DIR,
        env=_settings_env(config_path, poison=True),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        shell=False,
        check=False,
    )
    assert completed.returncode == 2
    error = json.loads(completed.stdout)
    assert error == {
        "protocol": 1,
        "type": "inspect_error",
        "stage": "config",
        "code": "database_missing",
    }
    assert str(config_path) not in completed.stdout
    assert "packaged-test-password" not in completed.stdout
    assert not database_path.exists()


def test_packaged_serve_guard_rejects_missing_db_before_binding_or_creating_it(tmp_path: Path) -> None:
    install_root, frontend_dist, config_path, data_dir, database_path, settings = _packaged_fixture(
        tmp_path, database_exists=False
    )
    port = _free_loopback_port()
    command = [
        str(_runtime_python()),
        str(DESKTOP_ENTRY),
        "serve",
        "--config",
        str(config_path),
        "--host",
        settings.host,
        "--port",
        str(port),
        "--data-dir",
        str(data_dir),
        "--frontend-dist",
        str(frontend_dist),
        "--packaged-root",
        str(install_root),
    ]
    completed = subprocess.run(
        command,
        cwd=PROJECT_DIR,
        env=_settings_env(config_path, poison=True),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        shell=False,
        check=False,
    )
    events = [json.loads(line) for line in completed.stdout.splitlines()]
    assert completed.returncode != 0
    assert [event["type"] for event in events] == ["starting", "error"]
    assert events[-1]["stage"] == "config"
    assert events[-1]["code"] == "database_missing"
    assert not database_path.exists()
    _assert_listener_closed(port)
