"""Application configuration with explicit development/production boundaries."""

from functools import lru_cache
import os
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parents[1]
PROJECT_DIR = BACKEND_DIR.parent
ENV_FILE = BACKEND_DIR / ".env"


def valid_access_password(value: str) -> bool:
    """Reject previously published examples, without normalizing the actual login secret."""
    return len(value) <= 1024 and value.strip().casefold() not in {
        "", "change-this-before-production", "一个足够长的共享密码",
    }


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    app_name: str = "行旅计划"
    app_version: str = "1.0.0"
    app_env: Literal["development", "production", "test"] = "development"
    app_access_password: str = ""
    mobile_enabled: bool = False
    app_session_days: int = Field(default=7, ge=1, le=365)
    app_data_dir: Path = BACKEND_DIR / "data"
    app_frontend_dist: Path = PROJECT_DIR / "frontend" / "dist"
    app_cookie_secure: bool = False
    app_enable_docs: bool = False

    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)
    cors_origins: str = (
        "http://localhost:5173,http://localhost:3000,"
        "http://127.0.0.1:5173,http://127.0.0.1:3000"
    )

    amap_api_key: str = ""
    # Browser JS API credentials are stored in the external desktop config.
    # The security code is intentionally never included in safe summaries.
    amap_web_js_key: str = ""
    amap_security_js_code: str = ""
    unsplash_access_key: str = ""
    unsplash_secret_key: str = ""
    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"
    openai_model: str = "gpt-4"
    llm_api_key: str = ""
    llm_base_url: str = ""
    llm_model_id: str = ""
    llm_timeout: int = Field(default=60, ge=1, le=600)
    # Two baseline calls (POI + weather) plus up to five bounded local
    # attraction name checks in batch 2. The cap remains a single-run total.
    planning_max_external_calls: int = Field(default=8, ge=1, le=20)
    knowledge_enable_image_upload: bool = False
    knowledge_storage_quota_mb: int = Field(default=2048, ge=1, le=102400)
    knowledge_image_max_bytes: int = Field(default=10485760, ge=1024)
    knowledge_image_max_count: int = Field(default=4, ge=1, le=4)
    knowledge_image_max_pixels: int = Field(default=25000000, ge=1)
    knowledge_recycle_days: int = Field(default=30, ge=1, le=365)
    knowledge_worker_poll_seconds: float = Field(default=2, gt=0, le=60)
    knowledge_worker_enabled: bool = False
    knowledge_job_lease_seconds: int = Field(default=300, ge=10, le=3600)
    knowledge_job_max_attempts: int = Field(default=3, ge=1, le=10)
    audit_enabled: bool = False
    readiness_enabled: bool = False
    readiness_default_check_lead_days: int = Field(default=7, ge=1, le=30)
    readiness_job_max_attempts: int = Field(default=2, ge=1, le=3)
    readiness_max_actions_per_run: int = Field(default=100, ge=1, le=500)
    readiness_user_action_limit: int = Field(default=100, ge=1, le=500)
    readiness_timezone: str = "Asia/Shanghai"
    restaurant_enabled: bool = False
    restaurant_max_recall: int = Field(default=30, ge=3, le=100)
    restaurant_max_anchors: int = Field(default=3, ge=3, le=3)
    restaurant_max_anchors_per_day: int = Field(default=1, ge=1, le=1)
    restaurant_flex_areas_per_day: int = Field(default=2, ge=1, le=2)
    restaurant_area_radius_meters: int = Field(default=800, ge=300, le=2000)
    restaurant_area_min_pois: int = Field(default=3, ge=1, le=20)
    # Lightweight meal options only perform bounded name existence checks;
    # unlike the legacy route/density worker they never need a large grid.
    restaurant_max_external_calls: int = Field(default=24, ge=1, le=24)
    restaurant_job_max_attempts: int = Field(default=2, ge=1, le=3)
    restaurant_poi_ttl_days: int = Field(default=30, ge=1, le=365)
    restaurant_dynamic_ttl_days: int = Field(default=7, ge=1, le=30)
    ticket_enabled: bool = False
    ticket_timezone: str = "Asia/Shanghai"
    ticket_default_check_lead_days: int = Field(default=7, ge=1, le=30)
    ticket_dynamic_ttl_days: int = Field(default=7, ge=1, le=30)
    ticket_max_external_calls: int = Field(default=60, ge=1, le=300)
    ticket_max_items_per_run: int = Field(default=100, ge=1, le=300)
    ticket_job_max_attempts: int = Field(default=2, ge=1, le=3)
    job_worker_enabled: bool | None = None
    audit_day_window_minutes: int = Field(default=600, ge=60, le=1440)
    audit_normal_load_minutes: int = Field(default=480, ge=1, le=1440)
    audit_blocking_load_minutes: int = Field(default=660, ge=1, le=1440)
    audit_walk_max_meters: int = Field(default=2000, ge=100, le=10000)
    audit_poi_ttl_days: int = Field(default=180, ge=1, le=3650)
    audit_hours_ttl_days: int = Field(default=7, ge=1, le=365)
    audit_temp_closure_ttl_hours: int = Field(default=24, ge=1, le=720)
    audit_route_cache_minutes: int = Field(default=15, ge=1, le=1440)
    audit_external_max_attempts: int = Field(default=2, ge=1, le=3)
    audit_job_max_attempts: int = Field(default=2, ge=1, le=3)
    audit_external_timeout_seconds: int = Field(default=15, ge=1, le=60)
    audit_fetch_max_bytes: int = Field(default=2097152, ge=1024, le=50 * 1024 * 1024)
    audit_fetch_max_redirects: int = Field(default=3, ge=0, le=5)
    audit_max_external_calls: int = Field(default=100, ge=1, le=1000)
    hotel_enabled: bool = False
    hotel_enable_image_upload: bool = False
    hotel_storage_quota_mb: int = Field(default=2048, ge=1, le=102400)
    hotel_image_max_bytes: int = Field(default=10485760, ge=1024)
    hotel_image_max_count: int = Field(default=4, ge=1, le=4)
    hotel_image_max_pixels: int = Field(default=25000000, ge=1)
    hotel_recycle_days: int = Field(default=30, ge=1, le=365)
    hotel_snapshot_ttl_hours: int = Field(default=24, ge=1, le=168)
    hotel_metro_walk_max_meters: int = Field(default=1000, ge=100, le=5000)
    hotel_new_window_years: int = Field(default=2, ge=1, le=10)
    hotel_chain_window_years: int = Field(default=3, ge=1, le=10)
    hotel_new_maturity_days: int = Field(default=90, ge=1, le=365)
    hotel_snapshot_max_offers: int = Field(default=40, ge=1, le=40)
    hotel_price_advantage_ratio: float = Field(default=0.15, gt=0, lt=1)
    hotel_commute_advantage_ratio: float = Field(default=0.20, gt=0, lt=1)
    hotel_area_commute_slack_ratio: float = Field(default=0.15, ge=0, lt=1)
    hotel_domestic_flight_buffer_minutes: int = Field(default=120, ge=0, le=1440)
    hotel_international_flight_buffer_minutes: int = Field(default=180, ge=0, le=1440)
    hotel_train_buffer_minutes: int = Field(default=60, ge=0, le=1440)
    hotel_route_cache_minutes: int = Field(default=15, ge=1, le=1440)
    hotel_max_external_calls: int = Field(default=300, ge=1, le=1000)
    hotel_job_max_attempts: int = Field(default=2, ge=1, le=3)
    hotel_brand_allowlist: str = "hanting,nihao,starway,orange,ji,citigo,crystal-orange,intercity,manxin"
    hotel_list_enabled: bool = False
    hotel_thin_flow_enabled: bool = False
    hotel_list_image_max_count: int = Field(default=3, ge=1, le=3)
    hotel_detail_image_max_count: int = Field(default=3, ge=1, le=3)
    hotel_list_tile_height_px: int = Field(default=1600, ge=800, le=4096)
    hotel_list_tile_overlap_px: int = Field(default=320, ge=0, le=1024)
    hotel_list_max_tiles: int = Field(default=48, ge=1, le=96)
    hotel_list_max_candidates: int = Field(default=60, ge=5, le=100)
    hotel_shortlist_max_candidates: int = Field(default=5, ge=5, le=5)
    hotel_shortlist_core_count: int = Field(default=3, ge=3, le=3)
    hotel_detail_min_complete: int = Field(default=3, ge=3, le=3)
    hotel_list_price_signal_ratio: float = Field(default=0.15, gt=0, lt=1)
    hotel_list_area_commute_slack_ratio: float = Field(default=0.15, ge=0, lt=1)
    hotel_trusted_opening_platforms: str = "ctrip,meituan,fliggy"
    public_search_provider: str = ""
    ocr_base_url: str = ""
    ocr_api_key: str = ""
    ocr_model_id: str = ""
    ocr_fallback_model_id: str = ""
    ocr_timeout: int = Field(default=120, ge=1, le=600)
    extraction_base_url: str = ""
    extraction_api_key: str = ""
    extraction_model_id: str = ""
    extraction_timeout: int = Field(default=120, ge=1, le=600)
    extraction_max_output_tokens: int = Field(default=16384, ge=1024, le=65536)
    extraction_thinking_mode: Literal["disabled", "enabled", "omit"] = "disabled"
    log_level: str = "INFO"

    @field_validator("app_data_dir", mode="before")
    @classmethod
    def resolve_data_dir(cls, value: str | Path) -> Path:
        path = Path(value)
        return path if path.is_absolute() else (BACKEND_DIR / path).resolve()

    @field_validator("app_frontend_dist", mode="before")
    @classmethod
    def resolve_frontend_dist(cls, value: str | Path) -> Path:
        path = Path(value)
        return path if path.is_absolute() else (PROJECT_DIR / path).resolve()

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"

    @property
    def docs_enabled(self) -> bool:
        return self.app_enable_docs and not self.is_production

    def get_cors_origins_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    def validate_runtime(self) -> list[str]:
        """Validate hard requirements and return non-fatal capability warnings."""
        errors: list[str] = []
        warnings: list[str] = []
        if (self.is_production or self.mobile_enabled or self.app_access_password) and not valid_access_password(
            self.app_access_password
        ):
            errors.append("APP_ACCESS_PASSWORD 必须为非空自定义密码，不能使用示例值或超过 1024 字符")
        if self.is_production and not (self.app_frontend_dist / "index.html").is_file():
            errors.append("production 模式缺少 frontend/dist/index.html，请先运行 npm run build")
        if self.knowledge_enable_image_upload or self.hotel_enable_image_upload:
            missing = [
                name
                for name, value in (
                    ("OCR_BASE_URL", self.ocr_base_url),
                    ("OCR_API_KEY", self.ocr_api_key),
                    ("OCR_MODEL_ID", self.ocr_model_id),
                )
                if not value
            ]
            if missing:
                errors.append("启用截图入口时必须显式配置 " + ", ".join(missing))
        if self.ocr_fallback_model_id:
            if not (self.ocr_base_url and self.ocr_api_key and self.ocr_model_id):
                errors.append("配置 OCR_FALLBACK_MODEL_ID 时必须同时配置 OCR_BASE_URL、OCR_API_KEY、OCR_MODEL_ID")
            elif self.ocr_fallback_model_id == self.ocr_model_id:
                errors.append("OCR_FALLBACK_MODEL_ID 不能与 OCR_MODEL_ID 相同")
        extraction_worker_enabled = self.knowledge_worker_enabled or (
            self.hotel_enabled and self.job_worker_enabled is not False
        )
        if extraction_worker_enabled:
            missing = [
                name
                for name, value in (
                    ("EXTRACTION_BASE_URL", self.extraction_base_url),
                    ("EXTRACTION_API_KEY", self.extraction_api_key),
                    ("EXTRACTION_MODEL_ID", self.extraction_model_id),
                )
                if not value
            ]
            if missing:
                errors.append("启用结构化抽取 Worker 时必须显式配置 " + ", ".join(missing))
        if self.audit_normal_load_minutes >= self.audit_blocking_load_minutes:
            errors.append("AUDIT_NORMAL_LOAD_MINUTES 必须小于 AUDIT_BLOCKING_LOAD_MINUTES")
        if self.audit_blocking_load_minutes > self.audit_day_window_minutes + 1440:
            errors.append("AUDIT_BLOCKING_LOAD_MINUTES 超出允许范围")
        if self.readiness_enabled and self.job_worker_enabled is False:
            errors.append("READINESS_ENABLED 要求共享 Worker 可用")
        if self.restaurant_enabled and self.job_worker_enabled is False:
            errors.append("RESTAURANT_ENABLED 要求共享 Worker 可用")
        if self.ticket_enabled and self.job_worker_enabled is False:
            errors.append("TICKET_ENABLED 要求共享 Worker 可用")
        if self.ticket_timezone != "Asia/Shanghai":
            errors.append("TICKET_TIMEZONE 必须固定为 Asia/Shanghai")
        if self.readiness_timezone != "Asia/Shanghai":
            errors.append("READINESS_TIMEZONE 必须固定为 Asia/Shanghai")
        else:
            try:
                ZoneInfo("Asia/Shanghai")
            except Exception:
                errors.append("READINESS_TIMEZONE 必须是有效时区")
        if self.hotel_chain_window_years < self.hotel_new_window_years:
            errors.append("HOTEL_CHAIN_WINDOW_YEARS 不得小于 HOTEL_NEW_WINDOW_YEARS")
        if self.hotel_list_tile_overlap_px * 2 >= self.hotel_list_tile_height_px:
            errors.append("HOTEL_LIST_TILE_OVERLAP_PX 必须小于切片高度的一半")
        if self.hotel_list_enabled:
            if not self.hotel_enabled:
                errors.append("HOTEL_LIST_ENABLED 要求 HOTEL_ENABLED=true")
            if self.job_worker_enabled is False:
                errors.append("HOTEL_LIST_ENABLED 要求共享 Worker 可用")
            if not (self.ocr_base_url and self.ocr_api_key and self.ocr_model_id):
                errors.append("HOTEL_LIST_ENABLED 要求完整 OCR_* 配置")
            if not (self.extraction_base_url and self.extraction_api_key and self.extraction_model_id):
                errors.append("HOTEL_LIST_ENABLED 要求完整 EXTRACTION_* 配置")
            if not self.amap_api_key:
                errors.append("HOTEL_LIST_ENABLED 要求 AMAP_API_KEY")
        if self.hotel_thin_flow_enabled:
            if not self.hotel_enabled:
                errors.append("HOTEL_THIN_FLOW_ENABLED 要求 HOTEL_ENABLED=true")
            if not self.hotel_list_enabled:
                errors.append("HOTEL_THIN_FLOW_ENABLED 要求 HOTEL_LIST_ENABLED=true，以复用列表任务管线")
            if self.job_worker_enabled is False:
                errors.append("HOTEL_THIN_FLOW_ENABLED 要求共享 Worker 可用")
            if not self.hotel_enable_image_upload:
                errors.append("HOTEL_THIN_FLOW_ENABLED 要求 HOTEL_ENABLE_IMAGE_UPLOAD=true，以复用列表 OCR")
            if not (self.ocr_base_url and self.ocr_api_key and self.ocr_model_id):
                errors.append("HOTEL_THIN_FLOW_ENABLED 要求完整 OCR_* 配置")
            if not (self.extraction_base_url and self.extraction_api_key and self.extraction_model_id):
                errors.append("HOTEL_THIN_FLOW_ENABLED 要求完整 EXTRACTION_* 配置")
            if not self.amap_api_key:
                errors.append("HOTEL_THIN_FLOW_ENABLED 要求 AMAP_API_KEY")
        if not self.amap_api_key:
            warnings.append("AMAP_API_KEY 未配置，地图与 POI 功能不可用")
        if not (self.llm_api_key or self.openai_api_key):
            warnings.append("LLM_API_KEY/OPENAI_API_KEY 未配置，行程生成功能不可用")
        if errors:
            raise ValueError("配置错误：\n" + "\n".join(f"- {item}" for item in errors))
        return warnings


