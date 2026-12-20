"""Thin skeleton-first hotel workflow facade."""

from datetime import datetime
from hashlib import sha256
import re
from fastapi import APIRouter, File, Form, Header, HTTPException, Request, UploadFile
from pydantic import BaseModel, ConfigDict, Field

from ...repositories.hotel_session_repository import HotelSessionError
from ...repositories.hotel_list_repository import HotelListError
from ...models.hotel_lists import HotelRankingPreference
from .hotel_uploads import image_upload_error_message, read_bounded_image

router = APIRouter(tags=["酒店薄流程"])
KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")


class EmptyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AreaSelectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    area_id: str
    expected_area_id: str | None


class NameListRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    names: list[str] = Field(min_length=1, max_length=100)
    expected_digest: str = Field(min_length=64, max_length=64)


class ConfirmNamesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_digest: str = Field(min_length=64, max_length=64)


class RetryEnrichmentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_digest: str = Field(min_length=64, max_length=64)


class FinalHotelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    selection_token: str = Field(min_length=1, max_length=300)
    expected_shortlist_id: str = Field(min_length=1, max_length=100)
    expected_digest: str = Field(min_length=64, max_length=64)


def _enabled(request: Request) -> None:
    settings = request.app.state.settings
    if not settings.hotel_thin_flow_enabled:
        raise HTTPException(status_code=404, detail={"error_code": "hotel_thin_flow_disabled"})


def _key(value: str | None) -> str:
    if not value or not KEY_RE.fullmatch(value):
        raise HTTPException(status_code=400, detail={"error_code": "invalid_idempotency_key"})
    return value


def _domain_error(exc: Exception) -> None:
    code = getattr(exc, "code", "hotel_thin_flow_failed")
    status = 413 if code == "image_too_large" else 404 if code in {"trip_not_found", "hotel_session_not_found", "hotel_area_not_found", "hotel_list_batch_not_found"} else 409 if "conflict" in code or code in {"hotel_session_stale", "hotel_area_locked", "hotel_final_selection_stale", "hotel_area_context_stale", "hotel_selection_token_invalid", "thin_enrichment_finalized"} else 400
    messages = {
        "trip_not_found": "行程不存在", "hotel_session_not_found": "酒店流程不存在",
        "hotel_area_not_found": "住宿区域不存在", "hotel_list_batch_not_found": "酒店列表不存在",
        "hotel_area_required": "请先选择住宿区域", "hotel_session_stale": "酒店流程已过期，请从当前行程重新开始",
        "hotel_name_list_conflict": "名称清单已变化，请刷新后重试",
        "hotel_list_upload_conflict": "该上传幂等键已用于另一组截图",
        "hotel_shortlist_conflict": "酒店短名单已变化，请刷新后重试",
        "hotel_selection_token_invalid": "酒店选择已不在当前短名单中",
        "hotel_final_selection_stale": "酒店名称或 enrichment 结果已变化，请刷新",
        "hotel_final_selection_conflict": "最终酒店已经选择，请刷新",
        "thin_enrichment_finalized": "最终酒店或行程已经确认，不能重试酒店核查",
        "thin_enrichment_retry_conflict": "已有另一项酒店重试正在进行",
        "restaurant_recovery_unavailable": "餐食恢复功能暂时不可用",
        "restaurant_recovery_hotel_missing": "最终酒店尚未写入行程",
        "hotel_shortlist_invalid": "当前酒店短名单不可选择",
        "idempotency_conflict": "幂等键已用于另一酒店选择",
        "hotel_area_locked": "酒店列表已上传，住宿区域不能再修改",
        "hotel_area_context_stale": "住宿区域与酒店列表上下文不一致",
        "hotel_strategy_context_invalid": "住宿策略与已接受区域不一致",
        "hotel_strategy_context_stale": "住宿策略已变化，请刷新后重试",
    }
    message = image_upload_error_message(code) or messages.get(code, "酒店流程操作失败")
    raise HTTPException(status_code=status, detail={"error_code": code, "message": message}) from exc


