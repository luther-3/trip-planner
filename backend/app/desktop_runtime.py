"""Owned-child lifecycle and the narrow stdio protocol for desktop mode."""

from __future__ import annotations

import asyncio
import errno
import hmac
import json
import logging
import os
import ipaddress
from pathlib import Path
import re
import socket
import sys
import threading
from typing import Any, Mapping, MutableMapping

import httpx

from .config import Settings, get_settings, reset_settings_cache


PROTOCOL_VERSION = 1
MAX_PROTOCOL_LINE_BYTES = 16 * 1024
NONCE_PATTERN = re.compile(r"^[0-9a-fA-F]{32,}$")
logger = logging.getLogger("trip_planner.desktop_runtime")


class DesktopRuntimeError(ValueError):
    """A safe-to-classify configuration or control-plane failure."""

    def __init__(self, stage: str, code: str) -> None:
        super().__init__(code)
        self.stage = stage
        self.code = code


def validate_nonce(value: str | None) -> bool:
    return bool(value and 32 <= len(value) <= 128 and len(value) % 2 == 0 and NONCE_PATTERN.fullmatch(value))


def _supported_host(host: str) -> bool:
    try:
        ipaddress.IPv4Address(host)
        return True
    except ipaddress.AddressValueError:
        return False


def _settings_environment_names() -> set[str]:
    names: set[str] = set()
    for name, field in Settings.model_fields.items():
        names.add(name.casefold())
        for alias in (field.alias, field.validation_alias):
            if isinstance(alias, str):
                names.add(alias.casefold())
            elif alias is not None:
                choices = getattr(alias, "choices", ())
                names.update(choice.casefold() for choice in choices if isinstance(choice, str))
    return names


def clear_settings_environment(environ: MutableMapping[str, str] | None = None) -> set[str]:
    """Remove inherited environment values that can override Settings fields."""
    target = os.environ if environ is None else environ
    settings_names = _settings_environment_names()
    removed = {key for key in tuple(target) if key.casefold() in settings_names}
    for key in removed:
        target.pop(key, None)
    return removed


def _absolute_path(value: str | Path, *, code: str, must_exist: bool = False) -> Path:
    path = Path(value)
    if not path.is_absolute():
        raise DesktopRuntimeError("config", code)
    try:
        resolved = path.resolve(strict=must_exist)
    except OSError as exc:
        raise DesktopRuntimeError("config", code) from exc
    return resolved


def load_desktop_settings(
    config_path: str | Path,
    *,
    host: str | None = None,
    port: int | None = None,
    data_dir: str | Path | None = None,
    frontend_dist: str | Path | None = None,
) -> tuple[Settings, Path]:
    """Load one explicit config after removing inherited Settings overrides."""
    config_file = _absolute_path(config_path, code="config_path_must_be_absolute")
    if not config_file.is_file():
        raise DesktopRuntimeError("config", "config_not_found")

    clear_settings_environment()
    os.environ["TRIP_PLANNER_ENV_FILE"] = str(config_file)
    overrides: dict[str, str] = {}
    if host is not None:
        overrides["HOST"] = host
    if port is not None:
        overrides["PORT"] = str(port)
    if data_dir is not None:
        overrides["APP_DATA_DIR"] = str(_absolute_path(data_dir, code="data_dir_must_be_absolute"))
    if frontend_dist is not None:
        overrides["APP_FRONTEND_DIST"] = str(
            _absolute_path(frontend_dist, code="frontend_dist_must_be_absolute")
        )
    os.environ.update(overrides)
    reset_settings_cache()
    try:
        settings = get_settings()
    except Exception as exc:
        raise DesktopRuntimeError("config", "invalid_config") from exc
    return settings, config_file


PACKAGED_INSPECT_ERROR_CODES = frozenset({
    "config_not_found",
    "invalid_config",
    "packaged_root_required",
    "packaged_root_invalid",
    "config_inside_resources",
    "app_data_dir_not_explicit",
    "app_data_dir_must_be_absolute",
    "app_data_dir_missing",
    "data_dir_inside_resources",
    "database_missing",
    "database_outside_data_dir",
    "database_inside_resources",
    "frontend_dist_mismatch",
    "frontend_dist_missing",
})


def _is_within_path(parent: Path, candidate: Path) -> bool:
    parent_key = os.path.normcase(os.path.normpath(str(parent)))
    candidate_key = os.path.normcase(os.path.normpath(str(candidate)))
    try:
        return os.path.commonpath((parent_key, candidate_key)) == parent_key
    except ValueError:
        return False


