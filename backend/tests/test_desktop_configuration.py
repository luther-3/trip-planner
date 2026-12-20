from __future__ import annotations

from contextlib import closing
from io import BytesIO
import json
from pathlib import Path
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import uuid

import pytest
from dotenv import dotenv_values

from desktop_entry import _parser
import app.config as app_config
import app.desktop_configuration as desktop_configuration
from app.config import Settings
from app.desktop_configuration import (
    CONTROL_PROTOCOL_VERSION,
    MAX_CONTROL_REQUEST_BYTES,
    decode_control_request,
    run_control_command,
)


def _paths(root: Path, *, config_dir: bool = True, data_dir: bool = True) -> dict[str, Path]:
    user_data = root / "用户资料"
    user_data.mkdir(parents=True, exist_ok=True)
    frontend = root / "frontend dist"
    frontend.mkdir(parents=True, exist_ok=True)
    (frontend / "index.html").write_text("<html>isolated</html>", encoding="utf-8")
    config = user_data / "config" / "desktop.env"
    if config_dir:
        config.parent.mkdir(parents=True, exist_ok=True)
    data = user_data / "data"
    if data_dir:
        data.mkdir(parents=True, exist_ok=True)
    return {
        "user_data": user_data,
        "config": config,
        "frontend": frontend,
        "data": data,
    }


def _env_line(key: str, value: str) -> str:
    return f"{key}='{value.replace(chr(92), chr(92) + chr(92)).replace(chr(39), chr(92) + chr(39))}'"


def _existing_config(
    paths: dict[str, Path], *, legacy_openai: bool = False, llm_key: bool = True, crlf: bool = False
) -> bytes:
    pairs = [
        ("APP_ENV", "production"),
        ("APP_ACCESS_PASSWORD", "current-mobile-password"),
        ("APP_DATA_DIR", str(paths["data"])),
        ("APP_FRONTEND_DIST", str(paths["frontend"])),
        ("HOST", "127.0.0.1"),
        ("PORT", "8000"),
        ("MOBILE_ENABLED", "true"),
        ("JOB_WORKER_ENABLED", "false"),
        ("KNOWLEDGE_WORKER_ENABLED", "false"),
        ("KNOWLEDGE_ENABLE_IMAGE_UPLOAD", "false"),
        ("AUDIT_ENABLED", "false"),
        ("READINESS_ENABLED", "false"),
        ("RESTAURANT_ENABLED", "false"),
        ("TICKET_ENABLED", "false"),
        ("HOTEL_ENABLED", "false"),
        ("HOTEL_ENABLE_IMAGE_UPLOAD", "false"),
        ("HOTEL_LIST_ENABLED", "false"),
        ("HOTEL_THIN_FLOW_ENABLED", "false"),
        ("LLM_BASE_URL", "https://llm.example.test/v1"),
        ("LLM_MODEL_ID", "planner-v1"),
        ("AMAP_API_KEY", "amap-secret-sentinel"),
    ]
    if llm_key:
        pairs.append(("LLM_API_KEY", "llm-secret-sentinel"))
    if legacy_openai:
        pairs.extend([
            ("OPENAI_API_KEY", "legacy-openai-secret-sentinel"),
            ("OPENAI_BASE_URL", "https://legacy.example.test/v1"),
            ("OPENAI_MODEL", "legacy-model"),
        ])
    newline = "\r\n" if crlf else "\n"
    contents = newline.join(_env_line(key, value) for key, value in pairs) + newline
    if crlf:
        contents += "NOTE='first line\r\nsecond line'\r\n# retain this comment\r\n"
    else:
        contents += "NOTE='first line\nsecond line'\n# retain this comment\n"
    raw = contents.encode("utf-8")
    paths["config"].write_bytes(raw)
    return raw


def _invoke(paths: dict[str, Path], request: dict[str, object], *, packaged_root: Path | None = None) -> dict[str, object]:
    stdin = BytesIO(json.dumps(request, ensure_ascii=False).encode("utf-8"))
    stdout = BytesIO()
    exit_code = run_control_command(
        config_path=paths["config"],
        user_data_dir=paths["user_data"],
        frontend_dist=paths["frontend"],
        packaged_root=packaged_root,
        stdin=stdin,
        stdout=stdout,
    )
    assert exit_code == 0
    return json.loads(stdout.getvalue().decode("utf-8"))


def _read(paths: dict[str, Path]) -> dict[str, object]:
    return _invoke(paths, {"protocol": CONTROL_PROTOCOL_VERSION, "operation": "read"})


def _setup_request(*, setup_id: str | None = None) -> dict[str, object]:
    request: dict[str, object] = {
        "protocol": CONTROL_PROTOCOL_VERSION,
        "operation": "setup",
        "values": {
            "port": 18791,
            "llm_base_url": "http://127.0.0.1:18792/v1",
            "llm_model_id": "isolated-planner",
        },
        "secrets": {
            "llm_api_key": {"action": "set", "value": "setup-llm-secret-sentinel"},
            "amap_api_key": {"action": "set", "value": "setup-amap-secret-sentinel"},
            "app_access_password": {"action": "set", "value": "setup-mobile-secret-sentinel"},
            "amap_web_js_key": {"action": "set", "value": "setup-web-key-sentinel"},
            "amap_security_js_code": {"action": "set", "value": "setup-security-sentinel"},
        },
        "reuse_text_service": False,
    }
    if setup_id is not None:
        request["setup_id"] = setup_id
        # A retry with an already-staged configuration resumes by its opaque
        # operation id; no credential needs to be sent again.
        request.pop("values")
        request.pop("secrets")
        request.pop("reuse_text_service")
    return request


def _read_server_identity(database_path: Path) -> str:
    connection = sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)
    try:
        row = connection.execute("SELECT server_id FROM server_identity WHERE id=1").fetchone()
        assert row is not None
        return str(row[0])
    finally:
        connection.close()