@router.post("/trips/{trip_id}/hotel-flow", status_code=201)
def create_flow(
    trip_id: str,
    request: Request,
    payload: EmptyRequest | None = None,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    _enabled(request)
    key = _key(idempotency_key)
    try:
        created = request.app.state.hotel_thin_flow_service.create(
            trip_id, idempotency_key=key
        )
    except Exception as exc:
        _domain_error(exc)
    return {
        "session_id": created.session_id,
        "trip_id": created.trip_id,
        "trip_version_id": created.trip_version_id,
        "status": created.status,
        "reused": created.reused,
    }


@router.get("/hotel-flow/{session_id}")
def get_flow(session_id: str, request: Request):
    _enabled(request)
    try:
        result = request.app.state.hotel_thin_flow_service.detail(session_id)
    except Exception as exc:
        _domain_error(exc)
    if result is None:
        raise HTTPException(status_code=404, detail={"error_code": "hotel_session_not_found"})
    return result


@router.post("/hotel-flow/{session_id}/retry-meals", status_code=202)
def retry_meals(session_id: str, request: Request, payload: EmptyRequest | None = None):
    _enabled(request)
    try:
        return request.app.state.hotel_thin_flow_service.retry_meals(session_id)
    except Exception as exc:
        _domain_error(exc)


@router.post("/hotel-flow/{session_id}/area-selection")
def select_area(session_id: str, payload: AreaSelectionRequest, request: Request,
                idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
    _enabled(request)
    _key(idempotency_key)
    try:
        return request.app.state.hotel_thin_flow_service.select_area(
            session_id, payload.area_id, expected_area_id=payload.expected_area_id
        )
    except Exception as exc:
        _domain_error(exc)


@router.post("/hotel-flow/{session_id}/list-images", status_code=202)
async def upload_list_images(
    session_id: str,
    request: Request,
    files: list[UploadFile] = File(...),
    source_platform: str = Form(...),
    captured_at: str = Form(...),
    ranking_preference: HotelRankingPreference | None = Form(default=None),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    _enabled(request)
    _key(idempotency_key)
    form = await request.form()
    unexpected = set(form.keys()) - {"files", "source_platform", "captured_at", "ranking_preference"}
    if unexpected:
        raise HTTPException(status_code=422, detail={"error_code": "thin_upload_context_forbidden"})
    if source_platform not in {"ctrip", "meituan", "fliggy"}:
        raise HTTPException(status_code=422, detail={"error_code": "invalid_source_platform"})
    if not 1 <= len(files) <= 3:
        raise HTTPException(status_code=422, detail={"error_code": "invalid_image_count"})
    try:
        context = request.app.state.hotel_thin_flow_service.list_context(
            session_id, ranking_preference=ranking_preference or "balanced",
        )
        captured = datetime.fromisoformat(captured_at)
        if captured.tzinfo is None or captured.utcoffset() is None:
            raise HotelListError("hotel_capture_timezone_required", "截图时间必须包含时区")
        uploads = [
            await read_bounded_image(file, request.app.state.settings.hotel_image_max_bytes)
            for file in files
        ]
        result = request.app.state.hotel_list_repository.create_thin_images(
            session_id, uploads, context=context, source_platform=source_platform,
            captured_at=captured,
            idempotency_key=idempotency_key,
            allow_legacy_replay=ranking_preference is None,
        )
        return {"batch_id": result.batch_id, "status": "received", "reused": result.reused}
    except Exception as exc:
        _domain_error(exc)


def _batch_for_session(request: Request, session_id: str) -> str:
    with request.app.state.database.connect() as connection:
        row = connection.execute(
            "SELECT id FROM hotel_list_batches WHERE session_id=? AND deleted_at IS NULL ORDER BY created_at DESC LIMIT 1",
            (session_id,),
        ).fetchone()
    if row is None:
        raise HotelListError("hotel_list_batch_not_found", "酒店列表批次不存在")
    return row["id"]


@router.patch("/hotel-flow/{session_id}/names")
def edit_names(session_id: str, payload: NameListRequest, request: Request,
               idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
    _enabled(request)
    _key(idempotency_key)
    try:
        request.app.state.hotel_thin_flow_service.assert_current(session_id)
        batch_id = _batch_for_session(request, session_id)
        names, digest = request.app.state.hotel_list_repository.edit_thin_names(
            batch_id, payload.names, expected_digest=payload.expected_digest
        )
        return {"session_id": session_id, "names": names, "digest": digest}
    except Exception as exc:
        _domain_error(exc)


@router.post("/hotel-flow/{session_id}/confirm-names")
def confirm_names(
    session_id: str,
    payload: ConfirmNamesRequest,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    _enabled(request)
    _key(idempotency_key)
    try:
        request.app.state.hotel_thin_flow_service.assert_current(session_id)
        batch_id = _batch_for_session(request, session_id)
        digest, reused = request.app.state.hotel_list_repository.confirm_thin_names(
            batch_id, expected_digest=payload.expected_digest
        )
        return {"session_id": session_id, "batch_id": batch_id,
                "digest": digest, "reused": reused,
                "stage": "names_confirmed_waiting_enrichment"}
    except Exception as exc:
        _domain_error(exc)


@router.post("/hotel-flow/{session_id}/retry-enrichment")
def retry_enrichment(
    session_id: str,
    payload: RetryEnrichmentRequest,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    _enabled(request)
    key = _key(idempotency_key)
    try:
        request.app.state.hotel_thin_flow_service.assert_current(session_id)
        batch_id = _batch_for_session(request, session_id)
        digest, job_id, reused = request.app.state.hotel_list_repository.retry_thin_enrichment(
            batch_id,
            expected_digest=payload.expected_digest,
            idempotency_key_hash=sha256(key.encode("utf-8")).hexdigest(),
        )
        return {
            "session_id": session_id,
            "batch_id": batch_id,
            "digest": digest,
            "job_id": job_id,
            "reused": reused,
            "stage": "enrichment_processing",
        }
    except Exception as exc:
        _domain_error(exc)


@router.post("/hotel-flow/{session_id}/final-hotel", status_code=202)
def final_hotel(
    session_id: str,
    payload: FinalHotelRequest,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    _enabled(request)
    key = _key(idempotency_key)
    try:
        return request.app.state.hotel_thin_flow_service.select_final_hotel(
            session_id,
            selection_token=payload.selection_token,
            expected_shortlist_id=payload.expected_shortlist_id,
            expected_digest=payload.expected_digest,
            idempotency_key=key,
        )
    except Exception as exc:
        _domain_error(exc)
