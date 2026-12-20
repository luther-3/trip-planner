"""Authenticated asynchronous itinerary-audit endpoints."""

import re
from fastapi import APIRouter, Header, HTTPException, Request, Response
from pydantic import BaseModel
from ...repositories.trip_repository import TripVersionConflictError

router = APIRouter(tags=["行程核查"])
KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")

class ApplyRequest(BaseModel):
    expected_trip_version_id: str


def _audit_enabled(request: Request) -> None:
    if not request.app.state.settings.audit_enabled:
        raise HTTPException(status_code=503, detail={"error_code": "audit_not_enabled"})


@router.post("/trips/{trip_id}/audits", status_code=202)
def create_audit(trip_id: str, request: Request, response: Response, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
    _audit_enabled(request)
    if not idempotency_key or not KEY_RE.fullmatch(idempotency_key):
        raise HTTPException(status_code=400, detail={"error_code": "invalid_idempotency_key"})
    try:
        run, reused = request.app.state.audit_repository.create_run(
            trip_id, idempotency_key=idempotency_key, request={},
            config={"day_window_minutes": request.app.state.settings.audit_day_window_minutes,
                    "normal_load_minutes": request.app.state.settings.audit_normal_load_minutes,
                    "blocking_load_minutes": request.app.state.settings.audit_blocking_load_minutes},
            max_attempts=request.app.state.settings.audit_job_max_attempts,
        )
    except ValueError as exc:
        if str(exc) == "idempotency_conflict":
            raise HTTPException(status_code=409, detail={"error_code": "idempotency_conflict"}) from exc
        raise
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="行程不存在") from exc
    return {"audit_id": run["id"], "trip_id": run["trip_id"], "trip_version_id": run["trip_version_id"], "trip_version_no": run["trip_version_no"], "status": run["status"], "reused": reused, "status_url": f"/api/audits/{run['id']}"}


@router.get("/audits/{audit_id}")
def get_audit(audit_id: str, request: Request):
    run = request.app.state.audit_repository.get_detail(audit_id)
    if run is None:
        raise HTTPException(status_code=404, detail="核查不存在")
    return run


@router.post("/audits/{audit_id}/cancel")
def cancel_audit(audit_id: str, request: Request):
    run = request.app.state.audit_repository.get_run(audit_id)
    if run is None:
        raise HTTPException(status_code=404, detail="核查不存在")
    if run["status"] in {"completed", "partial", "failed", "cancelled"}:
        raise HTTPException(status_code=409, detail={"error_code": "audit_terminal"})
    request.app.state.audit_repository.request_cancel(audit_id)
    return {"audit_id": audit_id, "status": "cancelled" if run["status"] == "queued" else "running"}


@router.post("/audits/{audit_id}/suggestions/{suggestion_id}/apply", status_code=201)
def apply_suggestion(audit_id: str, suggestion_id: str, payload: ApplyRequest, request: Request, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
    if not idempotency_key or not KEY_RE.fullmatch(idempotency_key):
        raise HTTPException(status_code=400, detail={"error_code": "invalid_idempotency_key"})
    run = request.app.state.audit_repository.get_run(audit_id)
    suggestion = request.app.state.audit_repository.get_suggestion(audit_id, suggestion_id)
    if run is None or suggestion is None:
        raise HTTPException(status_code=404, detail="修订建议不存在")
    if suggestion["kind"] == "manual_action":
        raise HTTPException(status_code=409, detail={"error_code": "manual_action_not_applicable"})
    try:
        result = request.app.state.trip_repository.create_child_version(
            run["trip_id"], expected_version_id=payload.expected_trip_version_id,
            expected_plan_hash=suggestion["base_plan_hash"], audit_run_id=audit_id,
            suggestion_id=suggestion_id, idempotency_key=idempotency_key,
            operations=suggestion["operations"],
        )
    except TripVersionConflictError as exc:
        raise HTTPException(status_code=409, detail={"error_code": "trip_version_conflict"}) from exc
    return {"trip_id": result.trip_id, "trip_version_id": result.version_id, "version_no": result.version_no, "parent_version_id": result.parent_version_id, "url": f"/trips/{result.trip_id}"}
