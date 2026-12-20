"""Narrow, local-only configuration control for the desktop host.

Secrets arrive only over bounded stdin JSON and are written to an external
dotenv file.  This module deliberately does not import the FastAPI app, create
workers, or make provider requests.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import time
import uuid
from typing import Any, BinaryIO, Iterator, Mapping
from urllib.parse import urlsplit

from dotenv import dotenv_values
from dotenv.parser import parse_stream

from .config import BACKEND_DIR, Settings, valid_access_password
from .db import Database
from .repositories.server_identity_repository import ServerIdentityRepository


CONTROL_PROTOCOL_VERSION = 1
MAX_CONTROL_REQUEST_BYTES = 64 * 1024
MAX_CONFIG_BYTES = 2 * 1024 * 1024
CONTROL_LOCK_TIMEOUT_SECONDS = 2.0
PROFILE_MARKER_NAME = ".trip-planner-profile.json"
CONTROL_LOCK_NAME = ".trip-planner-control.lock"
DATABASE_FILE_NAME = "trip_planner.sqlite3"

EDITABLE_TEXT_FIELDS: dict[str, tuple[str, int, str]] = {
    # request-name: (dotenv-name, max length, value kind)
    "llm_base_url": ("LLM_BASE_URL", 2048, "url"),
    "llm_model_id": ("LLM_MODEL_ID", 256, "model"),
    "extraction_base_url": ("EXTRACTION_BASE_URL", 2048, "url"),
    "extraction_model_id": ("EXTRACTION_MODEL_ID", 256, "model"),
    "ocr_base_url": ("OCR_BASE_URL", 2048, "url"),
    "ocr_model_id": ("OCR_MODEL_ID", 256, "model"),
    "ocr_fallback_model_id": ("OCR_FALLBACK_MODEL_ID", 256, "model"),
}
EDITABLE_SECRET_FIELDS: dict[str, tuple[str, int]] = {
    # API keys, browser credentials, and the mobile password are never read
    # back. The public JS key uses the same write-only contract for consistency.
    "llm_api_key": ("LLM_API_KEY", 4096),
    "extraction_api_key": ("EXTRACTION_API_KEY", 4096),
    "ocr_api_key": ("OCR_API_KEY", 4096),
    "amap_api_key": ("AMAP_API_KEY", 4096),
    "amap_web_js_key": ("AMAP_WEB_JS_KEY", 4096),
    "amap_security_js_code": ("AMAP_SECURITY_JS_CODE", 4096),
    "app_access_password": ("APP_ACCESS_PASSWORD", 1024),
}
EDITABLE_PORT_FIELD = "port"
EDITABLE_FIELDS = frozenset((*EDITABLE_TEXT_FIELDS, EDITABLE_PORT_FIELD))
SECRET_FIELDS = frozenset(EDITABLE_SECRET_FIELDS)
REQUEST_FIELD_NAMES = EDITABLE_FIELDS | SECRET_FIELDS
URL_FIELD_NAMES = frozenset({"llm_base_url", "extraction_base_url", "ocr_base_url"})
MODEL_FIELD_NAMES = frozenset({"llm_model_id", "extraction_model_id", "ocr_model_id", "ocr_fallback_model_id"})
SETUP_ONLY_REQUIRED_SECRETS = frozenset({"llm_api_key", "amap_api_key", "app_access_password"})
SETUP_REQUIRED_TEXT_FIELDS = frozenset({"llm_base_url", "llm_model_id"})
SCREENSHOT_FEATURE_ENABLE_UPDATES = {
    "job_worker_enabled": "true",
    "knowledge_worker_enabled": "true",
    "knowledge_enable_image_upload": "true",
    "hotel_enabled": "true",
    "hotel_enable_image_upload": "true",
    "hotel_list_enabled": "true",
    "hotel_thin_flow_enabled": "true",
}
SECRET_ACTIONS = frozenset({"keep", "set", "clear"})
OPERATIONS = frozenset({"read", "status", "save", "setup"})

_SAFE_FIELD_NAMES = frozenset(REQUEST_FIELD_NAMES | {
    "openai_api_key", "openai_base_url", "openai_model", "legacy_openai_base_url", "llm_effective_api_key",
})
_KNOWN_SETTINGS_NAMES = frozenset(name.casefold() for name in Settings.model_fields)
_UUID_HEX_RE = re.compile(r"^[0-9a-f]{32}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ASSIGNMENT_RE = re.compile(
    r"^(?P<prefix>\s*(?:export\s+)?[A-Za-z_][A-Za-z0-9_]*\s*=\s*)"
)


class DesktopConfigurationError(ValueError):
    """A static control-plane error safe to return to the renderer."""

    def __init__(self, code: str, field: str | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.field = field if field in _SAFE_FIELD_NAMES else None


@dataclass(frozen=True)
class ControlPaths:
    config_path: Path
    user_data_dir: Path
    default_config_path: Path
    config_dir: Path
    default_data_dir: Path
    marker_path: Path
    lock_path: Path
    frontend_dist: Path
    packaged_root: Path | None


def _path_key(path: Path) -> str:
    return os.path.normcase(os.path.normpath(str(path)))


def _same_path(left: Path, right: Path) -> bool:
    return _path_key(left) == _path_key(right)


def _is_reparse_point(info: os.stat_result) -> bool:
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    attributes = getattr(info, "st_file_attributes", 0)
    return stat.S_ISLNK(info.st_mode) or bool(attributes & reparse_flag)


def _lstat_or_none(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise DesktopConfigurationError("unsafe_path") from exc


def _assert_no_reparse_components(path: Path) -> None:
    """Reject symlinks/junctions at every existing component of a target."""
    candidate = Path(os.path.abspath(path))
    current = Path(candidate.anchor)
    for component in candidate.parts[1:]:
        current = current / component
        info = _lstat_or_none(current)
        if info is not None and _is_reparse_point(info):
            raise DesktopConfigurationError("unsafe_path")


def _canonical_absolute(value: str | Path, *, code: str, must_exist: bool) -> Path:
    candidate = Path(value)
    if not candidate.is_absolute():
        raise DesktopConfigurationError(code)
    candidate = Path(os.path.abspath(candidate))
    _assert_no_reparse_components(candidate)
    try:
        resolved = candidate.resolve(strict=must_exist)
    except (OSError, RuntimeError, ValueError) as exc:
        raise DesktopConfigurationError(code) from exc
    if not _same_path(candidate, resolved):
        raise DesktopConfigurationError("unsafe_path")
    return resolved


def _require_directory(path: Path, code: str) -> None:
    info = _lstat_or_none(path)
    if info is None or _is_reparse_point(info) or not stat.S_ISDIR(info.st_mode):
        raise DesktopConfigurationError(code)


def _require_regular_file(path: Path, code: str) -> None:
    info = _lstat_or_none(path)
    if info is None or _is_reparse_point(info) or not stat.S_ISREG(info.st_mode):
        raise DesktopConfigurationError(code)


def _is_regular_file(path: Path) -> bool:
    info = _lstat_or_none(path)
    if info is None:
        return False
    if _is_reparse_point(info):
        raise DesktopConfigurationError("unsafe_path")
    if not stat.S_ISREG(info.st_mode):
        raise DesktopConfigurationError("unsafe_path")
    return True


def _is_directory(path: Path) -> bool:
    info = _lstat_or_none(path)
    if info is None:
        return False
    if _is_reparse_point(info):
        raise DesktopConfigurationError("unsafe_path")
    if not stat.S_ISDIR(info.st_mode):
        return False
    return True


def _make_paths(
    *,
    config_path: str | Path,
    user_data_dir: str | Path,
    frontend_dist: str | Path,
    packaged_root: str | Path | None = None,
) -> ControlPaths:
    user_data = _canonical_absolute(user_data_dir, code="user_data_path_invalid", must_exist=True)
    _require_directory(user_data, "user_data_path_invalid")
    config = _canonical_absolute(config_path, code="config_path_invalid", must_exist=False)
    frontend = _canonical_absolute(frontend_dist, code="frontend_path_invalid", must_exist=True)
    _require_directory(frontend, "frontend_path_invalid")
    index_path = frontend / "index.html"
    _require_regular_file(index_path, "frontend_path_invalid")
    root = None
    if packaged_root is not None:
        root = _canonical_absolute(packaged_root, code="packaged_root_invalid", must_exist=True)
        _require_directory(root, "packaged_root_invalid")
        resources = root / "resources"
        _require_directory(resources, "packaged_root_invalid")
        expected_frontend = resources / "frontend-dist"
        if not _same_path(frontend, expected_frontend.resolve(strict=True)):
            raise DesktopConfigurationError("frontend_path_invalid")
        if _is_within(root, config) or _is_within(root, user_data):
            raise DesktopConfigurationError("unsafe_path")
    return ControlPaths(
        config_path=config,
        user_data_dir=user_data,
        default_config_path=user_data / "config" / "desktop.env",
        config_dir=user_data / "config",
        default_data_dir=user_data / "data",
        marker_path=user_data / PROFILE_MARKER_NAME,
        lock_path=user_data / CONTROL_LOCK_NAME,
        frontend_dist=frontend,
        packaged_root=root,
    )


def _is_within(root: Path, candidate: Path) -> bool:
    try:
        return os.path.commonpath((_path_key(root), _path_key(candidate))) == _path_key(root)
    except ValueError:
        return False


def _validate_context_targets(paths: ControlPaths) -> None:
    _assert_no_reparse_components(paths.config_path)
    _assert_no_reparse_components(paths.config_path.parent)
    _assert_no_reparse_components(paths.marker_path)
    _assert_no_reparse_components(paths.lock_path)
    if paths.packaged_root and _is_within(paths.packaged_root, paths.config_path):
        raise DesktopConfigurationError("unsafe_path")
    if paths.config_path.exists():
        _require_regular_file(paths.config_path, "unsafe_path")


@contextmanager
def _configuration_lock(path: Path) -> Iterator[None]:
    """Kernel-released interprocess lock shared by read/save/setup commands."""
    _assert_no_reparse_components(path)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags, 0o600)
    except OSError as exc:
        raise DesktopConfigurationError("configuration_busy") from exc
    locked = False
    try:
        info = os.fstat(descriptor)
        path_info = _lstat_or_none(path)
        if not stat.S_ISREG(info.st_mode) or path_info is None or _is_reparse_point(path_info):
            raise DesktopConfigurationError("unsafe_path")
        if info.st_size == 0:
            os.write(descriptor, b"\0")
            os.fsync(descriptor)
        deadline = time.monotonic() + CONTROL_LOCK_TIMEOUT_SECONDS
        if os.name == "nt":
            import msvcrt

            while True:
                try:
                    os.lseek(descriptor, 0, os.SEEK_SET)
                    msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError as exc:
                    if time.monotonic() >= deadline:
                        raise DesktopConfigurationError("configuration_busy") from exc
                    time.sleep(0.025)
        else:
            import fcntl

            while True:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except BlockingIOError as exc:
                    if time.monotonic() >= deadline:
                        raise DesktopConfigurationError("configuration_busy") from exc
                    time.sleep(0.025)
        yield
    finally:
        if locked:
            try:
                if os.name == "nt":
                    import msvcrt

                    os.lseek(descriptor, 0, os.SEEK_SET)
                    msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(descriptor, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(descriptor)


def _read_regular_file(path: Path, *, limit: int, too_large_code: str) -> bytes:
    _require_regular_file(path, "unsafe_path")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise DesktopConfigurationError("file_read_failed") from exc
    try:
        before = os.fstat(descriptor)
        current = _lstat_or_none(path)
        if current is None or _is_reparse_point(current) or not stat.S_ISREG(current.st_mode):
            raise DesktopConfigurationError("unsafe_path")
        if (before.st_dev, before.st_ino) != (current.st_dev, current.st_ino):
            raise DesktopConfigurationError("unsafe_path")
        chunks: list[bytes] = []
        total = 0
        while total <= limit:
            chunk = os.read(descriptor, min(65536, limit + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > limit:
            raise DesktopConfigurationError(too_large_code)
        return b"".join(chunks)
    finally:
        os.close(descriptor)


def _write_new_file(path: Path, content: bytes) -> None:
    _assert_no_reparse_components(path.parent)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags, 0o600)
    except OSError as exc:
        raise DesktopConfigurationError("write_failed") from exc
    close_descriptor = True
    try:
        view = memoryview(content)
        offset = 0
        while offset < len(view):
            written = os.write(descriptor, view[offset:])
            if written <= 0:
                raise OSError("short write")
            offset += written
        os.fsync(descriptor)
    except OSError as exc:
        try:
            os.close(descriptor)
        except OSError:
            pass
        close_descriptor = False
        try:
            info = _lstat_or_none(path)
            if info is not None and not _is_reparse_point(info) and stat.S_ISREG(info.st_mode):
                path.unlink()
        except OSError:
            pass
        raise DesktopConfigurationError("write_failed") from exc
    finally:
        if close_descriptor:
            os.close(descriptor)


def _atomic_replace(source: Path, target: Path) -> None:
    os.replace(source, target)


def _atomic_write(path: Path, content: bytes) -> None:
    _assert_no_reparse_components(path.parent)
    if _lstat_or_none(path) is not None:
        _require_regular_file(path, "unsafe_path")
    temporary = path.parent / f".{path.name}.tmp-{uuid.uuid4().hex}"
    try:
        _write_new_file(temporary, content)
        _assert_no_reparse_components(path.parent)
        if _lstat_or_none(path) is not None:
            _require_regular_file(path, "unsafe_path")
        _atomic_replace(temporary, path)
        _require_regular_file(path, "unsafe_path")
    except Exception as exc:
        try:
            info = _lstat_or_none(temporary)
            if info is not None and not _is_reparse_point(info) and stat.S_ISREG(info.st_mode):
                temporary.unlink()
        except OSError:
            pass
        if isinstance(exc, DesktopConfigurationError):
            raise
        raise DesktopConfigurationError("write_failed") from exc


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _config_target_id(path: Path) -> str:
    normalized = _path_key(path).encode("utf-8")
    return _sha256(normalized)


def _marker_payload(
    *,
    status: str,
    config_target_id: str,
    profile_id: str,
    setup_id: str | None = None,
    server_id: str | None = None,
    config_sha256: str | None = None,
) -> dict[str, Any]:
    return {
        "schema": 1,
        "status": status,
        "config_target_id": config_target_id,
        "profile_id": profile_id,
        "setup_id": setup_id,
        "server_id": server_id,
        "config_sha256": config_sha256,
    }


def _encode_marker(marker: Mapping[str, Any]) -> bytes:
    return (json.dumps(marker, ensure_ascii=True, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def _validate_marker(value: Any) -> dict[str, Any]:
    expected = {
        "schema", "status", "config_target_id", "profile_id", "setup_id", "server_id", "config_sha256",
    }
    if not isinstance(value, dict) or set(value) != expected:
        raise DesktopConfigurationError("profile_marker_invalid")
    if value.get("schema") != 1 or isinstance(value.get("schema"), bool):
        raise DesktopConfigurationError("profile_marker_invalid")
    if value.get("status") not in {"known", "initializing", "prepared", "complete"}:
        raise DesktopConfigurationError("profile_marker_invalid")
    for key in ("config_target_id",):
        if not isinstance(value.get(key), str) or not _SHA256_RE.fullmatch(value[key]):
            raise DesktopConfigurationError("profile_marker_invalid")
    if not isinstance(value.get("profile_id"), str) or not _UUID_HEX_RE.fullmatch(value["profile_id"]):
        raise DesktopConfigurationError("profile_marker_invalid")
    setup_id = value.get("setup_id")
    server_id = value.get("server_id")
    config_hash = value.get("config_sha256")
    if setup_id is not None and (not isinstance(setup_id, str) or not _UUID_HEX_RE.fullmatch(setup_id)):
        raise DesktopConfigurationError("profile_marker_invalid")
    if server_id is not None:
        try:
            if str(uuid.UUID(server_id)) != server_id:
                raise ValueError("not canonical")
        except (ValueError, TypeError, AttributeError) as exc:
            raise DesktopConfigurationError("profile_marker_invalid") from exc
    if config_hash is not None and (not isinstance(config_hash, str) or not _SHA256_RE.fullmatch(config_hash)):
        raise DesktopConfigurationError("profile_marker_invalid")
    status = value["status"]
    if status == "known" and any(item is not None for item in (setup_id, server_id, config_hash)):
        raise DesktopConfigurationError("profile_marker_invalid")
    if status == "initializing" and (setup_id is None or server_id is not None or config_hash is not None):
        raise DesktopConfigurationError("profile_marker_invalid")
    if status in {"prepared", "complete"} and (setup_id is None or server_id is None or config_hash is None):
        raise DesktopConfigurationError("profile_marker_invalid")
    return value


def _read_marker(paths: ControlPaths) -> dict[str, Any] | None:
    if not _is_regular_file(paths.marker_path):
        return None
    raw = _read_regular_file(paths.marker_path, limit=4096, too_large_code="profile_marker_invalid")
    try:
        payload = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_json_object)
    except Exception as exc:
        raise DesktopConfigurationError("profile_marker_invalid") from exc
    return _validate_marker(payload)


def _create_marker(paths: ControlPaths, marker: Mapping[str, Any]) -> None:
    try:
        _write_new_file(paths.marker_path, _encode_marker(marker))
    except DesktopConfigurationError:
        if _is_regular_file(paths.marker_path):
            raise DesktopConfigurationError("profile_marker_conflict")
        raise


def _update_marker(paths: ControlPaths, marker: Mapping[str, Any]) -> None:
    _atomic_write(paths.marker_path, _encode_marker(marker))


def _has_entries(directory: Path) -> bool:
    if not _is_directory(directory):
        return False
    _assert_no_reparse_components(directory)
    try:
        return next(directory.iterdir(), None) is not None
    except OSError as exc:
        raise DesktopConfigurationError("unsafe_path") from exc


def _dotenv_text_values(text: str) -> dict[str, str]:
    if "\0" in text:
        raise DesktopConfigurationError("config_invalid")
    parsed: dict[str, str] = {}
    counts: dict[str, int] = {}
    try:
        for binding in parse_stream(io.StringIO(text)):
            if binding.key is None:
                continue
            canonical = binding.key.casefold()
            if canonical in _KNOWN_SETTINGS_NAMES:
                counts[canonical] = counts.get(canonical, 0) + 1
                if counts[canonical] > 1:
                    raise DesktopConfigurationError("config_duplicate_key")
                if binding.error:
                    raise DesktopConfigurationError("config_invalid")
                if isinstance(binding.value, str) and ("\r" in binding.value or "\n" in binding.value):
                    # Refuse ambiguous multiline settings; unrelated multiline
                    # dotenv values remain byte-for-byte intact.
                    raise DesktopConfigurationError("config_multiline_value")
        values = dotenv_values(stream=io.StringIO(text), interpolate=True, encoding="utf-8")
    except DesktopConfigurationError:
        raise
    except Exception as exc:
        raise DesktopConfigurationError("config_invalid") from exc
    for key, value in values.items():
        if isinstance(key, str):
            parsed[key.casefold()] = "" if value is None else str(value)
    return parsed


@contextmanager
def _without_settings_environment() -> Iterator[None]:
    names = {name for name in os.environ if name.casefold() in _KNOWN_SETTINGS_NAMES}
    saved = {name: os.environ.pop(name) for name in names}
    try:
        yield
    finally:
        os.environ.update(saved)


def _settings_from_text(
    text: str,
    *,
    paths: ControlPaths | None = None,
) -> tuple[Settings, dict[str, str]]:
    try:
        with _without_settings_environment():
            values = _dotenv_text_values(text)
            kwargs = {name: value for name, value in values.items() if name in _KNOWN_SETTINGS_NAMES}
            # The packaged host owns its bundled frontend. Older configs may
            # omit APP_FRONTEND_DIST or still point at a previous install A;
            # use the already validated host context for every effective
            # Settings object without mutating the parsed dotenv values.
            if paths is not None and paths.packaged_root is not None:
                kwargs["app_frontend_dist"] = paths.frontend_dist
            settings = Settings(_env_file=None, **kwargs)
    except Exception as exc:
        if isinstance(exc, DesktopConfigurationError):
            raise
        raise DesktopConfigurationError("config_invalid") from exc
    return settings, values


def _read_config(paths: ControlPaths) -> tuple[bytes, str, Settings, dict[str, str]]:
    if not _is_regular_file(paths.config_path):
        raise DesktopConfigurationError("config_not_found")
    raw = _read_regular_file(paths.config_path, limit=MAX_CONFIG_BYTES, too_large_code="config_too_large")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise DesktopConfigurationError("config_invalid") from exc
    settings, values = _settings_from_text(text, paths=paths)
    return raw, text, settings, values


def _validate_dotenv_value(value: str, *, field: str, maximum: int, secret: bool = False) -> str:
    if not isinstance(value, str):
        raise DesktopConfigurationError("invalid_field", field)
    if len(value) > maximum or any(char in value for char in ("\0", "\r", "\n")):
        raise DesktopConfigurationError("invalid_field", field)
    if "${" in value:
        raise DesktopConfigurationError("invalid_field", field)
    if not secret and value != value.strip():
        raise DesktopConfigurationError("invalid_field", field)
    if secret and value and not value.strip():
        raise DesktopConfigurationError("invalid_field", field)
    return value


def _validate_url(value: str, field: str, maximum: int) -> str:
    value = _validate_dotenv_value(value, field=field, maximum=maximum)
    if not value:
        return value
    if any(char.isspace() for char in value) or "\\" in value or "?" in value or "#" in value:
        raise DesktopConfigurationError("invalid_url", field)
    try:
        parsed = urlsplit(value)
        _ = parsed.port
    except ValueError as exc:
        raise DesktopConfigurationError("invalid_url", field) from exc
    if (
        parsed.scheme.casefold() not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.netloc.endswith(":")
    ):
        raise DesktopConfigurationError("invalid_url", field)
    return value


def _normalize_values(raw: Any) -> dict[str, str | int]:
    if not isinstance(raw, dict):
        raise DesktopConfigurationError("invalid_request")
    normalized: dict[str, str | int] = {}
    for field, value in raw.items():
        if field not in EDITABLE_FIELDS:
            raise DesktopConfigurationError("unknown_field")
        if field == EDITABLE_PORT_FIELD:
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
                raise DesktopConfigurationError("invalid_field", field)
            normalized[field] = value
            continue
        env_name, maximum, kind = EDITABLE_TEXT_FIELDS[field]
        del env_name
        if not isinstance(value, str):
            raise DesktopConfigurationError("invalid_field", field)
        normalized[field] = _validate_url(value, field, maximum) if kind == "url" else _validate_dotenv_value(
            value, field=field, maximum=maximum
        )
    return normalized


def _normalize_secret_actions(raw: Any) -> dict[str, tuple[str, str | None]]:
    if not isinstance(raw, dict):
        raise DesktopConfigurationError("invalid_request")
    actions: dict[str, tuple[str, str | None]] = {}
    for field, description in raw.items():
        if field not in SECRET_FIELDS:
            raise DesktopConfigurationError("unknown_field")
        if not isinstance(description, dict):
            raise DesktopConfigurationError("invalid_field", field)
        action = description.get("action")
        if not isinstance(action, str) or action not in SECRET_ACTIONS:
            raise DesktopConfigurationError("invalid_field", field)
        if action == "set":
            if set(description) != {"action", "value"}:
                raise DesktopConfigurationError("invalid_field", field)
            value = _validate_dotenv_value(
                description.get("value"),
                field=field,
                maximum=EDITABLE_SECRET_FIELDS[field][1],
                secret=True,
            )
            if not value:
                raise DesktopConfigurationError("invalid_field", field)
            actions[field] = ("set", value)
        else:
            if set(description) != {"action"}:
                raise DesktopConfigurationError("invalid_field", field)
            actions[field] = (action, None)
    return actions


def _validate_request(payload: Any) -> tuple[str, dict[str, Any]]:
    if not isinstance(payload, dict):
        raise DesktopConfigurationError("invalid_request")
    operation = payload.get("operation")
    operation = operation if isinstance(operation, str) and operation in OPERATIONS else "unknown"
    if (
        isinstance(payload.get("protocol"), bool)
        or not isinstance(payload.get("protocol"), int)
        or payload.get("protocol") != CONTROL_PROTOCOL_VERSION
    ):
        raise DesktopConfigurationError("invalid_request")
    allowed = {
        "read": {"protocol", "operation"},
        "status": {"protocol", "operation"},
        "save": {
            "protocol", "operation", "revision", "values", "secrets", "reuse_text_service",
            "enable_screenshot_features",
        },
        "setup": {"protocol", "operation", "setup_id", "values", "secrets", "reuse_text_service"},
    }.get(operation)
    if allowed is None or set(payload) - allowed:
        raise DesktopConfigurationError("invalid_request")
    if operation in {"read", "status"}:
        return operation, payload
    if operation == "save":
        if not {"protocol", "operation", "revision", "values", "secrets"}.issubset(payload):
            raise DesktopConfigurationError("invalid_request")
        revision = payload.get("revision")
        if not isinstance(revision, str) or not _SHA256_RE.fullmatch(revision):
            raise DesktopConfigurationError("invalid_request")
    else:
        if not {"protocol", "operation"}.issubset(payload):
            raise DesktopConfigurationError("invalid_request")
        setup_id = payload.get("setup_id")
        if setup_id is not None and (not isinstance(setup_id, str) or not _UUID_HEX_RE.fullmatch(setup_id)):
            raise DesktopConfigurationError("invalid_request")
    if "values" in payload:
        _normalize_values(payload["values"])
    elif operation == "save" or payload.get("setup_id") is None:
        raise DesktopConfigurationError("invalid_request")
    if "secrets" in payload:
        _normalize_secret_actions(payload["secrets"])
    elif operation == "save" or payload.get("setup_id") is None:
        raise DesktopConfigurationError("invalid_request")
    reuse = payload.get("reuse_text_service", False)
    if not isinstance(reuse, bool):
        raise DesktopConfigurationError("invalid_request")
    enable_screenshot_features = payload.get("enable_screenshot_features", False)
    if not isinstance(enable_screenshot_features, bool):
        raise DesktopConfigurationError("invalid_request")
    return operation, payload


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def decode_control_request(raw: bytes) -> dict[str, Any]:
    if len(raw) > MAX_CONTROL_REQUEST_BYTES:
        raise DesktopConfigurationError("request_too_large")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise DesktopConfigurationError("invalid_utf8") from exc
    try:
        value = json.loads(
            text,
            object_pairs_hook=_unique_json_object,
            parse_constant=lambda _constant: (_ for _ in ()).throw(ValueError("invalid JSON number")),
        )
    except Exception as exc:
        raise DesktopConfigurationError("invalid_json") from exc
    return value


def _read_request_stream(stream: BinaryIO) -> dict[str, Any]:
    try:
        raw = stream.read(MAX_CONTROL_REQUEST_BYTES + 1)
    except (OSError, ValueError) as exc:
        raise DesktopConfigurationError("invalid_request") from exc
    if not isinstance(raw, bytes):
        raise DesktopConfigurationError("invalid_request")
    return decode_control_request(raw)


def _inline_comment_index(value: str) -> int | None:
    quote: str | None = None
    escaped = False
    for index, char in enumerate(value):
        if escaped:
            escaped = False
            continue
        if char == "\\" and quote != "'":
            escaped = True
            continue
        if quote:
            if char == quote:
                quote = None
            continue
        if char in {"'", '"'}:
            quote = char
            continue
        if char == "#" and index > 0 and value[index - 1].isspace():
            return index
    return None


def _quote_dotenv(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _line_ending(raw: str) -> tuple[str, str]:
    if raw.endswith("\r\n"):
        return raw[:-2], "\r\n"
    if raw.endswith("\n"):
        return raw[:-1], "\n"
    if raw.endswith("\r"):
        return raw[:-1], "\r"
    return raw, ""


def _replace_assignment(original: str, key: str, value: str) -> str:
    body, ending = _line_ending(original)
    if "\n" in body or "\r" in body:
        raise DesktopConfigurationError("config_multiline_value", key.casefold())
    match = _ASSIGNMENT_RE.match(body)
    if match is None:
        # A dotenv key without '=' is equivalent to unset. Replacing this one
        # managed line is safe; all unrelated raw bindings stay untouched.
        prefix = f"{key}="
        comment = ""
    else:
        prefix = match.group("prefix")
        old_value = body[match.end():]
        comment_index = _inline_comment_index(old_value)
        if comment_index is None:
            comment = ""
        else:
            before_comment = old_value[:comment_index]
            whitespace = before_comment[len(before_comment.rstrip()):]
            comment = whitespace + old_value[comment_index:]
    return prefix + _quote_dotenv(value) + comment + ending


def _predominant_newline(text: str) -> str:
    if "\r\n" in text:
        return "\r\n"
    if "\n" in text:
        return "\n"
    if "\r" in text:
        return "\r"
    return "\n"


def _patch_dotenv(raw: bytes, updates: Mapping[str, str]) -> bytes:
    if len(raw) > MAX_CONFIG_BYTES:
        raise DesktopConfigurationError("config_too_large")
    bom = raw.startswith(b"\xef\xbb\xbf")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise DesktopConfigurationError("config_invalid") from exc
    newline = _predominant_newline(text)
    parts: list[str] = []
    seen_known: set[str] = set()
    seen_managed: set[str] = set()
    try:
        for binding in parse_stream(io.StringIO(text)):
            original = binding.original.string
            key = binding.key
            if key is not None:
                canonical = key.casefold()
                if canonical in _KNOWN_SETTINGS_NAMES:
                    if canonical in seen_known:
                        raise DesktopConfigurationError("config_duplicate_key")
                    seen_known.add(canonical)
                    if binding.error:
                        raise DesktopConfigurationError("config_invalid")
                    if isinstance(binding.value, str) and ("\r" in binding.value or "\n" in binding.value):
                        raise DesktopConfigurationError("config_multiline_value")
                requested = updates.get(canonical)
                if requested is not None:
                    if canonical in seen_managed:
                        raise DesktopConfigurationError("config_duplicate_key")
                    seen_managed.add(canonical)
                    current = "" if binding.value is None else binding.value
                    if current != requested:
                        original = _replace_assignment(original, key, requested)
            parts.append(original)
    except DesktopConfigurationError:
        raise
    except Exception as exc:
        raise DesktopConfigurationError("config_invalid") from exc
    missing = [(key, value) for key, value in updates.items() if key not in seen_managed]
    if missing:
        current_text = "".join(parts)
        if current_text and not current_text.endswith(("\n", "\r")):
            parts.append(newline)
        for key, value in missing:
            parts.append(f"{key.upper()}={_quote_dotenv(value)}{newline}")
    encoded = "".join(parts).encode("utf-8")
    return (b"\xef\xbb\xbf" if bom else b"") + encoded


def _env_updates(values: Mapping[str, str | int], secrets: Mapping[str, tuple[str, str | None]]) -> dict[str, str]:
    updates: dict[str, str] = {}
    for field, value in values.items():
        if field == EDITABLE_PORT_FIELD:
            updates["port"] = str(value)
        else:
            env_name = EDITABLE_TEXT_FIELDS[field][0].casefold()
            updates[env_name] = str(value)
    for field, (action, value) in secrets.items():
        if action == "set":
            updates[EDITABLE_SECRET_FIELDS[field][0].casefold()] = value or ""
        elif action == "clear":
            updates[EDITABLE_SECRET_FIELDS[field][0].casefold()] = ""
    return updates


def _apply_reuse_text_service(
    values: dict[str, str | int],
    secret_actions: dict[str, tuple[str, str | None]],
    current_settings: Settings | None,
    *,
    selected: bool,
) -> tuple[dict[str, str | int], dict[str, tuple[str, str | None]]]:
    if not selected:
        return values, secret_actions
    if current_settings is None:
        raise DesktopConfigurationError("invalid_config")
    key = current_settings.llm_api_key or current_settings.openai_api_key
    base_url = current_settings.llm_base_url or current_settings.openai_base_url
    model_id = current_settings.llm_model_id or current_settings.openai_model
    if not (key and base_url and model_id):
        raise DesktopConfigurationError("reuse_text_service_unavailable")
    values = dict(values)
    values["extraction_base_url"] = base_url
    values["extraction_model_id"] = model_id
    secret_actions = dict(secret_actions)
    secret_actions["extraction_api_key"] = ("set", key)
    return values, secret_actions


def _settings_fingerprint(settings: Settings, *, allow_screenshot_feature_flags: bool = False) -> dict[str, Any]:
    allowed = {"port", *[EDITABLE_TEXT_FIELDS[name][0].casefold() for name in EDITABLE_TEXT_FIELDS]}
    allowed.update(EDITABLE_SECRET_FIELDS[name][0].casefold() for name in EDITABLE_SECRET_FIELDS)
    if allow_screenshot_feature_flags:
        allowed.update(SCREENSHOT_FEATURE_ENABLE_UPDATES)
    fingerprint: dict[str, Any] = {}
    for name in Settings.model_fields:
        if name.casefold() in allowed:
            continue
        value = getattr(settings, name)
        fingerprint[name] = str(value) if isinstance(value, Path) else value
    return fingerprint


def _validate_settings(settings: Settings) -> None:
    if not valid_access_password(settings.app_access_password):
        raise DesktopConfigurationError("required_credential", "app_access_password")
    for field, value, maximum in (
        ("llm_base_url", settings.llm_base_url, 2048),
        ("extraction_base_url", settings.extraction_base_url, 2048),
        ("ocr_base_url", settings.ocr_base_url, 2048),
        ("openai_base_url", settings.openai_base_url, 2048),
    ):
        _validate_url(value, field, maximum)
    for field, value in (
        ("llm_model_id", settings.llm_model_id),
        ("extraction_model_id", settings.extraction_model_id),
        ("ocr_model_id", settings.ocr_model_id),
        ("ocr_fallback_model_id", settings.ocr_fallback_model_id),
        ("openai_model", settings.openai_model),
    ):
        _validate_dotenv_value(value, field=field, maximum=256)
    for field, (attribute, maximum) in {
        "llm_api_key": ("llm_api_key", 4096),
        "extraction_api_key": ("extraction_api_key", 4096),
        "ocr_api_key": ("ocr_api_key", 4096),
        "amap_api_key": ("amap_api_key", 4096),
        "amap_web_js_key": ("amap_web_js_key", 4096),
        "amap_security_js_code": ("amap_security_js_code", 4096),
        "app_access_password": ("app_access_password", 1024),
        "openai_api_key": ("openai_api_key", 4096),
    }.items():
        _validate_dotenv_value(getattr(settings, attribute), field=field, maximum=maximum, secret=True)
    try:
        settings.validate_runtime()
    except Exception as exc:
        raise DesktopConfigurationError("invalid_config") from exc


def _settings_from_updates(
    *,
    original_text: str,
    original_raw: bytes | None = None,
    values: Mapping[str, str | int],
    secrets: Mapping[str, tuple[str, str | None]],
    reuse_text_service: bool,
    enable_screenshot_features: bool = False,
    initial: bool = False,
    paths: ControlPaths | None = None,
) -> tuple[bytes, Settings]:
    current_settings: Settings | None = None
    if not initial:
        current_settings, _current_values = _settings_from_text(original_text, paths=paths)
    normalized_values = dict(values)
    normalized_secrets = dict(secrets)
    if initial:
        if paths is None:
            raise DesktopConfigurationError("setup_not_allowed")
        generated = _new_profile_values(
            paths,
            normalized_values,
            normalized_secrets,
            reuse_text_service=reuse_text_service,
        )
        candidate_bytes = _serialize_env(generated)
        candidate_text = candidate_bytes.decode("utf-8")
    else:
        raw = original_raw if original_raw is not None else original_text.encode("utf-8")
        updates = _env_updates(normalized_values, normalized_secrets)
        if enable_screenshot_features:
            updates.update(SCREENSHOT_FEATURE_ENABLE_UPDATES)
        candidate_bytes = _patch_dotenv(raw, updates)
        if reuse_text_service:
            interim_settings, _interim_values = _settings_from_text(
                candidate_bytes.decode("utf-8-sig"), paths=paths,
            )
            normalized_values, normalized_secrets = _apply_reuse_text_service(
                normalized_values,
                normalized_secrets,
                interim_settings,
                selected=True,
            )
            reuse_updates = _env_updates(
                {
                    "extraction_base_url": normalized_values["extraction_base_url"],
                    "extraction_model_id": normalized_values["extraction_model_id"],
                },
                {"extraction_api_key": normalized_secrets["extraction_api_key"]},
            )
            updates.update(reuse_updates)
            candidate_bytes = _patch_dotenv(raw, updates)
        candidate_text = candidate_bytes.decode("utf-8-sig")
    candidate_settings, candidate_values = _settings_from_text(candidate_text, paths=paths)
    _validate_settings(candidate_settings)
    if current_settings is not None:
        if _settings_fingerprint(
            current_settings,
            allow_screenshot_feature_flags=enable_screenshot_features,
        ) != _settings_fingerprint(
            candidate_settings,
            allow_screenshot_feature_flags=enable_screenshot_features,
        ):
            raise DesktopConfigurationError("protected_setting_changed")
    if initial:
        _validate_new_profile(candidate_settings)
    return candidate_bytes, candidate_settings


def _serialize_env(values: Mapping[str, str]) -> bytes:
    lines = [f"{key}={_quote_dotenv(value)}" for key, value in values.items()]
    return ("\n".join(lines) + "\n").encode("utf-8")


def _new_profile_values(
    paths: ControlPaths,
    values: Mapping[str, str | int],
    secrets: Mapping[str, tuple[str, str | None]],
    *,
    reuse_text_service: bool = False,
) -> dict[str, str]:
    normalized = dict(values)
    required_text = {"llm_base_url", "llm_model_id"}
    if not required_text.issubset(normalized) or any(not normalized.get(name) for name in required_text):
        raise DesktopConfigurationError("required_credential", "llm_base_url")
    if EDITABLE_PORT_FIELD not in normalized:
        normalized[EDITABLE_PORT_FIELD] = 8000
    secret_values = {
        field: value
        for field, (action, value) in secrets.items()
        if action == "set" and value is not None
    }
    for field in SETUP_ONLY_REQUIRED_SECRETS:
        if not secret_values.get(field, "").strip():
            raise DesktopConfigurationError("required_credential", field)
    for field, action in secrets.items():
        if action[0] in {"clear", "keep"} and field in SETUP_ONLY_REQUIRED_SECRETS:
            raise DesktopConfigurationError("required_credential", field)

    if reuse_text_service:
        normalized["extraction_base_url"] = str(normalized["llm_base_url"])
        normalized["extraction_model_id"] = str(normalized["llm_model_id"])
        secret_values["extraction_api_key"] = secret_values["llm_api_key"]

    extraction_configured = bool(
        normalized.get("extraction_base_url")
        or normalized.get("extraction_model_id")
        or secret_values.get("extraction_api_key")
    )
    if extraction_configured and not (
        normalized.get("extraction_base_url")
        and normalized.get("extraction_model_id")
        and secret_values.get("extraction_api_key")
    ):
        raise DesktopConfigurationError("incomplete_credential_group", "extraction_api_key")
    ocr_configured = bool(
        normalized.get("ocr_base_url")
        or normalized.get("ocr_model_id")
        or secret_values.get("ocr_api_key")
        or normalized.get("ocr_fallback_model_id")
    )
    if ocr_configured and not (
        normalized.get("ocr_base_url")
        and normalized.get("ocr_model_id")
        and secret_values.get("ocr_api_key")
    ):
        raise DesktopConfigurationError("incomplete_credential_group", "ocr_api_key")
    if normalized.get("ocr_fallback_model_id") and normalized.get("ocr_fallback_model_id") == normalized.get("ocr_model_id"):
        raise DesktopConfigurationError("invalid_field", "ocr_fallback_model_id")

    screenshot_features_enabled = bool(ocr_configured and extraction_configured)
    knowledge_worker_enabled = bool(extraction_configured)
    profile: dict[str, str] = {
        "APP_ENV": "production",
        "APP_ACCESS_PASSWORD": secret_values["app_access_password"],
        "APP_DATA_DIR": str(paths.default_data_dir),
        "APP_FRONTEND_DIST": str(paths.frontend_dist),
        "HOST": "0.0.0.0",
        "PORT": str(normalized["port"]),
        "APP_ENABLE_DOCS": "false",
        "APP_COOKIE_SECURE": "false",
        "MOBILE_ENABLED": "true",
        # Planning, audits, restaurant options, readiness, and ticket checks
        # share this worker even when OCR/extraction are not configured.
        "JOB_WORKER_ENABLED": "true",
        "KNOWLEDGE_WORKER_ENABLED": "true" if knowledge_worker_enabled else "false",
        "KNOWLEDGE_ENABLE_IMAGE_UPLOAD": "true" if screenshot_features_enabled else "false",
        "AUDIT_ENABLED": "true",
        "READINESS_ENABLED": "true",
        "RESTAURANT_ENABLED": "true",
        "TICKET_ENABLED": "true",
        "HOTEL_ENABLED": "true" if screenshot_features_enabled else "false",
        "HOTEL_ENABLE_IMAGE_UPLOAD": "true" if screenshot_features_enabled else "false",
        "HOTEL_LIST_ENABLED": "true" if screenshot_features_enabled else "false",
        "HOTEL_THIN_FLOW_ENABLED": "true" if screenshot_features_enabled else "false",
        "LLM_BASE_URL": str(normalized["llm_base_url"]),
        "LLM_MODEL_ID": str(normalized["llm_model_id"]),
        "LLM_API_KEY": secret_values["llm_api_key"],
        "AMAP_API_KEY": secret_values["amap_api_key"],
    }
    for field, (env_name, _maximum, _kind) in EDITABLE_TEXT_FIELDS.items():
        if field in normalized and field not in {"llm_base_url", "llm_model_id"}:
            profile[env_name] = str(normalized[field])
    for field, value in secret_values.items():
        if field in {"llm_api_key", "amap_api_key", "app_access_password"}:
            continue
        profile[EDITABLE_SECRET_FIELDS[field][0]] = value
    if extraction_configured and "extraction_api_key" in secret_values:
        profile["EXTRACTION_BASE_URL"] = str(normalized["extraction_base_url"])
        profile["EXTRACTION_MODEL_ID"] = str(normalized["extraction_model_id"])
        profile["EXTRACTION_API_KEY"] = secret_values["extraction_api_key"]
    if "ocr_api_key" in secret_values:
        profile["OCR_API_KEY"] = secret_values["ocr_api_key"]
    return profile


def _validate_new_profile(
    settings: Settings,
) -> None:
    if settings.app_env != "production" or not settings.mobile_enabled:
        raise DesktopConfigurationError("invalid_config")
    if not (settings.llm_api_key or settings.openai_api_key):
        raise DesktopConfigurationError("required_credential", "llm_api_key")
    if not settings.amap_api_key:
        raise DesktopConfigurationError("required_credential", "amap_api_key")
    if not settings.app_data_dir.is_absolute() or not settings.app_frontend_dist.is_absolute():
        raise DesktopConfigurationError("invalid_config")
    extraction_configured = bool(settings.extraction_api_key or settings.extraction_base_url or settings.extraction_model_id)
    if extraction_configured and not (
        settings.extraction_api_key and settings.extraction_base_url and settings.extraction_model_id
    ):
        raise DesktopConfigurationError("incomplete_credential_group", "extraction_api_key")
    if settings.knowledge_enable_image_upload and not (
        settings.ocr_api_key and settings.ocr_base_url and settings.ocr_model_id and extraction_configured
    ):
        raise DesktopConfigurationError("invalid_config")


def _contains_relevant_profile_files(paths: ControlPaths) -> bool:
    if _is_regular_file(paths.config_path):
        return True
    if _is_directory(paths.default_data_dir):
        return True
    if _is_regular_file(paths.default_config_path):
        return True
    return _has_entries(paths.config_dir)


def _record_known_profile(paths: ControlPaths) -> dict[str, Any]:
    marker = _marker_payload(
        status="known",
        config_target_id=_config_target_id(paths.config_path),
        profile_id=uuid.uuid4().hex,
    )
    _create_marker(paths, marker)
    return marker


def _load_or_record_marker(paths: ControlPaths, *, record_existing: bool) -> dict[str, Any] | None:
    marker = _read_marker(paths)
    if marker is not None:
        if marker["config_target_id"] != _config_target_id(paths.config_path):
            raise DesktopConfigurationError("profile_target_mismatch")
        return marker
    if record_existing and _contains_relevant_profile_files(paths):
        try:
            return _record_known_profile(paths)
        except DesktopConfigurationError as exc:
            if exc.code == "profile_marker_conflict":
                marker = _read_marker(paths)
                if marker is not None and marker["config_target_id"] == _config_target_id(paths.config_path):
                    return marker
            raise
    return None


def _explicit_absolute_data_dir(values: Mapping[str, str], settings: Settings) -> Path | None:
    raw = values.get("app_data_dir")
    if raw is None:
        return _canonical_absolute(settings.app_data_dir, code="unsafe_path", must_exist=False)
    if not isinstance(raw, str) or not raw:
        return None
    candidate = Path(raw)
    if not candidate.is_absolute():
        # Source Settings historically resolves relative APP_DATA_DIR values
        # against BACKEND_DIR. Mirror that exact target for a read-only
        # preflight; packaged profiles are separately required to be absolute.
        candidate = BACKEND_DIR / candidate
    resolved = _canonical_absolute(candidate, code="unsafe_path", must_exist=False)
    if settings.app_data_dir.resolve() != resolved:
        raise DesktopConfigurationError("unsafe_path")
    return resolved


def _database_exists(data_dir: Path) -> bool:
    _assert_no_reparse_components(data_dir)
    if not _is_directory(data_dir):
        return False
    database_path = data_dir / DATABASE_FILE_NAME
    return _is_regular_file(database_path)


def _profile_state(paths: ControlPaths, *, record_existing: bool) -> tuple[str, dict[str, Any] | None, bytes | None, Settings | None, dict[str, str] | None, bool]:
    _validate_context_targets(paths)
    marker = _load_or_record_marker(paths, record_existing=record_existing)
    config_exists = _is_regular_file(paths.config_path)
    default_data_exists = _is_directory(paths.default_data_dir)
    default_target = _same_path(paths.config_path, paths.default_config_path)
    if marker is not None and marker["status"] in {"initializing", "prepared"}:
        return "setup_incomplete", marker, None, None, None, False
    if not config_exists:
        if marker is not None:
            return "profile_incomplete", marker, None, None, None, False
        if default_data_exists or _has_entries(paths.config_dir):
            return "existing_incomplete", None, None, None, None, False
        if default_target:
            return "fresh", None, None, None, None, True
        return "setup_unavailable", None, None, None, None, False
    raw, text, settings, values = _read_config(paths)
    data_dir = _explicit_absolute_data_dir(values, settings)
    if paths.packaged_root is not None:
        configured_data_dir = values.get("app_data_dir")
        if (
            data_dir is None
            or not isinstance(configured_data_dir, str)
            or not Path(configured_data_dir).is_absolute()
            or _is_within(paths.packaged_root, data_dir)
        ):
            raise DesktopConfigurationError("invalid_config")
        if not _same_path(settings.app_frontend_dist.resolve(), paths.frontend_dist):
            raise DesktopConfigurationError("invalid_config")
    db_exists = _database_exists(data_dir) if data_dir is not None else False
    state = "ready" if db_exists else "profile_incomplete"
    return state, marker, raw, settings, values, False


def _secret_presence(settings: Settings) -> dict[str, bool]:
    return {
        "llm_api_key": bool(settings.llm_api_key),
        "extraction_api_key": bool(settings.extraction_api_key),
        "ocr_api_key": bool(settings.ocr_api_key),
        "amap_api_key": bool(settings.amap_api_key),
        "amap_web_js_key": bool(settings.amap_web_js_key),
        "amap_security_js_code": bool(settings.amap_security_js_code),
        "app_access_password": valid_access_password(settings.app_access_password),
        "legacy_openai_api_key": bool(settings.openai_api_key),
        "llm_effective_api_key": bool(settings.llm_api_key or settings.openai_api_key),
    }


def _llm_effective_sources(settings: Settings) -> dict[str, str]:
    return {
        "api_key": "llm" if settings.llm_api_key else "openai" if settings.openai_api_key else "missing",
        "base_url": "llm" if settings.llm_base_url else "openai",
        "model_id": "llm" if settings.llm_model_id else "openai",
    }


def _safe_settings_view(settings: Settings) -> dict[str, Any]:
    urls = {
        name: getattr(settings, field)
        for name, field in (
            ("llm_base_url", "llm_base_url"),
            ("extraction_base_url", "extraction_base_url"),
            ("ocr_base_url", "ocr_base_url"),
        )
    }
    http_fields = [name for name, value in urls.items() if isinstance(value, str) and value.casefold().startswith("http://")]
    return {
        "values": {
            "port": settings.port,
            "llm_base_url": settings.llm_base_url,
            "llm_model_id": settings.llm_model_id,
            "extraction_base_url": settings.extraction_base_url,
            "extraction_model_id": settings.extraction_model_id,
            "ocr_base_url": settings.ocr_base_url,
            "ocr_model_id": settings.ocr_model_id,
            "ocr_fallback_model_id": settings.ocr_fallback_model_id,
            "legacy_openai_base_url": settings.openai_base_url,
            "legacy_openai_model": settings.openai_model,
            "effective_llm_base_url": settings.llm_base_url or settings.openai_base_url,
            "effective_llm_model_id": settings.llm_model_id or settings.openai_model,
        },
        "secret_present": _secret_presence(settings),
        "effective_sources": _llm_effective_sources(settings),
        "capabilities": {
            "mobile_enabled": settings.mobile_enabled,
            "knowledge_worker_enabled": settings.knowledge_worker_enabled,
            "knowledge_image_upload_enabled": settings.knowledge_enable_image_upload,
            "hotel_enabled": settings.hotel_enabled,
            "hotel_image_upload_enabled": settings.hotel_enable_image_upload,
            "hotel_list_enabled": settings.hotel_list_enabled,
            "hotel_thin_flow_enabled": settings.hotel_thin_flow_enabled,
        },
        "http_url_fields": http_fields,
    }


def _validate_read_urls(settings: Settings) -> None:
    for field, value in (
        ("llm_base_url", settings.llm_base_url),
        ("extraction_base_url", settings.extraction_base_url),
        ("ocr_base_url", settings.ocr_base_url),
        ("legacy_openai_base_url", settings.openai_base_url),
    ):
        _validate_url(value, field, 2048)


def _profile_status_payload(paths: ControlPaths, operation: str) -> dict[str, Any]:
    state, marker, raw, settings, _values, setup_available = _profile_state(paths, record_existing=True)
    result: dict[str, Any] = {
        "protocol": CONTROL_PROTOCOL_VERSION,
        "type": "desktop_configuration_result",
        "ok": True,
        "operation": operation,
        "state": state,
        "setup_available": setup_available,
        "setup_id": marker.get("setup_id") if marker and marker["status"] in {"initializing", "prepared"} else None,
    }
    if operation == "read" and settings is not None and raw is not None:
        result["revision"] = _sha256(raw)
        try:
            _validate_read_urls(settings)
        except DesktopConfigurationError as exc:
            result.update({"ok": False, "code": exc.code})
            if exc.field:
                result["field"] = exc.field
            return result
        result["configuration"] = _safe_settings_view(settings)
    return result


def _ensure_configuration_target(paths: ControlPaths) -> None:
    _validate_context_targets(paths)
    if not _is_regular_file(paths.config_path):
        raise DesktopConfigurationError("config_not_found")


def _save_configuration(paths: ControlPaths, request: Mapping[str, Any]) -> dict[str, Any]:
    _ensure_configuration_target(paths)
    marker = _load_or_record_marker(paths, record_existing=True)
    if marker is not None and marker["status"] in {"initializing", "prepared"}:
        raise DesktopConfigurationError("setup_incomplete")
    if marker is not None and marker["config_target_id"] != _config_target_id(paths.config_path):
        raise DesktopConfigurationError("profile_target_mismatch")
    raw, text, current_settings, _current_values = _read_config(paths)
    if _sha256(raw) != request["revision"]:
        raise DesktopConfigurationError("revision_conflict")
    values = _normalize_values(request["values"])
    secrets = _normalize_secret_actions(request["secrets"])
    reuse = request.get("reuse_text_service", False)
    candidate, candidate_settings = _settings_from_updates(
        original_text=text,
        original_raw=raw,
        values=values,
        secrets=secrets,
        reuse_text_service=reuse,
        enable_screenshot_features=request.get("enable_screenshot_features", False),
        paths=paths,
    )
    changed = candidate != raw
    if changed:
        # Re-check the caller's revision immediately before replacement. The
        # profile lock serializes desktop writers; this catches outside edits.
        latest = _read_regular_file(paths.config_path, limit=MAX_CONFIG_BYTES, too_large_code="config_too_large")
        if _sha256(latest) != request["revision"]:
            raise DesktopConfigurationError("revision_conflict")
        _atomic_write(paths.config_path, candidate)
        raw = candidate
    state, _marker, _readback, _settings, _values, _setup_available = _profile_state(paths, record_existing=True)
    return {
        "protocol": CONTROL_PROTOCOL_VERSION,
        "type": "desktop_configuration_result",
        "ok": True,
        "operation": "save",
        "state": state,
        "revision": _sha256(raw),
        "changed": changed,
        "configuration": _safe_settings_view(candidate_settings),
        "apply_state": "next_start",
    }


def _setup_data_stage(paths: ControlPaths, marker: dict[str, Any]) -> str:
    setup_id = marker["setup_id"]
    stage_dir = paths.user_data_dir / f".trip-planner-data-{setup_id}"
    final_dir = paths.default_data_dir
    _assert_no_reparse_components(stage_dir)
    _assert_no_reparse_components(final_dir)
    if _is_directory(final_dir):
        if marker.get("server_id") is None:
            raise DesktopConfigurationError("setup_target_conflict")
        server_id = _validate_empty_database(final_dir, require_empty=True)
        if server_id != marker["server_id"]:
            raise DesktopConfigurationError("setup_target_conflict")
        return server_id
    if _lstat_or_none(final_dir) is not None:
        raise DesktopConfigurationError("setup_target_conflict")
    if _lstat_or_none(stage_dir) is None:
        stage_dir.mkdir()
    elif not _is_directory(stage_dir):
        raise DesktopConfigurationError("setup_incomplete")
    _assert_no_reparse_components(stage_dir)
    allowed_files = {DATABASE_FILE_NAME, f"{DATABASE_FILE_NAME}-wal", f"{DATABASE_FILE_NAME}-shm"}
    try:
        entries = list(stage_dir.iterdir())
    except OSError as exc:
        raise DesktopConfigurationError("setup_incomplete") from exc
    if any(entry.name not in allowed_files for entry in entries):
        raise DesktopConfigurationError("setup_incomplete")
    db_path = stage_dir / DATABASE_FILE_NAME
    if _lstat_or_none(db_path) is None:
        if any(entry.name != DATABASE_FILE_NAME for entry in entries):
            raise DesktopConfigurationError("setup_incomplete")
        try:
            database = Database(stage_dir)
            database.initialize()
            ServerIdentityRepository(database).get_or_create()
        except Exception as exc:
            raise DesktopConfigurationError("database_initialize_failed") from exc
    else:
        _require_regular_file(db_path, "setup_incomplete")
        try:
            database = Database(stage_dir)
            database.initialize()
            ServerIdentityRepository(database).get_or_create()
        except Exception as exc:
            raise DesktopConfigurationError("database_initialize_failed") from exc
    server_id = _validate_empty_database(stage_dir, require_empty=True)
    expected_server_id = marker.get("server_id")
    if expected_server_id is not None and expected_server_id != server_id:
        raise DesktopConfigurationError("setup_target_conflict")
    return server_id


def _validate_empty_database(data_dir: Path, *, require_empty: bool) -> str:
    db_path = data_dir / DATABASE_FILE_NAME
    _require_regular_file(db_path, "database_missing")
    try:
        uri = db_path.as_uri() + "?mode=ro"
        import sqlite3

        from contextlib import closing

        with closing(sqlite3.connect(uri, uri=True)) as connection:
            integrity = connection.execute("PRAGMA integrity_check").fetchone()
            if not integrity or integrity[0] != "ok":
                raise DesktopConfigurationError("database_validation_failed")
            if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise DesktopConfigurationError("database_validation_failed")
            row = connection.execute("SELECT server_id FROM server_identity WHERE id=1").fetchone()
            if row is None:
                raise DesktopConfigurationError("database_validation_failed")
            server_id = str(row[0])
            if str(uuid.UUID(server_id)) != server_id:
                raise DesktopConfigurationError("database_validation_failed")
            if require_empty:
                tables = [
                    str(item[1])
                    for item in connection.execute("PRAGMA table_list")
                    if item[2] == "table" and not str(item[1]).startswith("sqlite_")
                    and item[1] not in {"schema_migrations", "server_identity"}
                ]
                for table in tables:
                    escaped = '"' + table.replace('"', '""') + '"'
                    if connection.execute(f"SELECT COUNT(*) FROM {escaped}").fetchone()[0] != 0:
                        raise DesktopConfigurationError("database_validation_failed")
    except DesktopConfigurationError:
        raise
    except Exception as exc:
        raise DesktopConfigurationError("database_validation_failed") from exc
    return server_id


def _validate_initial_paths(paths: ControlPaths) -> None:
    if not _same_path(paths.config_path, paths.default_config_path):
        raise DesktopConfigurationError("setup_not_allowed")
    if paths.packaged_root is not None and _is_within(paths.packaged_root, paths.default_data_dir):
        raise DesktopConfigurationError("unsafe_path")
    if _is_regular_file(paths.config_path) or _is_directory(paths.default_data_dir):
        raise DesktopConfigurationError("profile_exists")
    if _lstat_or_none(paths.config_path) is not None or _lstat_or_none(paths.default_data_dir) is not None:
        raise DesktopConfigurationError("profile_exists")
    if _has_entries(paths.config_dir):
        raise DesktopConfigurationError("profile_exists")


def _setup_configuration(paths: ControlPaths, request: Mapping[str, Any]) -> dict[str, Any]:
    _validate_context_targets(paths)
    marker = _read_marker(paths)
    if marker is None:
        _validate_initial_paths(paths)
        if request.get("setup_id") is not None:
            raise DesktopConfigurationError("setup_id_mismatch")
        values = _normalize_values(request.get("values", {}))
        secrets = _normalize_secret_actions(request.get("secrets", {}))
        reuse = request.get("reuse_text_service", False)
        if not SETUP_REQUIRED_TEXT_FIELDS.issubset(values):
            raise DesktopConfigurationError("required_credential", "llm_base_url")
        if not all(secrets.get(field, ("", None))[0] == "set" for field in SETUP_ONLY_REQUIRED_SECRETS):
            missing = next(
                field for field in SETUP_ONLY_REQUIRED_SECRETS
                if secrets.get(field, ("", None))[0] != "set"
            )
            raise DesktopConfigurationError("required_credential", missing)
        _ensure_directory(paths.config_dir)
        generated, _settings = _settings_from_updates(
            original_text="",
            values=values,
            secrets=secrets,
            reuse_text_service=reuse,
            initial=True,
            paths=paths,
        )
        marker = _marker_payload(
            status="initializing",
            config_target_id=_config_target_id(paths.config_path),
            profile_id=uuid.uuid4().hex,
            setup_id=uuid.uuid4().hex,
        )
        _create_marker(paths, marker)
        # The config staging file is the durable source for retries. Once it
        # exists, later requests can only resume this exact setup id.
        config_stage = paths.config_dir / f".desktop-setup-{marker['setup_id']}.env"
        _write_new_file(config_stage, generated)
    else:
        if marker["status"] in {"known", "complete"}:
            raise DesktopConfigurationError("profile_exists")
        supplied_setup_id = request.get("setup_id")
        if supplied_setup_id != marker["setup_id"]:
            raise DesktopConfigurationError("setup_id_mismatch")
        config_stage = paths.config_dir / f".desktop-setup-{marker['setup_id']}.env"
        config_exists = _is_regular_file(paths.config_path)
        stage_exists = _is_regular_file(config_stage)
        if not stage_exists and not config_exists:
            if marker.get("config_sha256") is not None:
                raise DesktopConfigurationError("setup_incomplete")
            values = _normalize_values(request.get("values", {}))
            secrets = _normalize_secret_actions(request.get("secrets", {}))
            reuse = request.get("reuse_text_service", False)
            if not SETUP_REQUIRED_TEXT_FIELDS.issubset(values):
                raise DesktopConfigurationError("required_credential", "llm_base_url")
            if not all(secrets.get(field, ("", None))[0] == "set" for field in SETUP_ONLY_REQUIRED_SECRETS):
                missing = next(
                    field for field in SETUP_ONLY_REQUIRED_SECRETS
                    if secrets.get(field, ("", None))[0] != "set"
                )
                raise DesktopConfigurationError("required_credential", missing)
            generated, _settings = _settings_from_updates(
                original_text="",
                values=values,
                secrets=secrets,
                reuse_text_service=reuse,
                initial=True,
                paths=paths,
            )
            _write_new_file(config_stage, generated)

    if _lstat_or_none(paths.config_path) is not None:
        _require_regular_file(paths.config_path, "setup_target_conflict")
    if _is_regular_file(config_stage):
        staged_config = _read_regular_file(config_stage, limit=MAX_CONFIG_BYTES, too_large_code="config_too_large")
    elif _is_regular_file(paths.config_path) and marker.get("config_sha256") is not None:
        staged_config = _read_regular_file(paths.config_path, limit=MAX_CONFIG_BYTES, too_large_code="config_too_large")
    else:
        raise DesktopConfigurationError("setup_incomplete")
    try:
        config_text = staged_config.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise DesktopConfigurationError("setup_incomplete") from exc
    staged_settings, _staged_values = _settings_from_text(config_text, paths=paths)
    _validate_settings(staged_settings)
    if not _same_path(staged_settings.app_data_dir.resolve(), paths.default_data_dir):
        raise DesktopConfigurationError("setup_incomplete")
    if not _same_path(staged_settings.app_frontend_dist.resolve(), paths.frontend_dist):
        raise DesktopConfigurationError("setup_incomplete")
    _validate_new_profile(staged_settings)
    config_hash = _sha256(staged_config)
    if marker.get("config_sha256") not in {None, config_hash}:
        raise DesktopConfigurationError("setup_target_conflict")
    if marker.get("server_id") is not None and marker.get("config_sha256") is None:
        raise DesktopConfigurationError("profile_marker_invalid")

    server_id = _setup_data_stage(paths, marker)
    marker = _marker_payload(
        status="prepared",
        config_target_id=marker["config_target_id"],
        profile_id=marker["profile_id"],
        setup_id=marker["setup_id"],
        server_id=server_id,
        config_sha256=config_hash,
    )
    _update_marker(paths, marker)

    stage_dir = paths.user_data_dir / f".trip-planner-data-{marker['setup_id']}"
    if not _is_directory(paths.default_data_dir):
        if not _is_directory(stage_dir):
            raise DesktopConfigurationError("setup_incomplete")
        if _lstat_or_none(paths.default_data_dir) is not None:
            raise DesktopConfigurationError("setup_target_conflict")
        try:
            _atomic_replace(stage_dir, paths.default_data_dir)
        except OSError as exc:
            raise DesktopConfigurationError("setup_publish_failed") from exc
    published_server_id = _validate_empty_database(paths.default_data_dir, require_empty=True)
    if published_server_id != marker["server_id"]:
        raise DesktopConfigurationError("setup_target_conflict")

    current_config = _lstat_or_none(paths.config_path)
    if current_config is not None:
        _require_regular_file(paths.config_path, "setup_target_conflict")
        existing_config = _read_regular_file(paths.config_path, limit=MAX_CONFIG_BYTES, too_large_code="config_too_large")
        if _sha256(existing_config) != marker["config_sha256"]:
            raise DesktopConfigurationError("setup_target_conflict")
    else:
        if not _is_regular_file(config_stage):
            raise DesktopConfigurationError("setup_incomplete")
        staged_config = _read_regular_file(config_stage, limit=MAX_CONFIG_BYTES, too_large_code="config_too_large")
        if _sha256(staged_config) != marker["config_sha256"]:
            raise DesktopConfigurationError("setup_target_conflict")
        try:
            _atomic_replace(config_stage, paths.config_path)
        except OSError as exc:
            raise DesktopConfigurationError("setup_publish_failed") from exc

    completed = _marker_payload(
        status="complete",
        config_target_id=marker["config_target_id"],
        profile_id=marker["profile_id"],
        setup_id=marker["setup_id"],
        server_id=marker["server_id"],
        config_sha256=marker["config_sha256"],
    )
    _update_marker(paths, completed)
    raw, _text, settings, _values = _read_config(paths)
    return {
        "protocol": CONTROL_PROTOCOL_VERSION,
        "type": "desktop_configuration_result",
        "ok": True,
        "operation": "setup",
        "state": "ready",
        "setup_available": False,
        "setup_id": completed["setup_id"],
        "revision": _sha256(raw),
        "configuration": _safe_settings_view(settings),
        "apply_state": "next_start",
    }


def _ensure_directory(path: Path) -> None:
    if _lstat_or_none(path) is None:
        try:
            path.mkdir()
        except FileExistsError:
            pass
        except OSError as exc:
            raise DesktopConfigurationError("write_failed") from exc
    _require_directory(path, "unsafe_path")


def _dispatch(paths: ControlPaths, payload: Any) -> dict[str, Any]:
    operation = "unknown"
    try:
        operation, request = _validate_request(payload)
        _validate_context_targets(paths)
        with _configuration_lock(paths.lock_path):
            if operation in {"read", "status"}:
                return _profile_status_payload(paths, operation)
            if operation == "save":
                return _save_configuration(paths, request)
            if operation == "setup":
                return _setup_configuration(paths, request)
    except DesktopConfigurationError as exc:
        result: dict[str, Any] = {
            "protocol": CONTROL_PROTOCOL_VERSION,
            "type": "desktop_configuration_result",
            "ok": False,
            "operation": operation,
            "code": exc.code,
        }
        if exc.field:
            result["field"] = exc.field
        return result
    except Exception:
        return {
            "protocol": CONTROL_PROTOCOL_VERSION,
            "type": "desktop_configuration_result",
            "ok": False,
            "operation": operation,
            "code": "internal_error",
        }
    return {
        "protocol": CONTROL_PROTOCOL_VERSION,
        "type": "desktop_configuration_result",
        "ok": False,
        "operation": operation,
        "code": "invalid_request",
    }


def run_control_command(
    *,
    config_path: str | Path,
    user_data_dir: str | Path,
    frontend_dist: str | Path,
    packaged_root: str | Path | None,
    stdin: BinaryIO,
    stdout: BinaryIO,
) -> int:
    """Read one bounded stdin request and emit exactly one safe JSON result."""
    operation = "unknown"
    try:
        paths = _make_paths(
            config_path=config_path,
            user_data_dir=user_data_dir,
            frontend_dist=frontend_dist,
            packaged_root=packaged_root,
        )
        payload = _read_request_stream(stdin)
        if isinstance(payload, dict) and isinstance(payload.get("operation"), str) and payload["operation"] in OPERATIONS:
            operation = payload["operation"]
        result = _dispatch(paths, payload)
    except DesktopConfigurationError as exc:
        result = {
            "protocol": CONTROL_PROTOCOL_VERSION,
            "type": "desktop_configuration_result",
            "ok": False,
            "operation": operation,
            "code": exc.code,
        }
        if exc.field:
            result["field"] = exc.field
    except Exception:
        result = {
            "protocol": CONTROL_PROTOCOL_VERSION,
            "type": "desktop_configuration_result",
            "ok": False,
            "operation": operation,
            "code": "internal_error",
        }
    encoded = (json.dumps(result, ensure_ascii=True, separators=(",", ":")) + "\n").encode("utf-8")
    try:
        stdout.write(encoded)
        stdout.flush()
    except Exception:
        return 1
    return 0


__all__ = [
    "CONTROL_PROTOCOL_VERSION",
    "MAX_CONTROL_REQUEST_BYTES",
    "DesktopConfigurationError",
    "decode_control_request",
    "run_control_command",
]