def _explicit_app_data_dir(config_path: Path) -> str | None:
    # pydantic-settings reads this dotenv syntax too; parsing with the same
    # dotenv library lets us distinguish an explicit absolute value from the
    # Settings fallback without logging or returning any other config values.
    try:
        from dotenv import dotenv_values

        values = dotenv_values(config_path, encoding="utf-8", interpolate=False)
    except Exception:
        return None
    for key, value in values.items():
        if isinstance(key, str) and key.casefold() == "app_data_dir" and isinstance(value, str):
            return value.strip()
    return None


def validate_packaged_paths(
    settings: Settings,
    config_path: str | Path,
    *,
    packaged_root: str | Path | None,
    frontend_dist: str | Path | None = None,
) -> None:
    """Reject packaged configurations that could silently select bundled or missing data.

    This validation only stats and resolves paths; it never opens the SQLite
    database. The install root is the directory containing the Electron EXE,
    with Python and frontend resources under its ``resources`` subdirectory.
    """
    if packaged_root is None:
        raise DesktopRuntimeError("config", "packaged_root_required")
    try:
        root_input = Path(packaged_root)
        if not root_input.is_absolute():
            raise OSError("root must be absolute")
        install_root = root_input.resolve(strict=True)
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise DesktopRuntimeError("config", "packaged_root_invalid") from exc
    if not install_root.is_dir():
        raise DesktopRuntimeError("config", "packaged_root_invalid")

    config_input = Path(config_path)
    if not config_input.is_absolute():
        raise DesktopRuntimeError("config", "config_not_found")
    config_real = config_input.resolve(strict=False)
    if _is_within_path(install_root, config_real):
        raise DesktopRuntimeError("config", "config_inside_resources")
    try:
        config_real = config_input.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise DesktopRuntimeError("config", "config_not_found") from exc
    if not config_real.is_file():
        raise DesktopRuntimeError("config", "config_not_found")
    if _is_within_path(install_root, config_real):
        raise DesktopRuntimeError("config", "config_inside_resources")

    explicit_data_dir = _explicit_app_data_dir(config_real)
    if explicit_data_dir is None or not explicit_data_dir:
        raise DesktopRuntimeError("config", "app_data_dir_not_explicit")
    configured_data_path = Path(explicit_data_dir)
    if not configured_data_path.is_absolute():
        raise DesktopRuntimeError("config", "app_data_dir_must_be_absolute")
    try:
        configured_data_real = configured_data_path.resolve(strict=True)
        effective_data_real = Path(settings.app_data_dir).resolve(strict=True)
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise DesktopRuntimeError("config", "app_data_dir_missing") from exc
    if not configured_data_real.is_dir() or not effective_data_real.is_dir():
        raise DesktopRuntimeError("config", "app_data_dir_missing")
    if os.path.normcase(str(configured_data_real)) != os.path.normcase(str(effective_data_real)):
        raise DesktopRuntimeError("config", "invalid_config")
    if _is_within_path(install_root, configured_data_real):
        raise DesktopRuntimeError("config", "data_dir_inside_resources")

    expected_frontend = install_root / "resources" / "frontend-dist"
    try:
        expected_frontend_real = expected_frontend.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise DesktopRuntimeError("config", "frontend_dist_missing") from exc
    if not expected_frontend_real.is_dir() or not (expected_frontend_real / "index.html").is_file():
        raise DesktopRuntimeError("config", "frontend_dist_missing")
    if frontend_dist is None:
        raise DesktopRuntimeError("config", "frontend_dist_missing")
    frontend_input = Path(frontend_dist)
    if not frontend_input.is_absolute():
        raise DesktopRuntimeError("config", "frontend_dist_mismatch")
    try:
        frontend_real = frontend_input.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise DesktopRuntimeError("config", "frontend_dist_missing") from exc
    if not frontend_real.is_dir() or not (frontend_real / "index.html").is_file():
        raise DesktopRuntimeError("config", "frontend_dist_missing")
    if os.path.normcase(str(frontend_real)) != os.path.normcase(str(expected_frontend_real)):
        raise DesktopRuntimeError("config", "frontend_dist_mismatch")

    database_path = configured_data_real / "trip_planner.sqlite3"
    try:
        database_real = database_path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise DesktopRuntimeError("config", "database_missing") from exc
    if not database_real.is_file():
        raise DesktopRuntimeError("config", "database_missing")
    if _is_within_path(install_root, database_path) or _is_within_path(install_root, database_real):
        raise DesktopRuntimeError("config", "database_inside_resources")
    if not _is_within_path(configured_data_real, database_real):
        raise DesktopRuntimeError("config", "database_outside_data_dir")