def test_control_request_rejects_oversize_invalid_utf8_duplicate_and_multiple_json() -> None:
    with pytest.raises(desktop_configuration.DesktopConfigurationError, match="request_too_large"):
        decode_control_request(b" " * (MAX_CONTROL_REQUEST_BYTES + 1))
    with pytest.raises(desktop_configuration.DesktopConfigurationError, match="invalid_utf8"):
        decode_control_request(b"\xff")
    with pytest.raises(desktop_configuration.DesktopConfigurationError, match="invalid_json"):
        decode_control_request(b'{"protocol":1,"protocol":1,"operation":"read"}')
    with pytest.raises(desktop_configuration.DesktopConfigurationError, match="invalid_json"):
        decode_control_request(b'{"protocol":1,"operation":"read"}\n{"protocol":1,"operation":"read"}')


def test_control_cli_is_independent_and_keeps_inspect_serve_argument_shapes(tmp_path: Path) -> None:
    parser = _parser()
    config = str(tmp_path / "desktop.env")
    user_data = str(tmp_path / "user data")
    frontend = str(tmp_path / "frontend dist")
    control = parser.parse_args([
        "control", "--config", config, "--user-data-dir", user_data, "--frontend-dist", frontend,
    ])
    assert control.command == "control"
    assert control.config == config
    assert control.user_data_dir == user_data
    assert control.frontend_dist == frontend
    assert parser.parse_args(["inspect", "--config", config]).command == "inspect"
    serve = parser.parse_args([
        "serve", "--config", config, "--host", "127.0.0.1", "--port", "18791",
        "--data-dir", str(tmp_path / "data"), "--frontend-dist", frontend,
    ])
    assert serve.command == "serve"
    assert serve.port == 18791


