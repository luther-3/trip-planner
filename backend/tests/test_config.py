from pathlib import Path

import pytest
from dotenv import dotenv_values

from app.config import BACKEND_DIR, PROJECT_DIR, Settings, safe_config_summary


def test_source_example_is_loopback_and_resolves_real_project_dist(monkeypatch, tmp_path: Path) -> None:
    example = BACKEND_DIR / ".env.example"
    values = dotenv_values(example)
    monkeypatch.chdir(tmp_path)
    for field in Settings.model_fields:
        monkeypatch.delenv(field.upper(), raising=False)
    settings = Settings(_env_file=example)
    assert settings.host == Settings(_env_file=None).host == "127.0.0.1"
    assert settings.app_frontend_dist == PROJECT_DIR / "frontend" / "dist"
    assert settings.app_data_dir == BACKEND_DIR / "data"
    assert not settings.mobile_enabled
    assert settings.job_worker_enabled is True
    assert len(settings.validate_runtime()) == 2
    for name in Settings.model_fields:
        if name.endswith("_enabled") or "enable_image_upload" in name:
            assert name.upper() in values
    for key in (
        "APP_ACCESS_PASSWORD", "LLM_API_KEY", "AMAP_API_KEY", "AMAP_WEB_JS_KEY", "AMAP_SECURITY_JS_CODE",
    ):
        assert values[key] == ""
    with pytest.raises(ValueError, match="APP_ACCESS_PASSWORD"):
        Settings(_env_file=example, app_env="production", app_frontend_dist=tmp_path).validate_runtime()


@pytest.mark.parametrize("password", [
    "", " \t　 ", "change-this-before-production", " CHANGE-THIS-BEFORE-PRODUCTION ",
    "一个足够长的共享密码", "x" * 1025,
])
@pytest.mark.parametrize("mode", ["production", "mobile"])
def test_runtime_rejects_unusable_passwords_without_echo(tmp_path: Path, password: str, mode: str) -> None:
    (tmp_path / "index.html").write_text("fixture", encoding="utf-8")
    settings = Settings(
        _env_file=None, app_env="production" if mode == "production" else "test",
        mobile_enabled=mode == "mobile", app_access_password=password,
        app_frontend_dist=tmp_path, app_data_dir=tmp_path,
    )
    with pytest.raises(ValueError, match="APP_ACCESS_PASSWORD") as error:
        settings.validate_runtime()
    if password.strip():
        assert password not in str(error.value)


def test_production_requires_shared_password(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, app_env="production", app_access_password="", app_data_dir=tmp_path)
    with pytest.raises(ValueError, match="APP_ACCESS_PASSWORD"):
        settings.validate_runtime()


def test_development_allows_missing_optional_capabilities(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        app_env="development",
        app_data_dir=tmp_path,
        amap_api_key="",
        llm_api_key="",
        openai_api_key="",
    )
    warnings = settings.validate_runtime()
    assert len(warnings) == 2


def test_browser_map_credentials_default_empty_and_never_enter_safe_summary() -> None:
    assert Settings.model_fields["amap_web_js_key"].default == ""
    assert Settings.model_fields["amap_security_js_code"].default == ""

    settings = Settings(
        _env_file=None,
        amap_web_js_key="public-web-key-sentinel",
        amap_security_js_code="private-security-code-sentinel",
    )
    rendered = repr(safe_config_summary(settings))
    assert "public-web-key-sentinel" not in rendered
    assert "private-security-code-sentinel" not in rendered


def test_mobile_access_requires_the_shared_password_and_is_off_by_default(tmp_path: Path) -> None:
    assert Settings(_env_file=None, app_data_dir=tmp_path).mobile_enabled is False
    settings = Settings(
        _env_file=None,
        app_env="test",
        app_data_dir=tmp_path,
        mobile_enabled=True,
        app_access_password="   ",
    )
    with pytest.raises(ValueError, match="APP_ACCESS_PASSWORD"):
        settings.validate_runtime()