def origin_for_host(host: str, port: int) -> str:
    if not _supported_host(host):
        raise DesktopRuntimeError("config", "unsupported_host")
    normalized = str(ipaddress.IPv4Address(host))
    if normalized == "0.0.0.0":
        normalized = "127.0.0.1"
    return f"http://{normalized}:{port}"


def build_inspect_payload(settings: Settings, config_path: Path) -> dict[str, Any]:
    worker_enabled = settings.job_worker_enabled if settings.job_worker_enabled is not None else (
        settings.knowledge_worker_enabled
        or settings.audit_enabled
        or settings.hotel_enabled
        or settings.readiness_enabled
        or settings.restaurant_enabled
        or settings.ticket_enabled
    )
    try:
        settings.validate_runtime()
    except ValueError:
        config_valid = False
    else:
        config_valid = _supported_host(settings.host)
    origin = origin_for_host(settings.host, settings.port) if _supported_host(settings.host) else ""
    return {
        "protocol": PROTOCOL_VERSION,
        "type": "inspect",
        "config_exists": config_path.is_file(),
        "config_valid": config_valid,
        "config_path": str(config_path),
        "app_env": settings.app_env,
        "app_version": settings.app_version,
        "host": settings.host,
        "port": settings.port,
        "origin": origin,
        "data_dir": str(settings.app_data_dir.resolve()),
        "frontend_dist": str(settings.app_frontend_dist.resolve()),
        "llm_configured": bool(settings.llm_api_key or settings.openai_api_key),
        "amap_configured": bool(settings.amap_api_key),
        "mobile_enabled": settings.mobile_enabled,
        "worker_enabled": bool(worker_enabled),
    }


def emit_protocol_event(payload: Mapping[str, Any]) -> None:
    line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    encoded = line.encode("utf-8")
    if len(encoded) + 1 > MAX_PROTOCOL_LINE_BYTES:
        raise ValueError("protocol event exceeds maximum line size")
    stream = sys.__stdout__ or sys.stdout
    binary_stream = getattr(stream, "buffer", None)
    if binary_stream is not None:
        binary_stream.write(encoded + b"\n")
        binary_stream.flush()
    else:
        # In-memory test/capture streams have no byte buffer. Keep that
        # fallback while real subprocess pipes always receive UTF-8 bytes,
        # independent of Windows locale or the parent's Python environment.
        stream.write(line + "\n")
        stream.flush()


def make_event(event_type: str, nonce: str, pid: int, **fields: Any) -> dict[str, Any]:
    return {
        "protocol": PROTOCOL_VERSION,
        "type": event_type,
        "nonce": nonce,
        "pid": pid,
        **fields,
    }


def parse_control_message(line: str | bytes, nonce: str) -> bool:
    """Return true only for the exact supported stop message and nonce."""
    if isinstance(line, bytes):
        if len(line) > MAX_PROTOCOL_LINE_BYTES:
            return False
        try:
            line = line.decode("utf-8")
        except UnicodeDecodeError:
            return False
    if len(line.encode("utf-8")) > MAX_PROTOCOL_LINE_BYTES:
        return False
    try:
        payload = json.loads(line)
    except (json.JSONDecodeError, TypeError):
        return False
    if not isinstance(payload, dict) or set(payload) != {"protocol", "type", "nonce"}:
        return False
    protocol = payload.get("protocol")
    supplied_nonce = payload.get("nonce")
    return (
        isinstance(protocol, int)
        and not isinstance(protocol, bool)
        and protocol == PROTOCOL_VERSION
        and payload.get("type") == "stop"
        and isinstance(supplied_nonce, str)
        and supplied_nonce.isascii()
        and hmac.compare_digest(supplied_nonce, nonce)
    )


def bind_listener(host: str, port: int) -> socket.socket:
    """Bind and listen exclusively before importing or starting the app."""
    if not _supported_host(host):
        raise DesktopRuntimeError("config", "unsupported_host")
    try:
        address = (str(ipaddress.IPv4Address(host)), port)
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP)
    except OSError as exc:
        raise DesktopRuntimeError("bind", "bind_failed") from exc

    try:
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        listener.bind(address)
        listener.listen(socket.SOMAXCONN)
    except OSError as exc:
        listener.close()
        if exc.errno == errno.EADDRINUSE or getattr(exc, "winerror", None) == 10048:
            raise DesktopRuntimeError("bind", "address_in_use") from exc
        raise DesktopRuntimeError("bind", "bind_failed") from exc
    return listener


