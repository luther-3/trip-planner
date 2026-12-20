"""Protected progressive hotel-list and shortlist endpoints."""

from datetime import datetime
from hashlib import sha256
import json

from fastapi import APIRouter, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from ...models.hotel_lists import HotelListQueryContext
from ...services.hotel_detail_service import HotelDetailError
from ...services.hotel_shortlist_service import HotelShortlistConflict
from ...repositories.hotel_list_repository import HotelListError
from .hotel_uploads import ensure_image_count, image_upload_error_message, read_bounded_image

router=APIRouter(tags=["酒店列表召回"])


class StrictRequest(BaseModel): model_config=ConfigDict(extra="forbid")
class PartialRequest(StrictRequest): expected_digest:str
class ConfirmShortlistRequest(StrictRequest): expected_digest:str
class ReplaceRequest(StrictRequest): replaced_entry_id:str; candidate_id:str; expected_digest:str; allow_protected:bool=False
class ResolveIssueRequest(StrictRequest): resolution:dict=Field(default_factory=dict); dismissed:bool=False; property_id:str|None=None
class DetailTextRequest(StrictRequest): text:str=Field(min_length=1); source_platform:str; captured_at:datetime


def _enabled(request):
    if not request.app.state.settings.hotel_list_enabled: raise HTTPException(503,detail={"error_code":"hotel_list_disabled"})
def _key(value):
    if not value or len(value)<8: raise HTTPException(400,detail={"error_code":"invalid_idempotency_key"})
    return value
def _raise(exc):
    code=getattr(exc,"code","hotel_list_failed")
    status=413 if code=="image_too_large" else 404 if code in {"hotel_list_issue_not_found"} or isinstance(exc,KeyError) else 409 if "conflict" in code or code in {"hotel_shortlist_protected_detail","hotel_list_partial_ack_required"} else 400
    detail={"error_code":code}
    image_message=image_upload_error_message(code)
    if image_message:
        detail["message"]=image_message
    elif code=="hotel_detail_image_count_exceeded":
        detail["message"]="详情最多上传三张图片"
    raise HTTPException(status,detail=detail) from exc


@router.post("/hotel-sessions/{session_id}/list-batches/images",status_code=202)
async def create_batch(session_id:str,request:Request,files:list[UploadFile]=File(...),query_context_json:str=Form(...),source_platform:str=Form(...),captured_at:str=Form(...)):
    _enabled(request)
    try:
        ensure_image_count(len(files), request.app.state.settings.hotel_list_image_max_count)
        context=HotelListQueryContext.model_validate_json(query_context_json)
        uploads=[await read_bounded_image(file, request.app.state.settings.hotel_image_max_bytes) for file in files]
        batch=request.app.state.hotel_list_repository.create_images(session_id,uploads,context=context,source_platform=source_platform,captured_at=datetime.fromisoformat(captured_at))
        return {"batch_id":batch,"status":"received"}
    except Exception as exc: _raise(exc)


@router.get("/hotel-list-batches/{batch_id}")
def batch_detail(batch_id:str,request:Request):
    _enabled(request)
    try: return request.app.state.hotel_list_repository.detail(batch_id)
    except Exception as exc: _raise(exc)


@router.get("/hotel-list-batches/{batch_id}/assets/{asset_id}")
def batch_asset(batch_id:str,asset_id:str,request:Request):
    _enabled(request)
    try: path,mime=request.app.state.hotel_list_repository.asset_path(batch_id,asset_id)
    except Exception as exc: _raise(exc)
    return FileResponse(path,media_type=mime,headers={"Cache-Control":"private, no-store"})


@router.get("/hotel-list-batches/{batch_id}/slices/{slice_id}/image")
def batch_slice_image(batch_id: str, slice_id: str, request: Request):
    _enabled(request)
    try:
        content = request.app.state.hotel_list_repository.slice_image(batch_id, slice_id)
    except Exception as exc:
        _raise(exc)
    return Response(content=content, media_type="image/png", headers={"Cache-Control": "private, no-store"})


@router.post("/hotel-list-batches/{batch_id}/accept-partial")
def accept_partial(batch_id:str,payload:PartialRequest,request:Request):
    _enabled(request)
    try: created=request.app.state.hotel_list_repository.accept_partial(batch_id,payload.expected_digest); return {"status":"accepted","created":created}
    except Exception as exc: _raise(exc)


