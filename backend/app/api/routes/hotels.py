"""Authenticated hotel search, import, evidence, and decision endpoints."""

from datetime import datetime
from hashlib import sha256
import json
import re

from fastapi import APIRouter, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ...adapters.audit.official_fact_extract import extract_hotel_official_facts
from ...models.hotels import EvidenceSourceKind, HotelSearchContext
from ...repositories.hotel_decision_repository import HotelDecisionError
from ...repositories.hotel_import_repository import HotelImportError
from ...repositories.hotel_property_repository import (
    HotelPropertyError,
    sanitize_public_url,
)
from ...repositories.hotel_session_repository import HotelSessionError
from ...services.hotel_detail_service import HotelDetailError
from ...storage.image_storage import ImageStorageError
from .hotel_uploads import ensure_image_count, image_upload_error_message, read_bounded_image


router = APIRouter(tags=["酒店决策"])
KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")


class StrictRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class HotelSessionRequest(HotelSearchContext):
    trip_version_id: str | None = None


class HotelTextImportRequest(StrictRequest):
    text: str = Field(min_length=1)
    source_platform: str = Field(min_length=1, max_length=100)
    captured_at: datetime
    source_url: str | None = None
    purpose: str = Field(default="main", pattern=r"^(main|departure)$")

    @field_validator("captured_at")
    @classmethod
    def captured_at_requires_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("captured_at must include timezone")
        return value


class ConfirmOffer(StrictRequest):
    draft_index: int = Field(ge=0)
    include: bool
    hotel_name: str = Field(min_length=1, max_length=300)
    address: str | None = Field(default=None, max_length=500)
    displayed_price_minor: int = Field(gt=0)
    price_scope: str = Field(pattern=r"^(per_room_per_night|all_rooms_per_night|stay_total_all_rooms)$")
    tax_status: str = Field(pattern=r"^(included|excluded|unknown)$")
    availability: str = Field(pattern=r"^(available|unavailable|unknown)$")
    source_offer_ref: str | None = Field(default=None, max_length=300)
    room_name: str | None = Field(default=None, max_length=300)


class ConfirmRequest(StrictRequest):
    expected_artifact_id: str
    offers: list[ConfirmOffer]


class AreaOverride(StrictRequest):
    name: str = Field(min_length=1, max_length=100)
    longitude: float = Field(ge=-180, le=180)
    latitude: float = Field(ge=-90, le=90)
    radius_meters: int = Field(default=1500, gt=0, le=10000)


class DecisionRequest(StrictRequest):
    confirmed_import_ids: list[str]
    accepted_area_ids: list[str] = Field(default_factory=list)
    area_overrides: list[AreaOverride] = Field(default_factory=list, max_length=3)
    include_departure_calculation: bool = False


class EvidenceRequest(StrictRequest):
    text: str = Field(min_length=1, max_length=20000)
    source_url: str | None = None
    source_platform: str | None = Field(default=None, max_length=100)
    evidence_type: str = Field(pattern=r"^(opening_date|brand_id)$")


class ResolveReviewRequest(StrictRequest):
    expected_updated_at: str
    selected_evidence_id: str | None = None
    provider: str | None = None
    source_property_id: str | None = None
    longitude: float | None = Field(default=None, ge=-180, le=180)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    amap_poi_id: str | None = Field(default=None, max_length=100)


def _enabled(request: Request) -> None:
    if not request.app.state.settings.hotel_enabled:
        raise HTTPException(status_code=503, detail={"error_code": "hotel_not_enabled"})


def _idempotency(value: str | None) -> str:
    if not value or not KEY_RE.fullmatch(value):
        raise HTTPException(status_code=400, detail={"error_code": "invalid_idempotency_key"})
    return value


def _raise_domain(exc: Exception) -> None:
    code = getattr(exc, "code", "hotel_pipeline_failed")
    image_message = image_upload_error_message(code)
    detail = {"error_code": code}
    if image_message:
        detail["message"] = image_message
    status_override = 413 if code == "image_too_large" else None
    if code in {
        "hotel_session_not_found", "hotel_import_not_found", "hotel_property_not_found",
        "hotel_decision_not_found", "trip_not_found",
    }:
        raise HTTPException(status_code=404, detail=detail) from exc
    if code in {
        "hotel_session_conflict", "hotel_confirmation_conflict", "hotel_artifact_conflict",
        "hotel_review_conflict", "hotel_session_terminal", "hotel_decision_terminal",
    }:
        raise HTTPException(status_code=409, detail=detail) from exc
    raise HTTPException(status_code=status_override or 400, detail=detail) from exc