def test_read_only_secret_status_uses_effective_openai_fallback_without_returning_keys(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    paths["data"].joinpath("trip_planner.sqlite3").write_bytes(b"existence-only fixture")
    _existing_config(paths, legacy_openai=True, llm_key=False)
    raw_result = _read(paths)

    assert raw_result["ok"] is True
    configuration = raw_result["configuration"]
    assert isinstance(configuration, dict)
    assert configuration["secret_present"]["llm_api_key"] is False
    assert configuration["secret_present"]["legacy_openai_api_key"] is True
    assert configuration["secret_present"]["llm_effective_api_key"] is True
    assert configuration["effective_sources"]["api_key"] == "openai"
    rendered = json.dumps(raw_result)
    for secret in ("llm-secret-sentinel", "amap-secret-sentinel", "current-mobile-password", "legacy-openai-secret-sentinel"):
        assert secret not in rendered
    assert paths["user_data"].joinpath(".trip-planner-profile.json").is_file()


def test_clearing_llm_override_reports_legacy_key_still_active_and_preserves_other_lines(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    paths["data"].joinpath("trip_planner.sqlite3").write_bytes(b"existence-only fixture")
    original = _existing_config(paths, legacy_openai=True, crlf=True)
    revision = _read(paths)["revision"]
    result = _invoke(paths, {
        "protocol": CONTROL_PROTOCOL_VERSION,
        "operation": "save",
        "revision": revision,
        "values": {"port": 18793},
        "secrets": {"llm_api_key": {"action": "clear"}},
    })

    assert result["ok"] is True
    assert result["changed"] is True
    saved = paths["config"].read_bytes()
    expected = original.replace(b"PORT='8000'\r\n", b"PORT='18793'\r\n", 1)
    expected = expected.replace(
        b"LLM_API_KEY='llm-secret-sentinel'\r\n",
        b"LLM_API_KEY=''\r\n",
        1,
    )
    assert original.count(b"PORT='8000'\r\n") == 1
    assert original.count(b"LLM_API_KEY='llm-secret-sentinel'\r\n") == 1
    assert saved == expected
    assert original != saved
    readback = _read(paths)["configuration"]
    assert readback["secret_present"]["llm_api_key"] is False
    assert readback["secret_present"]["legacy_openai_api_key"] is True
    assert readback["secret_present"]["llm_effective_api_key"] is True
    assert readback["effective_sources"]["api_key"] == "openai"
    assert "legacy-openai-secret-sentinel" not in json.dumps(readback)


def test_save_rejects_unknown_crlf_injection_invalid_url_and_bad_port_without_changing_file(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    paths["data"].joinpath("trip_planner.sqlite3").write_bytes(b"existence-only fixture")
    raw = _existing_config(paths)
    revision = _read(paths)["revision"]
    invalid_requests = [
        {"values": {"APP_DATA_DIR": "D:\\redirect"}, "secrets": {}},
        {"values": {"llm_model_id": "planner\r\nAMAP_API_KEY=leak-sentinel"}, "secrets": {}},
        {"values": {"llm_base_url": "https://user:pass@example.test/v1"}, "secrets": {}},
        {"values": {"llm_base_url": "https://example.test/v1?token=x"}, "secrets": {}},
        {"values": {"port": 65536}, "secrets": {}},
        {"values": {"port": True}, "secrets": {}},
        {"values": {}, "secrets": {"openai_api_key": {"action": "clear"}}},
    ]
    for update in invalid_requests:
        result = _invoke(paths, {
            "protocol": CONTROL_PROTOCOL_VERSION,
            "operation": "save",
            "revision": revision,
            **update,
        })
        assert result["ok"] is False
        assert paths["config"].read_bytes() == raw
        assert "leak-sentinel" not in json.dumps(result)


def test_clear_explicit_llm_and_amap_secrets_without_dependent_flags_preserves_existing_data(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    database_path = paths["data"].joinpath("trip_planner.sqlite3")
    old_data = b"existing-user-database-sentinel"
    database_path.write_bytes(old_data)
    raw = _existing_config(paths, crlf=True)
    revision = _read(paths)["revision"]
    result = _invoke(paths, {
        "protocol": CONTROL_PROTOCOL_VERSION,
        "operation": "save",
        "revision": revision,
        "values": {},
        "secrets": {
            "llm_api_key": {"action": "clear"},
            "amap_api_key": {"action": "clear"},
        },
    })
    assert result["ok"] is True
    assert result["changed"] is True
    readback = _read(paths)["configuration"]
    assert readback["secret_present"]["llm_api_key"] is False
    assert readback["secret_present"]["llm_effective_api_key"] is False
    assert readback["secret_present"]["amap_api_key"] is False
    assert database_path.read_bytes() == old_data
    expected = raw.replace(b"AMAP_API_KEY='amap-secret-sentinel'\r\n", b"AMAP_API_KEY=''\r\n", 1)
    expected = expected.replace(b"LLM_API_KEY='llm-secret-sentinel'\r\n", b"LLM_API_KEY=''\r\n", 1)
    assert paths["config"].read_bytes() == expected


@pytest.mark.parametrize("missing_field", ["llm_api_key", "amap_api_key", "app_access_password"])
def test_new_profile_setup_still_requires_core_credentials(tmp_path: Path, missing_field: str) -> None:
    paths = _paths(tmp_path, config_dir=False, data_dir=False)
    request = _setup_request()
    request["secrets"].pop(missing_field)
    result = _invoke(paths, request)
    assert result["ok"] is False
    assert result["code"] == "required_credential"
    assert not paths["config"].exists()
    assert not paths["data"].exists()
    assert not paths["user_data"].joinpath(".trip-planner-profile.json").exists()


@pytest.mark.parametrize("password", ["", " 　", " change-this-before-production ", "一个足够长的共享密码"])
def test_desktop_rejects_invalid_password_before_setup_or_save(tmp_path: Path, password: str) -> None:
    fresh = _paths(tmp_path / "fresh", config_dir=False, data_dir=False)
    request = _setup_request()
    request["secrets"]["app_access_password"]["value"] = password
    setup = _invoke(fresh, request)
    assert setup["ok"] is False
    assert setup["code"] in {"invalid_field", "required_credential"}
    assert not fresh["config"].exists()
    assert not fresh["data"].exists()
    assert not fresh["user_data"].joinpath(".trip-planner-profile.json").exists()

    existing = _paths(tmp_path / "existing")
    existing["data"].joinpath("trip_planner.sqlite3").write_bytes(b"existing-data")
    raw = _existing_config(existing)
    save = _invoke(existing, {
        "protocol": CONTROL_PROTOCOL_VERSION,
        "operation": "save",
        "revision": _read(existing)["revision"],
        "values": {},
        "secrets": {"app_access_password": {"action": "set", "value": password}},
    })
    assert save["ok"] is False
    assert save["code"] in {"invalid_field", "required_credential"}
    assert existing["config"].read_bytes() == raw
    if password.strip():
        assert password.strip() not in json.dumps([setup, save], ensure_ascii=False)


def test_runtime_dependencies_still_reject_clearing_enabled_ocr_or_amap_credentials(tmp_path: Path) -> None:
    ocr_paths = _paths(tmp_path / "ocr")
    ocr_paths["data"].joinpath("trip_planner.sqlite3").write_bytes(b"existing-data")
    ocr_raw = _existing_config(ocr_paths)
    ocr_raw = ocr_raw.replace(
        b"KNOWLEDGE_ENABLE_IMAGE_UPLOAD='false'\n",
        b"KNOWLEDGE_ENABLE_IMAGE_UPLOAD='true'\n",
    ) + (
        b"OCR_BASE_URL='https://ocr.example.test/v1'\n"
        b"OCR_MODEL_ID='ocr-v1'\n"
        b"OCR_API_KEY='ocr-secret-sentinel'\n"
    )
    ocr_paths["config"].write_bytes(ocr_raw)
    ocr_revision = _read(ocr_paths)["revision"]
    clear_ocr = _invoke(ocr_paths, {
        "protocol": CONTROL_PROTOCOL_VERSION,
        "operation": "save",
        "revision": ocr_revision,
        "values": {},
        "secrets": {"ocr_api_key": {"action": "clear"}},
    })
    assert clear_ocr["ok"] is False
    assert clear_ocr["code"] == "invalid_config"
    assert ocr_paths["config"].read_bytes() == ocr_raw

    hotel_paths = _paths(tmp_path / "hotel")
    hotel_paths["data"].joinpath("trip_planner.sqlite3").write_bytes(b"existing-data")
    hotel_raw = _existing_config(hotel_paths)
    hotel_raw = hotel_raw.replace(b"JOB_WORKER_ENABLED='false'\n", b"JOB_WORKER_ENABLED='true'\n")
    hotel_raw = hotel_raw.replace(b"HOTEL_ENABLED='false'\n", b"HOTEL_ENABLED='true'\n")
    hotel_raw = hotel_raw.replace(b"HOTEL_LIST_ENABLED='false'\n", b"HOTEL_LIST_ENABLED='true'\n")
    hotel_raw += (
        b"EXTRACTION_BASE_URL='https://extract.example.test/v1'\n"
        b"EXTRACTION_MODEL_ID='extract-v1'\n"
        b"EXTRACTION_API_KEY='extract-secret-sentinel'\n"
        b"OCR_BASE_URL='https://ocr.example.test/v1'\n"
        b"OCR_MODEL_ID='ocr-v1'\n"
        b"OCR_API_KEY='ocr-secret-sentinel'\n"
    )
    hotel_paths["config"].write_bytes(hotel_raw)
    hotel_revision = _read(hotel_paths)["revision"]
    clear_amap = _invoke(hotel_paths, {
        "protocol": CONTROL_PROTOCOL_VERSION,
        "operation": "save",
        "revision": hotel_revision,
        "values": {},
        "secrets": {"amap_api_key": {"action": "clear"}},
    })
    assert clear_amap["ok"] is False
    assert clear_amap["code"] == "invalid_config"
    assert hotel_paths["config"].read_bytes() == hotel_raw


def test_revision_cas_and_atomic_write_failure_leave_existing_config_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _paths(tmp_path)
    paths["data"].joinpath("trip_planner.sqlite3").write_bytes(b"existence-only fixture")
    raw = _existing_config(paths)
    revision = _read(paths)["revision"]
    paths["config"].write_bytes(raw + b"# outside edit\n")
    stale = _invoke(paths, {
        "protocol": CONTROL_PROTOCOL_VERSION,
        "operation": "save",
        "revision": revision,
        "values": {"port": 18794},
        "secrets": {},
    })
    externally_changed = paths["config"].read_bytes()
    assert stale["code"] == "revision_conflict"
    assert paths["config"].read_bytes() == externally_changed

    current_revision = _read(paths)["revision"]
    def fail_replace(_source: Path, _target: Path) -> None:
        raise OSError("write-failure sentinel")

    monkeypatch.setattr(desktop_configuration, "_atomic_replace", fail_replace)
    failed = _invoke(paths, {
        "protocol": CONTROL_PROTOCOL_VERSION,
        "operation": "save",
        "revision": current_revision,
        "values": {"port": 18795},
        "secrets": {},
    })
    assert failed["code"] == "write_failed"
    assert paths["config"].read_bytes() == externally_changed
    assert "write-failure sentinel" not in json.dumps(failed)


def test_concurrent_saves_serialize_and_only_one_revision_wins(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    paths["data"].joinpath("trip_planner.sqlite3").write_bytes(b"existence-only fixture")
    _existing_config(paths)
    revision = _read(paths)["revision"]
    barrier = Barrier(2)

    def save(port: int) -> dict[str, object]:
        barrier.wait(timeout=10)
        return _invoke(paths, {
            "protocol": CONTROL_PROTOCOL_VERSION,
            "operation": "save",
            "revision": revision,
            "values": {"port": port},
            "secrets": {},
        })

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(save, (18796, 18797)))
    assert sum(result["ok"] is True for result in results) == 1
    assert sum(result.get("code") == "revision_conflict" for result in results) == 1
    assert _read(paths)["configuration"]["values"]["port"] in {18796, 18797}


def test_duplicate_or_multiline_managed_dotenv_settings_are_refused_unchanged(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    paths["data"].joinpath("trip_planner.sqlite3").write_bytes(b"existence-only fixture")
    original = _existing_config(paths)
    paths["config"].write_bytes(original + b"LLM_API_KEY='duplicate-secret'\n")
    duplicate_raw = paths["config"].read_bytes()
    duplicate = _read(paths)
    assert duplicate["ok"] is False
    assert duplicate["code"] == "config_duplicate_key"
    assert "duplicate-secret" not in json.dumps(duplicate)
    assert paths["config"].read_bytes() == duplicate_raw

    paths["config"].write_bytes(original.replace(
        b"LLM_API_KEY='llm-secret-sentinel'",
        b"LLM_API_KEY='line one\nline two'",
    ))
    multiline_raw = paths["config"].read_bytes()
    multiline = _read(paths)
    assert multiline["ok"] is False
    assert multiline["code"] == "config_multiline_value"
    assert paths["config"].read_bytes() == multiline_raw


def test_read_does_not_inherit_secret_environment_values(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _paths(tmp_path)
    paths["data"].joinpath("trip_planner.sqlite3").write_bytes(b"existence-only fixture")
    raw = _existing_config(paths).replace(b"LLM_API_KEY='llm-secret-sentinel'", b"LLM_API_KEY='${LLM_API_KEY}'")
    paths["config"].write_bytes(raw)
    monkeypatch.setenv("LLM_API_KEY", "inherited-secret-sentinel")

    result = _read(paths)
    assert result["ok"] is True
    configuration = result["configuration"]
    assert configuration["secret_present"]["llm_api_key"] is False
    assert configuration["secret_present"]["llm_effective_api_key"] is False
    assert "inherited-secret-sentinel" not in json.dumps(result)


def test_source_status_resolves_legacy_relative_data_dir_but_packaged_stays_absolute(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source_backend = tmp_path / "source backend"
    source_backend.mkdir()
    relative_data = source_backend / "relative-data"
    relative_data.mkdir()
    (relative_data / "trip_planner.sqlite3").write_bytes(b"existence-only fixture")
    monkeypatch.setattr(app_config, "BACKEND_DIR", source_backend)
    monkeypatch.setattr(desktop_configuration, "BACKEND_DIR", source_backend)

    paths = _paths(tmp_path / "external profile")
    values = {
        "APP_ENV": "production",
        "APP_ACCESS_PASSWORD": "mobile-password",
        "APP_DATA_DIR": "relative-data",
        "APP_FRONTEND_DIST": str(paths["frontend"]),
        "HOST": "127.0.0.1",
        "PORT": "18798",
        "MOBILE_ENABLED": "true",
        "LLM_BASE_URL": "https://llm.example.test/v1",
        "LLM_MODEL_ID": "planner-v1",
        "LLM_API_KEY": "llm-secret-sentinel",
        "AMAP_API_KEY": "amap-secret-sentinel",
    }
    paths["config"].write_text("\n".join(_env_line(key, value) for key, value in values.items()) + "\n", encoding="utf-8")
    source_status = _read(paths)
    assert source_status["ok"] is True
    assert source_status["state"] == "ready"

    linked_data = source_backend / "linked-data"
    try:
        linked_data.symlink_to(relative_data, target_is_directory=True)
    except (OSError, NotImplementedError):
        linked_data = None
    if linked_data is not None:
        linked_config = paths["config"].read_text(encoding="utf-8").replace(
            "APP_DATA_DIR='relative-data'",
            "APP_DATA_DIR='linked-data'",
        )
        paths["config"].write_text(linked_config, encoding="utf-8")
        unsafe_source = _read(paths)
        assert unsafe_source["ok"] is False
        assert unsafe_source["code"] == "unsafe_path"
        paths["config"].write_text(
            linked_config.replace("APP_DATA_DIR='linked-data'", "APP_DATA_DIR='relative-data'"),
            encoding="utf-8",
        )

    install_root = tmp_path / "portable install"
    packaged_frontend = install_root / "resources" / "frontend-dist"
    packaged_frontend.mkdir(parents=True)
    (packaged_frontend / "index.html").write_text("<html>packaged</html>", encoding="utf-8")
    packaged_values = paths["config"].read_text(encoding="utf-8").replace(
        str(paths["frontend"]), str(packaged_frontend),
    )
    paths["config"].write_text(packaged_values, encoding="utf-8")
    paths["frontend"] = packaged_frontend
    packaged_status = _invoke(
        paths,
        {"protocol": CONTROL_PROTOCOL_VERSION, "operation": "read"},
        packaged_root=install_root,
    )
    assert packaged_status["ok"] is False
    assert packaged_status["code"] == "invalid_config"


@pytest.mark.parametrize("stored_frontend", ["missing", "previous_install"])
def test_packaged_frontend_uses_trusted_context_for_read_and_save_without_rewriting_dotenv(
    tmp_path: Path, stored_frontend: str,
) -> None:
    paths = _paths(tmp_path / "profile")
    database_path = paths["data"] / "trip_planner.sqlite3"
    database_path.write_bytes(b"existing-data")
    default_frontend = paths["frontend"]

    install_a = tmp_path / "portable install A"
    frontend_a = install_a / "resources" / "frontend-dist"
    frontend_a.mkdir(parents=True)
    (frontend_a / "index.html").write_text("<html>A</html>", encoding="utf-8")
    install_b = tmp_path / "portable install B"
    frontend_b = install_b / "resources" / "frontend-dist"
    frontend_b.mkdir(parents=True)
    (frontend_b / "index.html").write_text("<html>B</html>", encoding="utf-8")

    original = _existing_config(paths)
    default_line = (_env_line("APP_FRONTEND_DIST", str(default_frontend)) + "\n").encode("utf-8")
    assert default_line in original
    if stored_frontend == "missing":
        original = original.replace(default_line, b"", 1)
    else:
        previous_line = (_env_line("APP_FRONTEND_DIST", str(frontend_a)) + "\n").encode("utf-8")
        original = original.replace(default_line, previous_line, 1)
    paths["config"].write_bytes(original)

    source_settings, source_values = desktop_configuration._settings_from_text(original.decode("utf-8"))
    if stored_frontend == "previous_install":
        assert source_values["app_frontend_dist"] == str(frontend_a)
        assert source_settings.app_frontend_dist.resolve() == frontend_a.resolve()
        (frontend_a / "index.html").unlink()
    else:
        assert "app_frontend_dist" not in source_values
        assert source_settings.app_frontend_dist.resolve() != frontend_b.resolve()

    paths["frontend"] = frontend_b
    packaged_read = _invoke(
        paths,
        {"protocol": CONTROL_PROTOCOL_VERSION, "operation": "read"},
        packaged_root=install_b,
    )
    assert packaged_read["ok"] is True
    assert packaged_read["state"] == "ready"
    control_paths = desktop_configuration._make_paths(
        config_path=paths["config"],
        user_data_dir=paths["user_data"],
        frontend_dist=frontend_b,
        packaged_root=install_b,
    )
    raw, _text, effective_settings, dotenv_values = desktop_configuration._read_config(control_paths)
    assert raw == original
    assert effective_settings.app_frontend_dist.resolve() == frontend_b.resolve()
    if stored_frontend == "previous_install":
        assert dotenv_values["app_frontend_dist"] == str(frontend_a)
    else:
        assert "app_frontend_dist" not in dotenv_values

    save_result = _invoke(paths, {
        "protocol": CONTROL_PROTOCOL_VERSION,
        "operation": "save",
        "revision": packaged_read["revision"],
        "values": {"port": 18791},
        "secrets": {},
    }, packaged_root=install_b)
    assert save_result["ok"] is True
    assert save_result["state"] == "ready"
    assert save_result["configuration"]["values"]["port"] == 18791
    assert save_result["configuration"]["capabilities"] == packaged_read["configuration"]["capabilities"]
    expected = original.replace(b"PORT='8000'\n", b"PORT='18791'\n", 1)
    assert paths["config"].read_bytes() == expected
    assert database_path.read_bytes() == b"existing-data"
    _saved_raw, _saved_text, saved_settings, saved_dotenv_values = desktop_configuration._read_config(control_paths)
    assert saved_settings.app_frontend_dist.resolve() == frontend_b.resolve()
    if stored_frontend == "previous_install":
        assert saved_dotenv_values["app_frontend_dist"] == str(frontend_a)
    else:
        assert "app_frontend_dist" not in saved_dotenv_values


def test_packaged_frontend_context_keeps_missing_database_incomplete(tmp_path: Path) -> None:
    paths = _paths(tmp_path / "profile")
    install_a = tmp_path / "portable install A"
    frontend_a = install_a / "resources" / "frontend-dist"
    frontend_a.mkdir(parents=True)
    (frontend_a / "index.html").write_text("<html>A</html>", encoding="utf-8")
    install_b = tmp_path / "portable install B"
    frontend_b = install_b / "resources" / "frontend-dist"
    frontend_b.mkdir(parents=True)
    (frontend_b / "index.html").write_text("<html>B</html>", encoding="utf-8")

    original = _existing_config(paths)
    default_line = (_env_line("APP_FRONTEND_DIST", str(paths["frontend"])) + "\n").encode("utf-8")
    previous_line = (_env_line("APP_FRONTEND_DIST", str(frontend_a)) + "\n").encode("utf-8")
    paths["config"].write_bytes(original.replace(default_line, previous_line, 1))
    paths["frontend"] = frontend_b

    result = _invoke(
        paths,
        {"protocol": CONTROL_PROTOCOL_VERSION, "operation": "read"},
        packaged_root=install_b,
    )
    assert result["ok"] is True
    assert result["state"] == "profile_incomplete"
    assert result["setup_available"] is False
    assert not paths["data"].joinpath("trip_planner.sqlite3").exists()
    assert paths["config"].read_bytes() == original.replace(default_line, previous_line, 1)


def test_packaged_frontend_context_must_be_exact_frozen_resources_path(tmp_path: Path) -> None:
    paths = _paths(tmp_path / "profile")
    install_root = tmp_path / "portable install"
    expected_frontend = install_root / "resources" / "frontend-dist"
    expected_frontend.mkdir(parents=True)
    (expected_frontend / "index.html").write_text("<html>packaged</html>", encoding="utf-8")
    untrusted_frontend = tmp_path / "untrusted frontend"
    untrusted_frontend.mkdir()
    (untrusted_frontend / "index.html").write_text("<html>not packaged</html>", encoding="utf-8")
    paths["frontend"] = untrusted_frontend

    result = _invoke(
        paths,
        {"protocol": CONTROL_PROTOCOL_VERSION, "operation": "read"},
        packaged_root=install_root,
    )
    assert result["ok"] is False
    assert result["code"] == "frontend_path_invalid"
    assert not paths["data"].joinpath("trip_planner.sqlite3").exists()


def test_source_missing_app_data_dir_uses_settings_default_without_formal_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    default_data = tmp_path / "source-default-data"
    default_data.mkdir()
    monkeypatch.delenv("APP_DATA_DIR", raising=False)

    class FixtureSettings(Settings):
        app_data_dir: Path = default_data

    settings = FixtureSettings(_env_file=None)
    resolved = desktop_configuration._explicit_absolute_data_dir({}, settings)
    assert resolved == default_data.resolve()


def test_two_explicit_setups_create_distinct_external_profiles_and_repeat_does_not_overwrite(tmp_path: Path) -> None:
    identities: list[str] = []
    first_paths: dict[str, Path] | None = None
    first_config: bytes | None = None
    first_db_digest: bytes | None = None
    for name in ("first", "second"):
        paths = _paths(tmp_path / name, config_dir=False, data_dir=False)
        response = _invoke(paths, _setup_request())
        assert response["ok"] is True
        assert response["state"] == "ready"
        identities.append(_read_server_identity(paths["data"].joinpath("trip_planner.sqlite3")))
        assert paths["config"].is_file()
        assert paths["data"].joinpath("trip_planner.sqlite3").is_file()
        configured = dotenv_values(paths["config"], interpolate=False)
        assert configured["JOB_WORKER_ENABLED"] == "true"
        for field in ("AUDIT_ENABLED", "RESTAURANT_ENABLED", "READINESS_ENABLED", "TICKET_ENABLED"):
            assert configured[field] == "true"
        assert configured["KNOWLEDGE_WORKER_ENABLED"] == "false"
        assert configured["KNOWLEDGE_ENABLE_IMAGE_UPLOAD"] == "false"
        assert configured["HOTEL_ENABLED"] == "false"
        assert configured["HOTEL_LIST_ENABLED"] == "false"
        assert configured["HOTEL_THIN_FLOW_ENABLED"] == "false"
        assert configured.get("PUBLIC_SEARCH_PROVIDER", "") == ""
        assert not paths["user_data"].joinpath("data").joinpath("knowledge_assets").exists()
        assert "setup-llm-secret-sentinel" not in json.dumps(response)
        assert "setup-mobile-secret-sentinel" not in json.dumps(response)
        if name == "first":
            first_paths = paths
            first_config = paths["config"].read_bytes()
            first_db_digest = paths["data"].joinpath("trip_planner.sqlite3").read_bytes()

    assert uuid.UUID(identities[0]) != uuid.UUID(identities[1])
    assert first_paths is not None
    repeated = _invoke(first_paths, _setup_request())
    assert repeated["ok"] is False
    assert repeated["code"] == "profile_exists"
    assert first_paths["config"].read_bytes() == first_config
    assert first_paths["data"].joinpath("trip_planner.sqlite3").read_bytes() == first_db_digest


def test_complete_new_extraction_and_ocr_configuration_enables_screenshot_and_hotel_flows(tmp_path: Path) -> None:
    paths = _paths(tmp_path, config_dir=False, data_dir=False)
    request = _setup_request()
    request["reuse_text_service"] = True
    request["values"].update({
        "ocr_base_url": "http://127.0.0.1:18794/v1",
        "ocr_model_id": "isolated-ocr",
    })
    request["secrets"]["ocr_api_key"] = {"action": "set", "value": "setup-ocr-secret-sentinel"}
    result = _invoke(paths, request)
    assert result["ok"] is True
    configured = dotenv_values(paths["config"], interpolate=False)
    assert configured["JOB_WORKER_ENABLED"] == "true"
    assert configured["KNOWLEDGE_WORKER_ENABLED"] == "true"
    assert configured["KNOWLEDGE_ENABLE_IMAGE_UPLOAD"] == "true"
    assert configured["HOTEL_ENABLED"] == "true"
    assert configured["HOTEL_ENABLE_IMAGE_UPLOAD"] == "true"
    assert configured["HOTEL_LIST_ENABLED"] == "true"
    assert configured["HOTEL_THIN_FLOW_ENABLED"] == "true"
    assert configured["EXTRACTION_BASE_URL"] == "http://127.0.0.1:18792/v1"
    assert configured["EXTRACTION_MODEL_ID"] == "isolated-planner"
    assert configured["EXTRACTION_API_KEY"] == "setup-llm-secret-sentinel"
    assert result["configuration"]["capabilities"]["knowledge_image_upload_enabled"] is True
    assert result["configuration"]["capabilities"]["hotel_thin_flow_enabled"] is True
    assert "setup-ocr-secret-sentinel" not in json.dumps(result)


def test_existing_profile_requires_explicit_screenshot_enable_and_validates_dependencies(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    database_path = paths["data"].joinpath("trip_planner.sqlite3")
    database_path.write_bytes(b"existing-data")
    _existing_config(paths)
    extraction_and_ocr = {
        "extraction_base_url": "https://extract.example.test/v1",
        "extraction_model_id": "extract-v1",
        "ocr_base_url": "https://ocr.example.test/v1",
        "ocr_model_id": "ocr-v1",
    }
    add_credentials = {
        "extraction_api_key": {"action": "set", "value": "extract-secret-sentinel"},
        "ocr_api_key": {"action": "set", "value": "ocr-secret-sentinel"},
    }
    initial_revision = _read(paths)["revision"]
    configure = _invoke(paths, {
        "protocol": CONTROL_PROTOCOL_VERSION,
        "operation": "save",
        "revision": initial_revision,
        "values": extraction_and_ocr,
        "secrets": add_credentials,
        "enable_screenshot_features": False,
    })
    assert configure["ok"] is True
    assert configure["configuration"]["capabilities"]["knowledge_worker_enabled"] is False
    assert configure["configuration"]["capabilities"]["knowledge_image_upload_enabled"] is False
    assert configure["configuration"]["capabilities"]["hotel_list_enabled"] is False
    assert database_path.read_bytes() == b"existing-data"

    enabled = _invoke(paths, {
        "protocol": CONTROL_PROTOCOL_VERSION,
        "operation": "save",
        "revision": configure["revision"],
        "values": {},
        "secrets": {},
        "enable_screenshot_features": True,
    })
    assert enabled["ok"] is True
    assert enabled["configuration"]["capabilities"]["knowledge_worker_enabled"] is True
    assert enabled["configuration"]["capabilities"]["knowledge_image_upload_enabled"] is True
    assert enabled["configuration"]["capabilities"]["hotel_enabled"] is True
    assert enabled["configuration"]["capabilities"]["hotel_image_upload_enabled"] is True
    assert enabled["configuration"]["capabilities"]["hotel_list_enabled"] is True
    assert enabled["configuration"]["capabilities"]["hotel_thin_flow_enabled"] is True
    persisted = dotenv_values(paths["config"], interpolate=False)
    for field in (
        "JOB_WORKER_ENABLED", "KNOWLEDGE_WORKER_ENABLED", "KNOWLEDGE_ENABLE_IMAGE_UPLOAD",
        "HOTEL_ENABLED", "HOTEL_ENABLE_IMAGE_UPLOAD", "HOTEL_LIST_ENABLED", "HOTEL_THIN_FLOW_ENABLED",
    ):
        assert persisted[field] == "true"
    assert database_path.read_bytes() == b"existing-data"

    incomplete_paths = _paths(tmp_path / "incomplete")
    incomplete_paths["data"].joinpath("trip_planner.sqlite3").write_bytes(b"keep-existing")
    incomplete = _existing_config(incomplete_paths)
    incomplete_revision = _read(incomplete_paths)["revision"]
    rejected = _invoke(incomplete_paths, {
        "protocol": CONTROL_PROTOCOL_VERSION,
        "operation": "save",
        "revision": incomplete_revision,
        "values": {},
        "secrets": {},
        "enable_screenshot_features": True,
    })
    assert rejected["ok"] is False
    assert rejected["code"] == "invalid_config"
    assert incomplete_paths["config"].read_bytes() == incomplete
    assert incomplete_paths["data"].joinpath("trip_planner.sqlite3").read_bytes() == b"keep-existing"


def test_screenshot_enablement_control_field_is_narrow_and_boolean_only(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    paths["data"].joinpath("trip_planner.sqlite3").write_bytes(b"existing-data")
    raw = _existing_config(paths)
    revision = _read(paths)["revision"]
    bad_type = _invoke(paths, {
        "protocol": CONTROL_PROTOCOL_VERSION,
        "operation": "save",
        "revision": revision,
        "values": {},
        "secrets": {},
        "enable_screenshot_features": "true",
    })
    assert bad_type["ok"] is False
    assert bad_type["code"] == "invalid_request"
    assert paths["config"].read_bytes() == raw

    new_paths = _paths(tmp_path / "new", config_dir=False, data_dir=False)
    setup = _setup_request()
    setup["enable_screenshot_features"] = True
    invalid_setup = _invoke(new_paths, setup)
    assert invalid_setup["ok"] is False
    assert invalid_setup["code"] == "invalid_request"
    assert not new_paths["config"].exists()
    assert not new_paths["data"].exists()


@pytest.mark.parametrize("failed_publish", ["data", "config", "complete_marker"])
def test_setup_publish_failure_remains_incomplete_and_resumes_owned_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failed_publish: str,
) -> None:
    paths = _paths(tmp_path, config_dir=False, data_dir=False)
    real_replace = desktop_configuration._atomic_replace
    failed = False

    def fail_one_publish(source: Path, target: Path) -> None:
        nonlocal failed
        should_fail = (
            failed_publish == "data" and target == paths["data"]
            or failed_publish == "config" and target == paths["config"]
            or failed_publish == "complete_marker"
            and target == paths["user_data"].joinpath(".trip-planner-profile.json")
            and b'"status":"complete"' in source.read_bytes()
        )
        if should_fail and not failed:
            failed = True
            raise OSError("injected publish failure")
        real_replace(source, target)

    monkeypatch.setattr(desktop_configuration, "_atomic_replace", fail_one_publish)
    result = _invoke(paths, _setup_request())
    assert result["ok"] is False
    assert result["code"] == "setup_publish_failed" or result["code"] == "write_failed"
    assert failed is True
    state = _invoke(paths, {"protocol": CONTROL_PROTOCOL_VERSION, "operation": "status"})
    assert state["state"] == "setup_incomplete"
    setup_id = state["setup_id"]
    assert isinstance(setup_id, str)

    monkeypatch.setattr(desktop_configuration, "_atomic_replace", real_replace)
    resumed = _invoke(paths, _setup_request(setup_id=setup_id))
    assert resumed["ok"] is True
    assert resumed["state"] == "ready"
    assert paths["config"].is_file()
    assert paths["data"].joinpath("trip_planner.sqlite3").is_file()


def test_existing_or_lost_profile_is_never_reclassified_as_fresh(tmp_path: Path) -> None:
    paths = _paths(tmp_path, config_dir=False, data_dir=False)
    paths["data"].mkdir()
    preserved = paths["data"] / "user-note.txt"
    preserved.write_text("keep", encoding="utf-8")
    status = _invoke(paths, {"protocol": CONTROL_PROTOCOL_VERSION, "operation": "status"})
    assert status["state"] == "profile_incomplete"
    assert status["setup_available"] is False
    rejected = _invoke(paths, _setup_request())
    assert rejected["ok"] is False
    assert rejected["code"] == "profile_exists"
    assert preserved.read_text(encoding="utf-8") == "keep"

    new_paths = _paths(tmp_path / "completed", config_dir=False, data_dir=False)
    completed = _invoke(new_paths, _setup_request())
    assert completed["ok"] is True
    config_before = new_paths["config"].read_bytes()
    database_before = new_paths["data"].joinpath("trip_planner.sqlite3").read_bytes()
    new_paths["config"].unlink()
    missing = _invoke(new_paths, {"protocol": CONTROL_PROTOCOL_VERSION, "operation": "status"})
    assert missing["state"] == "profile_incomplete"
    assert missing["setup_available"] is False
    rejected_after_loss = _invoke(new_paths, _setup_request())
    assert rejected_after_loss["ok"] is False
    assert rejected_after_loss["code"] == "profile_exists"
    assert not new_paths["config"].exists()
    assert new_paths["data"].joinpath("trip_planner.sqlite3").read_bytes() == database_before
    assert config_before


def test_existing_config_with_missing_database_is_not_initialized(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    _existing_config(paths)
    result = _read(paths)
    assert result["state"] == "profile_incomplete"
    assert result["setup_available"] is False
    assert not paths["data"].joinpath("trip_planner.sqlite3").exists()
    rejected = _invoke(paths, _setup_request())
    assert rejected["ok"] is False
    assert rejected["code"] == "profile_exists"
    assert not paths["data"].joinpath("trip_planner.sqlite3").exists()


def test_setup_requires_default_target_and_rejects_reparse_paths(tmp_path: Path) -> None:
    paths = _paths(tmp_path, config_dir=False, data_dir=False)
    paths["config"] = tmp_path / "override.env"
    rejected = _invoke(paths, _setup_request())
    assert rejected["ok"] is False
    assert rejected["code"] == "setup_not_allowed"
    assert not paths["config"].exists()
    assert not paths["data"].exists()

    linked = _paths(tmp_path / "linked", config_dir=False, data_dir=False)
    outside = tmp_path / "outside-config"
    outside.mkdir()
    try:
        linked["user_data"].joinpath("config").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("this host cannot create a directory symlink fixture")
    response = _invoke(linked, {"protocol": CONTROL_PROTOCOL_VERSION, "operation": "status"})
    assert response["ok"] is False
    assert response["code"] == "unsafe_path"


def test_config_local_validation_failure_does_not_expose_field_values(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    paths["data"].joinpath("trip_planner.sqlite3").write_bytes(b"existence-only fixture")
    raw = _existing_config(paths)
    revision = _read(paths)["revision"]
    sentinel = "private-value-never-echo-this"
    result = _invoke(paths, {
        "protocol": CONTROL_PROTOCOL_VERSION,
        "operation": "save",
        "revision": revision,
        "values": {},
        "secrets": {"llm_api_key": {"action": "set", "value": sentinel + "\nINJECTED=1"}},
    })
    assert result["ok"] is False
    assert result["code"] == "invalid_field"
    assert sentinel not in json.dumps(result)
    assert paths["config"].read_bytes() == raw


def test_reuse_text_service_materializes_effective_openai_fallback_only_when_explicit(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    paths["data"].joinpath("trip_planner.sqlite3").write_bytes(b"existence-only fixture")
    _existing_config(paths, legacy_openai=True)
    revision = _read(paths)["revision"]
    result = _invoke(paths, {
        "protocol": CONTROL_PROTOCOL_VERSION,
        "operation": "save",
        "revision": revision,
        "values": {},
        "secrets": {},
        "reuse_text_service": True,
    })
    assert result["ok"] is True
    saved = dotenv_values(paths["config"], interpolate=False)
    assert saved["EXTRACTION_BASE_URL"] == "https://llm.example.test/v1"
    assert saved["EXTRACTION_MODEL_ID"] == "planner-v1"
    assert saved["EXTRACTION_API_KEY"] == "llm-secret-sentinel"
    assert "llm-secret-sentinel" not in json.dumps(result)


def test_control_output_uses_static_error_codes_and_does_not_echo_unknown_field(tmp_path: Path) -> None:
    paths = _paths(tmp_path, config_dir=False, data_dir=False)
    response = _invoke(paths, {
        "protocol": CONTROL_PROTOCOL_VERSION,
        "operation": "read",
        "APP_ACCESS_PASSWORD": "must-not-be-echoed",
    })
    encoded = json.dumps(response)
    assert response["ok"] is False
    assert response["code"] == "invalid_request"
    assert "must-not-be-echoed" not in encoded


def test_read_refuses_credential_bearing_legacy_urls_without_echoing_them(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    paths = _paths(tmp_path)
    paths["data"].joinpath("trip_planner.sqlite3").write_bytes(b"existence-only fixture")
    _existing_config(paths)
    secret_url = "https://user:embedded-secret@example.test/v1?api_key=query-secret-sentinel"
    config = paths["config"].read_text(encoding="utf-8")
    paths["config"].write_text(
        config.replace("https://llm.example.test/v1", secret_url),
        encoding="utf-8",
    )

    response = _read(paths)
    captured = capsys.readouterr()
    assert response["ok"] is False
    assert response["code"] == "invalid_url"
    assert response["field"] == "llm_base_url"
    assert secret_url not in json.dumps(response)
    assert "embedded-secret" not in json.dumps(response)
    assert "query-secret-sentinel" not in json.dumps(response)
    assert captured.out == ""
    assert captured.err == ""