def test_image_upload_requires_explicit_ocr_channel(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("ok", encoding="utf-8")
    settings = Settings(
        _env_file=None,
        app_env="production",
        app_access_password="secret",
        app_data_dir=tmp_path,
        app_frontend_dist=dist,
        knowledge_enable_image_upload=True,
        ocr_model_id="",
    )
    with pytest.raises(ValueError, match="OCR_BASE_URL"):
        settings.validate_runtime()


def test_text_only_production_does_not_require_ocr(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("ok", encoding="utf-8")
    settings = Settings(
        _env_file=None,
        app_env="production",
        app_access_password="secret",
        app_data_dir=tmp_path,
        app_frontend_dist=dist,
        knowledge_enable_image_upload=False,
        ocr_model_id="",
    )
    settings.validate_runtime()


def test_enabled_worker_requires_extraction_model_and_key(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None, app_env="test", app_data_dir=tmp_path, knowledge_worker_enabled=True,
        extraction_base_url="", extraction_api_key="", extraction_model_id="",
        llm_base_url="https://planner.example/v1", llm_model_id="planner",
        llm_api_key="planner-key", openai_api_key="",
    )
    with pytest.raises(ValueError, match="EXTRACTION_BASE_URL"):
        settings.validate_runtime()


def test_enabled_hotel_worker_does_not_reuse_planner_credentials(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        app_env="test",
        app_data_dir=tmp_path,
        hotel_enabled=True,
        job_worker_enabled=True,
        llm_base_url="https://planner.example/v1",
        llm_api_key="planner-key",
        llm_model_id="planner",
    )
    with pytest.raises(ValueError, match="EXTRACTION_BASE_URL"):
        settings.validate_runtime()


def test_explicit_extraction_credentials_do_not_configure_planner(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        app_env="test",
        app_data_dir=tmp_path,
        knowledge_worker_enabled=True,
        extraction_base_url="https://extract.example/v1",
        extraction_api_key="extract-key",
        extraction_model_id="extract-model",
        llm_base_url="",
        llm_api_key="",
        llm_model_id="",
        openai_api_key="",
    )
    warnings = settings.validate_runtime()
    assert any("行程生成" in warning for warning in warnings)
    summary = safe_config_summary(settings)
    assert summary["extraction_configured"] is True
    assert summary["llm_configured"] is False


def test_extraction_defaults_bound_cost() -> None:
    settings = Settings(_env_file=None)
    assert settings.extraction_thinking_mode == "disabled"
    assert settings.extraction_timeout == 120
    assert settings.extraction_max_output_tokens == 16384


def test_safe_summary_does_not_contain_secrets(tmp_path: Path) -> None:
    password = "do-not-log-this-password"
    api_key = "do-not-log-this-key"
    settings = Settings(
        _env_file=None,
        app_env="production",
        app_access_password=password,
        amap_api_key=api_key,
        app_data_dir=tmp_path,
    )
    rendered = repr(safe_config_summary(settings))
    assert password not in rendered
    assert api_key not in rendered
    assert "secret" not in rendered.lower()


def test_safe_summary_does_not_expose_extraction_identity_or_endpoint() -> None:
    endpoint = "https://private-extraction.example/v1"
    model = "private-extraction-model"
    api_key = "private-extraction-key"
    settings = Settings(
        _env_file=None,
        extraction_base_url=endpoint,
        extraction_api_key=api_key,
        extraction_model_id=model,
    )
    rendered = repr(safe_config_summary(settings))
    assert endpoint not in rendered
    assert model not in rendered
    assert api_key not in rendered


def test_ocr_fallback_requires_distinct_primary_channel() -> None:
    missing_primary = Settings(_env_file=None, ocr_fallback_model_id="fallback")
    with pytest.raises(ValueError, match="OCR_FALLBACK_MODEL_ID"):
        missing_primary.validate_runtime()

    same_model = Settings(
        _env_file=None,
        ocr_base_url="https://ocr.example/v1",
        ocr_api_key="ocr-key",
        ocr_model_id="same-model",
        ocr_fallback_model_id="same-model",
    )
    with pytest.raises(ValueError, match="不能与 OCR_MODEL_ID 相同"):
        same_model.validate_runtime()


def test_safe_summary_reports_only_ocr_capability_booleans() -> None:
    settings = Settings(
        _env_file=None,
        ocr_base_url="https://private-ocr.example/v1",
        ocr_api_key="private-ocr-key",
        ocr_model_id="primary-private-model",
        ocr_fallback_model_id="fallback-private-model",
    )
    summary = safe_config_summary(settings)
    assert summary["ocr_configured"] is True
    assert summary["ocr_fallback_configured"] is True
    rendered = repr(summary)
    assert "private-ocr" not in rendered
    assert "private-model" not in rendered


def test_hotel_defaults_match_fixed_decision_contract(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, app_env="test", app_data_dir=tmp_path)
    assert settings.hotel_enabled is False
    assert settings.hotel_enable_image_upload is False
    assert settings.hotel_snapshot_ttl_hours == 24
    assert settings.hotel_metro_walk_max_meters == 1000
    assert settings.hotel_new_window_years == 2
    assert settings.hotel_chain_window_years == 3
    assert settings.hotel_new_maturity_days == 90
    assert settings.hotel_snapshot_max_offers == 40
    assert settings.hotel_price_advantage_ratio == 0.15
    assert settings.hotel_commute_advantage_ratio == 0.20
    assert settings.hotel_area_commute_slack_ratio == 0.15


def test_production_hotel_image_upload_requires_ocr(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("ok", encoding="utf-8")
    settings = Settings(
        _env_file=None,
        app_env="production",
        app_access_password="secret",
        app_data_dir=tmp_path,
        app_frontend_dist=dist,
        hotel_enabled=True,
        hotel_enable_image_upload=True,
        knowledge_enable_image_upload=False,
        ocr_model_id="",
    )
    with pytest.raises(ValueError, match="OCR_BASE_URL"):
        settings.validate_runtime()


def test_chain_newness_window_cannot_be_stricter_than_general_window(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        app_env="test",
        app_data_dir=tmp_path,
        hotel_new_window_years=3,
        hotel_chain_window_years=2,
    )
    with pytest.raises(ValueError, match="HOTEL_CHAIN_WINDOW_YEARS"):
        settings.validate_runtime()


def test_hotel_list_defaults_and_runtime_dependencies(tmp_path: Path) -> None:
    defaults = Settings(_env_file=None, app_env="test", app_data_dir=tmp_path)
    assert (defaults.hotel_list_tile_height_px, defaults.hotel_list_tile_overlap_px) == (1600, 320)
    assert (defaults.hotel_shortlist_core_count, defaults.hotel_shortlist_max_candidates, defaults.hotel_detail_min_complete) == (3, 5, 3)
    invalid = Settings(_env_file=None, app_env="test", app_data_dir=tmp_path, hotel_list_enabled=True)
    with pytest.raises(ValueError, match="HOTEL_ENABLED"):
        invalid.validate_runtime()


def test_hotel_list_overlap_and_safe_summary_are_bounded(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None, app_env="test", app_data_dir=tmp_path,
        hotel_list_tile_height_px=800, hotel_list_tile_overlap_px=400,
    )
    with pytest.raises(ValueError, match="一半"):
        settings.validate_runtime()
    summary = safe_config_summary(Settings(_env_file=None, hotel_list_enabled=False))
    assert summary["hotel_list_enabled"] is False
    assert summary["hotel_list_max_tiles"] == 48
