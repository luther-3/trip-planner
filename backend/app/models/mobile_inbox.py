"""Strict M3 mobile draft submission, receipt, and processing-state contracts."""

from datetime import datetime
import re
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr, field_validator, model_validator


MAX_IMAGE_COUNT = 4
MAX_HOTEL_IMAGE_COUNT = 3
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_TOTAL_IMAGE_BYTES = 16 * 1024 * 1024
MAX_IMAGE_PIXELS = 25_000_000
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_RAW_BODY_BYTES = 24 * 1024 * 1024
MAX_TEXT_CHARS = 200_000
MAX_SAFE_INTEGER = 9_007_199_254_740_991
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_ISO_TIMESTAMP = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _schema_one(value: object) -> object:
    if type(value) is not int or value != 1:
        raise ValueError("schema_version_must_be_integer_one")
    return value


def _canonical_uuid(value: object) -> object:
    if not isinstance(value, str):
        raise ValueError("uuid_must_be_string")
    try:
        parsed = UUID(value)
    except (TypeError, ValueError, AttributeError):
        raise ValueError("uuid_invalid") from None
    if str(parsed) != value:
        raise ValueError("uuid_must_be_canonical_lowercase")
    return parsed


def _timestamp_string(value: object) -> object:
    if not isinstance(value, str) or not _ISO_TIMESTAMP.fullmatch(value):
        raise ValueError("timestamp_must_be_iso_string")
    return value


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp_requires_timezone")
    return value


class MobileInboxImageMeta(_StrictModel):
    asset_id: UUID
    sha256: StrictStr = Field(pattern=_SHA256.pattern)
    byte_size: StrictInt = Field(gt=0, le=MAX_IMAGE_BYTES)
    mime_type: Literal["image/jpeg", "image/png", "image/webp"]
    pixel_width: StrictInt = Field(gt=0)
    pixel_height: StrictInt = Field(gt=0)

    _asset_uuid = field_validator("asset_id", mode="before")(_canonical_uuid)

    @model_validator(mode="after")
    def validate_image_limits(self):
        if self.pixel_width * self.pixel_height > MAX_IMAGE_PIXELS:
            raise ValueError("image_pixels_exceeded")
        return self


class MobileInboxKnowledgeContext(_StrictModel):
    city_hint: StrictStr | None = Field(max_length=100)
    source_url: StrictStr | None = Field(max_length=2048)
    user_note: StrictStr | None = Field(max_length=2000)

    @field_validator("source_url")
    @classmethod
    def validate_source_url(cls, value: str | None) -> str | None:
        if value is None:
            return value
        from urllib.parse import urlsplit

        try:
            parsed = urlsplit(value)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                raise ValueError
            if parsed.username is not None or parsed.password is not None:
                raise ValueError
            _ = parsed.port
        except (ValueError, UnicodeError):
            raise ValueError("source_url_invalid") from None
        return value


class MobileInboxHotelContext(_StrictModel):
    session_id: UUID
    trip_id: UUID
    trip_version_id: UUID
    plan_hash: StrictStr = Field(pattern=_SHA256.pattern)
    area_id: UUID
    context_hash: StrictStr = Field(pattern=_SHA256.pattern)
    source_platform: Literal["ctrip", "meituan", "fliggy"]
    captured_at: datetime

    _uuid_fields = field_validator(
        "session_id", "trip_id", "trip_version_id", "area_id", mode="before"
    )(_canonical_uuid)
    _captured_at_string = field_validator("captured_at", mode="before")(_timestamp_string)
    _captured_at_aware = field_validator("captured_at")(_aware)