@router.post("/trips/{trip_id}/hotel-sessions", status_code=202)
def create_session(
    trip_id: str,
    payload: HotelSessionRequest,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    _enabled(request)
    key = _idempotency(idempotency_key)
    data = payload.model_dump(exclude={"trip_version_id"})
    try:
        created = request.app.state.hotel_session_repository.create(
            trip_id,
            HotelSearchContext.model_validate(data),
            idempotency_key=key,
            trip_version_id=payload.trip_version_id,
            config_snapshot=request.app.state.hotel_config_snapshot,
        )
    except (HotelSessionError, ValueError) as exc:
        _raise_domain(exc)
    return {
        "session_id": created.session_id,
        "trip_id": created.trip_id,
        "trip_version_id": created.trip_version_id,
        "status": created.status,
        "reused": created.reused,
        "status_url": f"/api/hotel-sessions/{created.session_id}",
    }


@router.get("/hotel-sessions/{session_id}")
def get_session(session_id: str, request: Request):
    _enabled(request)
    result = request.app.state.hotel_session_repository.get_detail(session_id)
    if result is None:
        raise HTTPException(status_code=404, detail={"error_code": "hotel_session_not_found"})
    result["capabilities"] = {
        "text_import": True,
        "image_import": request.app.state.settings.hotel_enable_image_upload,
    }
    return result


@router.post("/hotel-sessions/{session_id}/cancel")
def cancel_session(session_id: str, request: Request):
    _enabled(request)
    try:
        if not request.app.state.hotel_session_repository.request_cancel(session_id):
            raise HTTPException(status_code=404, detail={"error_code": "hotel_session_not_found"})
    except HotelSessionError as exc:
        _raise_domain(exc)
    return {"session_id": session_id, "cancel_requested": True}


@router.post("/hotel-sessions/{session_id}/imports/text", status_code=202)
def create_text_import(session_id: str, payload: HotelTextImportRequest, request: Request):
    _enabled(request)
    try:
        created = request.app.state.hotel_import_repository.create_text(
            session_id,
            payload.text,
            purpose=payload.purpose,
            source_platform=payload.source_platform,
            captured_at=payload.captured_at,
            source_url=sanitize_public_url(payload.source_url),
        )
    except (HotelImportError, HotelPropertyError) as exc:
        _raise_domain(exc)
    return {
        "import_id": created.import_id,
        "status": created.status,
        "reused": created.reused,
        "status_url": f"/api/hotel-imports/{created.import_id}",
    }


@router.post("/hotel-sessions/{session_id}/imports/images", status_code=202)
async def create_image_import(
    session_id: str,
    request: Request,
    files: list[UploadFile] = File(...),
    source_platform: str = Form(...),
    captured_at: datetime = Form(...),
    source_url: str | None = Form(default=None),
    purpose: str = Form(default="main"),
):
    _enabled(request)
    settings = request.app.state.settings
    if not settings.hotel_enable_image_upload:
        raise HTTPException(status_code=503, detail={"error_code": "hotel_image_upload_disabled"})
    if purpose not in {"main", "departure"}:
        raise HTTPException(status_code=400, detail={"error_code": "hotel_import_invalid"})
    if captured_at.tzinfo is None or captured_at.utcoffset() is None:
        raise HTTPException(status_code=400, detail={"error_code": "hotel_import_invalid"})
    try:
        ensure_image_count(len(files), settings.hotel_image_max_count)
        uploads = [await read_bounded_image(file, settings.hotel_image_max_bytes) for file in files]
        created = request.app.state.hotel_import_repository.create_images(
            session_id,
            uploads,
            purpose=purpose,
            source_platform=source_platform,
            captured_at=captured_at,
            source_url=sanitize_public_url(source_url),
        )
    except (HotelImportError, HotelPropertyError, ImageStorageError) as exc:
        _raise_domain(exc)
    return {
        "import_id": created.import_id,
        "status": created.status,
        "reused": created.reused,
        "status_url": f"/api/hotel-imports/{created.import_id}",
    }


@router.get("/hotel-imports/{import_id}")
def get_import(import_id: str, request: Request):
    _enabled(request)
    result = request.app.state.hotel_import_repository.get_detail(import_id)
    if result is None:
        raise HTTPException(status_code=404, detail={"error_code": "hotel_import_not_found"})
    return result


@router.get("/hotel-imports/{import_id}/assets/{asset_id}")
def get_import_asset(import_id: str, asset_id: str, request: Request):
    _enabled(request)
    asset = request.app.state.hotel_import_repository.asset_path(import_id, asset_id)
    if asset is None:
        raise HTTPException(status_code=404, detail={"error_code": "hotel_import_not_found"})
    path, mime_type = asset
    return FileResponse(
        path,
        media_type=mime_type,
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.delete("/hotel-imports/{import_id}")
def recycle_import(import_id: str, request: Request):
    _enabled(request)
    purge_after = request.app.state.hotel_import_repository.recycle(
        import_id, recycle_days=request.app.state.settings.hotel_recycle_days
    )
    if purge_after is None:
        raise HTTPException(status_code=404, detail={"error_code": "hotel_import_not_found"})
    return {"import_id": import_id, "status": "recycled", "purge_after": purge_after}


@router.post("/hotel-imports/{import_id}/restore")
def restore_import(import_id: str, request: Request):
    _enabled(request)
    if not request.app.state.hotel_import_repository.restore(import_id):
        raise HTTPException(status_code=404, detail={"error_code": "hotel_import_not_found"})
    return {"import_id": import_id, "restored": True}


@router.post("/hotel-imports/{import_id}/confirm", status_code=201)
def confirm_import(
    import_id: str,
    payload: ConfirmRequest,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    _enabled(request)
    key = _idempotency(idempotency_key)
    try:
        with request.app.state.database.connect() as connection:
            linked=connection.execute("SELECT 1 FROM hotel_detail_links WHERE import_id=?",(import_id,)).fetchone() is not None
        service=request.app.state.hotel_detail_service if linked else request.app.state.hotel_import_repository
        result = service.confirm(import_id,expected_artifact_id=payload.expected_artifact_id,offers=[offer.model_dump() for offer in payload.offers],idempotency_key_hash=sha256(key.encode("utf-8")).hexdigest())
    except (HotelImportError, HotelDetailError) as exc:
        _raise_domain(exc)
    return result.__dict__


@router.post("/hotel-properties/{property_id}/evidence", status_code=202)
def add_evidence(
    property_id: str,
    payload: EvidenceRequest,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    _enabled(request)
    _idempotency(idempotency_key)
    page = type("UserEvidence", (), {"text": payload.text})()
    with request.app.state.database.connect() as connection:
        prop = connection.execute(
            "SELECT canonical_name FROM hotel_properties WHERE id=?", (property_id,)
        ).fetchone()
    if prop is None:
        raise HTTPException(status_code=404, detail={"error_code": "hotel_property_not_found"})
    facts = [
        fact for fact in extract_hotel_official_facts(page, property_name=prop["canonical_name"])
        if fact.field.value == payload.evidence_type
    ]
    if not facts:
        raise HTTPException(status_code=400, detail={"error_code": "hotel_evidence_invalid"})
    ids = []
    try:
        for fact in facts:
            ids.append(
                request.app.state.hotel_evidence_service.record_fact(
                    property_id,
                    field=fact.field,
                    value=fact.value,
                    precision=fact.precision,
                    source_kind=EvidenceSourceKind.USER_PASTE,
                    provider="local_user",
                    source_platform=payload.source_platform,
                    source_url=sanitize_public_url(payload.source_url),
                    title="用户粘贴证据",
                    excerpt=fact.excerpt,
                    entity_matched=False,
                )
            )
    except (HotelPropertyError, ValueError) as exc:
        _raise_domain(exc)
    return {"property_id": property_id, "evidence_ids": ids, "status": "candidate"}


@router.get("/hotel-properties/{property_id}/evidence")
def get_evidence(property_id: str, request: Request):
    _enabled(request)
    with request.app.state.database.connect() as connection:
        rows = [dict(row) for row in connection.execute(
            "SELECT id,field,value_json,precision,source_kind,provider,source_platform,source_url,title,excerpt,captured_at,valid_until,status FROM hotel_property_evidence WHERE property_id=? ORDER BY captured_at,id",
            (property_id,),
        )]
    if not rows:
        with request.app.state.database.connect() as connection:
            exists = connection.execute("SELECT 1 FROM hotel_properties WHERE id=?", (property_id,)).fetchone()
        if not exists:
            raise HTTPException(status_code=404, detail={"error_code": "hotel_property_not_found"})
    return {"property_id": property_id, "evidence": rows}


@router.get("/hotel-reviews")
def list_reviews(request: Request):
    _enabled(request)
    with request.app.state.database.connect() as connection:
        return [dict(row) for row in connection.execute(
            "SELECT * FROM hotel_review_issues WHERE status='open' ORDER BY created_at,id"
        )]


@router.post("/hotel-reviews/{issue_id}/resolve")
def resolve_review(issue_id: str, payload: ResolveReviewRequest, request: Request):
    _enabled(request)
    with request.app.state.database.connect() as connection:
        issue = connection.execute("SELECT * FROM hotel_review_issues WHERE id=?", (issue_id,)).fetchone()
    if issue is None:
        raise HTTPException(status_code=404, detail={"error_code": "hotel_review_not_found"})
    try:
        if issue["issue_kind"] == "evidence_conflict":
            if not payload.selected_evidence_id:
                raise HotelPropertyError("hotel_evidence_invalid", "必须选择证据")
            resolution_id = request.app.state.hotel_property_repository.resolve_evidence_conflict(
                issue_id,
                selected_evidence_id=payload.selected_evidence_id,
                expected_updated_at=payload.expected_updated_at,
            )
            return {"issue_id": issue_id, "resolution_evidence_id": resolution_id}
        details = json.loads(issue["details_json"])
        request.app.state.hotel_property_repository.resolve_property(
            issue["target_id"],
            expected_issue_id=issue_id,
            expected_updated_at=payload.expected_updated_at,
            provider=payload.provider or details.get("provider"),
            source_property_id=payload.source_property_id or details.get("source_offer_ref"),
            longitude=payload.longitude,
            latitude=payload.latitude,
            amap_poi_id=payload.amap_poi_id,
        )
        return {"issue_id": issue_id, "status": "resolved"}
    except HotelPropertyError as exc:
        _raise_domain(exc)


@router.post("/hotel-sessions/{session_id}/decisions", status_code=202)
def create_decision(
    session_id: str,
    payload: DecisionRequest,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    _enabled(request)
    key = _idempotency(idempotency_key)
    try:
        custom_ids = request.app.state.hotel_session_repository.add_custom_areas(
            session_id, [item.model_dump() for item in payload.area_overrides]
        ) if payload.area_overrides else []
        created = request.app.state.hotel_decision_repository.create(
            session_id,
            confirmed_import_ids=payload.confirmed_import_ids,
            accepted_area_ids=[*payload.accepted_area_ids, *custom_ids],
            include_departure_calculation=payload.include_departure_calculation,
            idempotency_key=key,
            config_snapshot=request.app.state.hotel_config_snapshot,
        )
    except (HotelDecisionError, HotelSessionError) as exc:
        _raise_domain(exc)
    return {
        "decision_id": created.decision_id,
        "trip_id": created.trip_id,
        "trip_version_id": created.trip_version_id,
        "status": created.status,
        "reused": created.reused,
        "status_url": f"/api/hotel-decisions/{created.decision_id}",
    }


@router.get("/hotel-decisions/{decision_id}")
def get_decision(decision_id: str, request: Request):
    _enabled(request)
    result = request.app.state.hotel_decision_repository.get_detail(decision_id)
    if result is None:
        raise HTTPException(status_code=404, detail={"error_code": "hotel_decision_not_found"})
    return result


@router.post("/hotel-decisions/{decision_id}/cancel")
def cancel_decision(decision_id: str, request: Request):
    _enabled(request)
    try:
        queued = request.app.state.hotel_decision_repository.request_cancel(decision_id)
        if not queued and request.app.state.hotel_decision_repository.get_detail(decision_id) is None:
            raise HTTPException(status_code=404, detail={"error_code": "hotel_decision_not_found"})
    except HotelDecisionError as exc:
        _raise_domain(exc)
    return {"decision_id": decision_id, "status": "cancelled" if queued else "running"}