@lru_cache
def get_settings() -> Settings:
    # Ordinary callers keep the backend/.env default. Desktop/source-mode
    # callers may select one explicit external file without relying on cwd.
    env_file = os.environ.get("TRIP_PLANNER_ENV_FILE") or ENV_FILE
    return Settings(_env_file=env_file)


def reset_settings_cache() -> None:
    """Used by tests after environment overrides."""
    get_settings.cache_clear()


def safe_config_summary(settings: Settings) -> dict[str, object]:
    """Return operational metadata without secret values or secret lengths."""
    return {
        "environment": settings.app_env,
        "listen": f"{settings.host}:{settings.port}",
        "data_dir": str(settings.app_data_dir),
        "docs_enabled": settings.docs_enabled,
        "mobile_enabled": settings.mobile_enabled,
        "amap_configured": bool(settings.amap_api_key),
        "llm_configured": bool(settings.llm_api_key or settings.openai_api_key),
        "knowledge_image_upload_enabled": settings.knowledge_enable_image_upload,
        "ocr_configured": bool(
            settings.ocr_base_url and settings.ocr_api_key and settings.ocr_model_id
        ),
        "ocr_fallback_configured": bool(settings.ocr_fallback_model_id),
        "extraction_configured": bool(
            settings.extraction_base_url
            and settings.extraction_api_key
            and settings.extraction_model_id
        ),
        "audit_enabled": settings.audit_enabled,
        "readiness_enabled": settings.readiness_enabled,
        "ticket_enabled": settings.ticket_enabled,
        "ticket_timezone": settings.ticket_timezone,
        "ticket_default_check_lead_days": settings.ticket_default_check_lead_days,
        "ticket_max_items_per_run": settings.ticket_max_items_per_run,
        "readiness_default_check_lead_days": settings.readiness_default_check_lead_days,
        "readiness_max_actions_per_run": settings.readiness_max_actions_per_run,
        "readiness_user_action_limit": settings.readiness_user_action_limit,
        "readiness_timezone": settings.readiness_timezone,
        "restaurant_enabled": settings.restaurant_enabled,
        "restaurant_max_recall": settings.restaurant_max_recall,
        "hotel_enabled": settings.hotel_enabled,
        "hotel_image_upload_enabled": settings.hotel_enable_image_upload,
        "hotel_list_enabled": settings.hotel_list_enabled,
        "hotel_thin_flow_enabled": settings.hotel_thin_flow_enabled,
        "hotel_list_tile_height_px": settings.hotel_list_tile_height_px,
        "hotel_list_tile_overlap_px": settings.hotel_list_tile_overlap_px,
        "hotel_list_max_tiles": settings.hotel_list_max_tiles,
        "public_search_configured": bool(settings.public_search_provider),
        "official_fact_extraction_configured": bool(settings.llm_api_key or settings.openai_api_key),
        "unsplash_configured": bool(settings.unsplash_access_key),
    }