class MobileInboxManifest(_StrictModel):
    schema_version: StrictInt
    draft_id: UUID
    server_id: UUID
    purpose: Literal["knowledge_text", "knowledge_images", "hotel_list"]
    created_at: datetime
    text: StrictStr | None = Field(max_length=MAX_TEXT_CHARS)
    images: list[MobileInboxImageMeta] = Field(max_length=MAX_IMAGE_COUNT)
    knowledge: MobileInboxKnowledgeContext | None
    hotel: MobileInboxHotelContext | None

    _schema_version = field_validator("schema_version", mode="before")(_schema_one)
    _uuid_fields = field_validator("draft_id", "server_id", mode="before")(_canonical_uuid)
    _created_at_string = field_validator("created_at", mode="before")(_timestamp_string)
    _created_at_aware = field_validator("created_at")(_aware)

    @model_validator(mode="after")
    def validate_shape_and_total(self):
        total = sum(image.byte_size for image in self.images)
        if total > MAX_TOTAL_IMAGE_BYTES:
            raise ValueError("image_total_too_large")
        if len({image.asset_id for image in self.images}) != len(self.images):
            raise ValueError("image_asset_id_duplicate")
        if self.purpose == "knowledge_text":
            if self.text is None or not self.text.strip() or self.images or self.knowledge is None or self.hotel is not None:
                raise ValueError("knowledge_text_shape_invalid")
        elif self.purpose == "knowledge_images":
            if self.text is not None or not self.images or self.knowledge is None or self.hotel is not None:
                raise ValueError("knowledge_images_shape_invalid")
        else:
            if len(self.images) > MAX_HOTEL_IMAGE_COUNT:
                raise ValueError("image_count_exceeded")
            if self.text is not None or not self.images or self.hotel is None or self.knowledge is not None:
                raise ValueError("hotel_list_shape_invalid")
        return self


class MobileInboxImageData(_StrictModel):
    asset_id: UUID
    data_base64: StrictStr

    _asset_uuid = field_validator("asset_id", mode="before")(_canonical_uuid)


class MobileInboxSubmission(_StrictModel):
    schema_version: StrictInt
    manifest_json: StrictStr
    manifest_sha256: StrictStr = Field(pattern=_SHA256.pattern)
    images: list[MobileInboxImageData] = Field(max_length=MAX_IMAGE_COUNT)

    _schema_version = field_validator("schema_version", mode="before")(_schema_one)

    @field_validator("manifest_json")
    @classmethod
    def validate_manifest_size(cls, value: str) -> str:
        if len(value.encode("utf-8")) > MAX_MANIFEST_BYTES:
            raise ValueError("manifest_too_large")
        return value


class MobileInboxReceipt(_StrictModel):
    schema_version: Literal[1]
    receipt_id: UUID
    server_id: UUID
    draft_id: UUID
    manifest_sha256: StrictStr = Field(pattern=_SHA256.pattern)
    purpose: Literal["knowledge_text", "knowledge_images", "hotel_list"]
    target_kind: Literal["knowledge_item", "hotel_list_batch"]
    target_id: UUID
    initial_job_id: UUID
    received_at: datetime
    status: Literal["received"]

    _uuid_fields = field_validator(
        "receipt_id", "server_id", "draft_id", "target_id", "initial_job_id", mode="before"
    )(_canonical_uuid)
    _received_at_string = field_validator("received_at", mode="before")(_timestamp_string)
    _received_at_aware = field_validator("received_at")(_aware)


class MobileInboxDraftStatus(_StrictModel):
    schema_version: Literal[1]
    receipt: MobileInboxReceipt
    checked_at: datetime
    processing_state: Literal[
        "queued", "processing", "needs_review", "succeeded", "failed", "deleted", "unknown"
    ]
    message: StrictStr

    _checked_at_string = field_validator("checked_at", mode="before")(_timestamp_string)
    _checked_at_aware = field_validator("checked_at")(_aware)


class MobileInboxImageLimits(_StrictModel):
    max_count: StrictInt = Field(ge=0, le=MAX_IMAGE_COUNT)
    max_bytes: StrictInt = Field(ge=1, le=MAX_IMAGE_BYTES)
    max_pixels: StrictInt = Field(ge=1, le=MAX_IMAGE_PIXELS)
    max_total_bytes: StrictInt = Field(ge=0, le=MAX_TOTAL_IMAGE_BYTES)


class MobileInboxHotelTarget(_StrictModel):
    session_id: UUID
    trip_id: UUID
    trip_version_id: UUID
    plan_hash: StrictStr = Field(pattern=_SHA256.pattern)
    area_id: UUID
    context_hash: StrictStr = Field(pattern=_SHA256.pattern)
    city: StrictStr
    area_name: StrictStr
    strategy_label: StrictStr

    _uuid_fields = field_validator(
        "session_id", "trip_id", "trip_version_id", "area_id", mode="before"
    )(_canonical_uuid)


class MobileInboxOptions(_StrictModel):
    schema_version: Literal[1]
    server_id: UUID
    knowledge_images_enabled: StrictBool
    hotel_images_enabled: StrictBool
    knowledge_limits: MobileInboxImageLimits
    hotel_limits: MobileInboxImageLimits
    hotel_targets: list[MobileInboxHotelTarget] = Field(max_length=50)