def _start_stdin_reader(loop: asyncio.AbstractEventLoop, inbox: asyncio.Queue[str | None]) -> None:
    def read_lines() -> None:
        while True:
            try:
                line = sys.stdin.readline(MAX_PROTOCOL_LINE_BYTES + 1)
            except (OSError, ValueError):
                line = ""
            if line == "":
                loop.call_soon_threadsafe(inbox.put_nowait, None)
                return
            if len(line.encode("utf-8", errors="replace")) > MAX_PROTOCOL_LINE_BYTES:
                # Drain the rest of this line before reading another command.
                while line and not line.endswith("\n"):
                    try:
                        line = sys.stdin.readline(MAX_PROTOCOL_LINE_BYTES + 1)
                    except (OSError, ValueError):
                        line = ""
                loop.call_soon_threadsafe(inbox.put_nowait, "\0oversized")
                continue
            loop.call_soon_threadsafe(inbox.put_nowait, line)

    threading.Thread(target=read_lines, name="desktop-stdin-control", daemon=True).start()


async def _wait_for_control(
    server: Any,
    inbox: asyncio.Queue[str | None],
    *,
    nonce: str,
    pid: int,
) -> None:
    while True:
        line = await inbox.get()
        if line is None:
            emit_protocol_event(make_event("stop_accepted", nonce, pid))
            server.should_exit = True
            return
        if parse_control_message(line, nonce):
            emit_protocol_event(make_event("stop_accepted", nonce, pid))
            server.should_exit = True
            return


async def _serve_uvicorn(server: Any, listener: socket.socket) -> int:
    try:
        await server.serve(sockets=[listener])
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 1
    except BaseException:
        logger.exception("Owned backend server failed")
        return 1
    return 0


async def _wait_started_and_health(
    server: Any,
    server_task: asyncio.Task[int],
    control_task: asyncio.Task[None],
    *,
    origin: str,
) -> bool:
    deadline = asyncio.get_running_loop().time() + 90
    while not server.started:
        if control_task.done() or server.should_exit:
            return False
        if server_task.done():
            return False
        if asyncio.get_running_loop().time() >= deadline:
            raise DesktopRuntimeError("startup", "startup_timeout")
        await asyncio.sleep(0.05)
    if control_task.done() or server.should_exit:
        return False

    async with httpx.AsyncClient(trust_env=False, timeout=1.0) as client:
        health_deadline = asyncio.get_running_loop().time() + 10
        while asyncio.get_running_loop().time() < health_deadline:
            if control_task.done() or server.should_exit or server_task.done():
                return False
            try:
                response = await client.get(f"{origin}/health")
                body = response.json() if response.status_code == 200 else None
                if isinstance(body, dict) and body.get("status") == "healthy":
                    return not control_task.done() and not server.should_exit
            except (httpx.HTTPError, ValueError):
                pass
            await asyncio.sleep(0.1)
    raise DesktopRuntimeError("health", "health_check_failed")


async def run_owned_server(settings: Settings, *, nonce: str, listener: socket.socket) -> int:
    pid = os.getpid()
    control_inbox: asyncio.Queue[str | None] = asyncio.Queue()
    loop = asyncio.get_running_loop()
    # Port ownership is established before importing the full API module. The
    # factory is intentionally not constructed on a bind failure.
    try:
        from app.api.main import create_app
        import uvicorn

        application = create_app(settings)
        config = uvicorn.Config(
            application,
            host=settings.host,
            port=settings.port,
            reload=False,
            workers=1,
            lifespan="on",
            log_level=settings.log_level.lower(),
        )
        server = uvicorn.Server(config)
    except Exception:
        logger.exception("Could not construct the owned backend app")
        emit_protocol_event(make_event("error", nonce, pid, stage="app_import", code="startup_failed"))
        return 1

    _start_stdin_reader(loop, control_inbox)
    control_task = asyncio.create_task(_wait_for_control(server, control_inbox, nonce=nonce, pid=pid))
    server_task = asyncio.create_task(_serve_uvicorn(server, listener), name="owned-uvicorn-server")
    try:
        try:
            ready = await _wait_started_and_health(
                server, server_task, control_task, origin=origin_for_host(settings.host, settings.port)
            )
        except DesktopRuntimeError as exc:
            emit_protocol_event(make_event("error", nonce, pid, stage=exc.stage, code=exc.code))
            server.should_exit = True
            await server_task
            return 1

        if ready:
            emit_protocol_event(make_event(
                "ready",
                nonce,
                pid,
                host=settings.host,
                port=settings.port,
                origin=origin_for_host(settings.host, settings.port),
            ))

        uvicorn_result = await server_task
        if control_task.done() and server.should_exit and uvicorn_result == 0:
            emit_protocol_event(make_event("stopped", nonce, pid))
            return 0
        if uvicorn_result != 0:
            emit_protocol_event(make_event("error", nonce, pid, stage="startup", code="startup_failed"))
            return 1
        return 1
    finally:
        if not control_task.done():
            control_task.cancel()
        listener.close()