@router.post("/hotel-list-batches/{batch_id}/retry", status_code=202)
def retry_batch(batch_id: str, request: Request, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
    _enabled(request)
    try:
        key = _key(idempotency_key)
        key_hash = sha256(key.encode("utf-8")).hexdigest()
        job_id, reused = request.app.state.hotel_list_repository.retry_failed(
            batch_id, idempotency_key_hash=key_hash
        )
        return {"status": "processing", "job_id": job_id, "reused": reused}
    except Exception as exc: _raise(exc)


@router.post("/hotel-list-batches/{batch_id}/activate")
def activate(batch_id:str,request:Request,expected_version:int=0):
    _enabled(request)
    try: request.app.state.hotel_shortlist_service.activate_batch(batch_id,expected_version=expected_version); return {"status":"active"}
    except Exception as exc: _raise(exc)


@router.post("/hotel-list-issues/{issue_id}/supplements",status_code=202)
async def supplement(issue_id:str,request:Request,file:UploadFile=File(...)):
    _enabled(request)
    try: asset=request.app.state.hotel_list_repository.add_supplement(issue_id,await read_bounded_image(file, request.app.state.settings.hotel_image_max_bytes)); return {"asset_id":asset,"status":"received"}
    except Exception as exc: _raise(exc)


@router.post("/hotel-list-issues/{issue_id}/resolve")
def resolve_issue(issue_id:str,payload:ResolveIssueRequest,request:Request):
    _enabled(request)
    try:
        return request.app.state.hotel_list_repository.resolve_issue(
            issue_id,
            dict(payload.resolution),
            dismissed=payload.dismissed,
            property_id=payload.property_id,
        )
    except Exception as exc: _raise(exc)


@router.get("/hotel-list-batches/{batch_id}/candidates")
def candidates(batch_id:str,request:Request): _enabled(request); return {"items":request.app.state.hotel_list_repository.candidates(batch_id)}


@router.get("/hotel-list-batches/{batch_id}/shortlists/latest")
def latest(batch_id:str,request:Request): _enabled(request); return request.app.state.hotel_shortlist_repository.latest(batch_id) or {}


@router.post("/hotel-shortlists/{shortlist_id}/confirm")
def confirm(shortlist_id:str,payload:ConfirmShortlistRequest,request:Request,idempotency_key:str|None=Header(default=None,alias="Idempotency-Key")):
    _enabled(request)
    try: return {"confirmation_id":request.app.state.hotel_shortlist_service.confirm(shortlist_id,expected_digest=payload.expected_digest,idempotency_key=_key(idempotency_key))}
    except Exception as exc: _raise(exc)


@router.post("/hotel-shortlists/{shortlist_id}/replace")
def replace(shortlist_id:str,payload:ReplaceRequest,request:Request):
    _enabled(request)
    try: return {"shortlist_id":request.app.state.hotel_shortlist_service.replace(shortlist_id,replaced_entry_id=payload.replaced_entry_id,candidate_id=payload.candidate_id,expected_digest=payload.expected_digest,allow_protected=payload.allow_protected)}
    except Exception as exc: _raise(exc)


@router.post("/hotel-shortlists/{shortlist_id}/adopt")
def adopt(shortlist_id:str,payload:ConfirmShortlistRequest,request:Request,idempotency_key:str|None=Header(default=None,alias="Idempotency-Key")):
    _enabled(request)
    try: return {"confirmation_id":request.app.state.hotel_shortlist_service.adopt(shortlist_id,expected_digest=payload.expected_digest,idempotency_key=_key(idempotency_key))}
    except Exception as exc: _raise(exc)


@router.post("/hotel-shortlists/{shortlist_id}/candidates/{candidate_id}/detail-imports/text",status_code=202)
def detail_text(shortlist_id:str,candidate_id:str,payload:DetailTextRequest,request:Request):
    _enabled(request)
    try: created=request.app.state.hotel_detail_service.create_text(shortlist_id,candidate_id,payload.text,source_platform=payload.source_platform,captured_at=payload.captured_at); return {"import_id":created.import_id,"status":created.status}
    except Exception as exc: _raise(exc)


@router.post("/hotel-shortlists/{shortlist_id}/candidates/{candidate_id}/detail-imports/images",status_code=202)
async def detail_images(shortlist_id:str,candidate_id:str,request:Request,files:list[UploadFile]=File(...),source_platform:str=Form(...),captured_at:str=Form(...)):
    _enabled(request)
    try:
        if len(files) > 3:
            raise HotelDetailError("hotel_detail_image_count_exceeded", "详情最多上传三张图片")
        ensure_image_count(len(files), min(3, request.app.state.settings.hotel_image_max_count))
        created=request.app.state.hotel_detail_service.create_images(shortlist_id,candidate_id,[await read_bounded_image(f, request.app.state.settings.hotel_image_max_bytes) for f in files],source_platform=source_platform,captured_at=datetime.fromisoformat(captured_at)); return {"import_id":created.import_id,"status":created.status}
    except Exception as exc: _raise(exc)


@router.get("/hotel-shortlists/{shortlist_id}/progress")
def progress(shortlist_id:str,request:Request):
    _enabled(request); detail=request.app.state.hotel_shortlist_repository.version_detail(shortlist_id)
    with request.app.state.database.connect() as connection:
        rows=connection.execute("""SELECT l.candidate_id,l.import_id,i.status,
                   SUM(CASE WHEN s.id IS NOT NULL AND s.availability='available' AND s.expires_at>datetime('now') THEN 1 ELSE 0 END) AS snapshot_count
                   FROM hotel_detail_links l JOIN hotel_imports i ON i.id=l.import_id
                   LEFT JOIN hotel_offer_snapshots s ON s.import_id=i.id
                   WHERE l.shortlist_version_id=? GROUP BY l.candidate_id,l.import_id,i.status""",(shortlist_id,)).fetchall()
        workflow=connection.execute("""SELECT s.id AS session_id,s.trip_id,b.source_platform FROM hotel_list_batches b JOIN hotel_search_sessions s ON s.id=b.session_id WHERE b.id=?""",(detail["batch_id"],)).fetchone()
    items=[dict(row) for row in rows]
    selected={entry["candidate_id"] for entry in detail["entries"]}
    replacements=[{"candidate_id":row["id"],"property_id":row["property_id"],"hotel_name":row["data"].get("hotel_name")} for row in request.app.state.hotel_shortlist_repository.latest_candidates(detail["batch_id"]) if row["id"] not in selected and row["resolution_status"]=="resolved" and row["status"]=="usable"]
    return detail|{"shortlist_id":shortlist_id,"session_id":workflow["session_id"],"trip_id":workflow["trip_id"],"source_platform":workflow["source_platform"],"completed_import_ids":[row["import_id"] for row in items if row["snapshot_count"]>0],"replacement_candidates":replacements,"items":items}
