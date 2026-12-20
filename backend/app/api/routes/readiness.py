"""Authenticated readiness checklist API."""

import re
from fastapi import APIRouter, Header, HTTPException, Request, Query
from datetime import datetime
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ...repositories.readiness_repository import ReadinessConflictError

router = APIRouter(tags=["出行准备"])
KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")


class CreateRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_trip_version_id: str
    audit_run_id: str | None = None


class ManualActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=300)
    description: str = Field(default="", max_length=4000)
    materials: list[str] = Field(default_factory=list, max_length=50)


class EventRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event_type: Literal["complete", "dismiss", "reopen"]
    note: str | None = Field(default=None, max_length=1000)


class OverrideRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    display_title: str | None = Field(default=None, max_length=300)
    user_note: str | None = Field(default=None, max_length=2000)
    user_due_at: str | None = None
    extra_materials: list[str] = Field(default_factory=list, max_length=50)

    @field_validator("user_due_at")
    @classmethod
    def aware_due_at(cls, value):
        if value is None: return value
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() is None: raise ValueError("user_due_at_requires_timezone")
        return value


def _enabled(request: Request) -> None:
    if not request.app.state.settings.readiness_enabled:
        raise HTTPException(status_code=503, detail={"error_code": "readiness_disabled"})


def _key(value: str | None) -> str:
    if not value or not KEY_RE.fullmatch(value):
        raise HTTPException(status_code=400, detail={"error_code": "invalid_idempotency_key"})
    return value


@router.post("/trips/{trip_id}/readiness-runs", status_code=202)
def create_run(trip_id: str, payload: CreateRunRequest, request: Request, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
    _enabled(request)
    try:
        run, reused = request.app.state.readiness_repository.create_run(trip_id, expected_trip_version_id=payload.expected_trip_version_id, audit_run_id=payload.audit_run_id, idempotency_key=_key(idempotency_key), request=payload.model_dump(), config={"lead_days": request.app.state.settings.readiness_default_check_lead_days, "timezone": request.app.state.settings.readiness_timezone}, producer_versions={"audit_readiness": "1"})
    except KeyError as exc: raise HTTPException(status_code=404, detail={"error_code": "readiness_trip_not_found"}) from exc
    except ReadinessConflictError as exc:
        code = {"version_conflict": "readiness_version_conflict", "audit_incompatible": "readiness_audit_incompatible", "idempotency_conflict": "idempotency_conflict"}.get(str(exc), str(exc))
        raise HTTPException(status_code=409, detail={"error_code": code}) from exc
    return {"run_id": run["id"], "trip_id": trip_id, "trip_version_id": run["trip_version_id"], "status": run["status"], "reused": reused, "status_url": f"/api/readiness-runs/{run['id']}"}


@router.get("/trips/{trip_id}/readiness/current")
def current(trip_id: str, request: Request, run: str | None = Query(default=None)):
    _enabled(request)
    result = request.app.state.readiness_repository.get_detail(run) if run else request.app.state.readiness_repository.get_current(trip_id)
    if result is not None and result.get("trip_id") != trip_id:
        result = None
    if result is None: raise HTTPException(status_code=404, detail={"error_code": "readiness_trip_not_found"})
    return result


@router.get("/readiness-runs/{run_id}")
def detail(run_id: str, request: Request):
    _enabled(request)
    result = request.app.state.readiness_repository.get_detail(run_id)
    if result is None: raise HTTPException(status_code=404, detail={"error_code": "readiness_run_not_found"})
    return result


@router.post("/readiness-runs/{run_id}/cancel")
def cancel(run_id: str, request: Request):
    _enabled(request)
    if request.app.state.readiness_repository.get_run(run_id) is None: raise HTTPException(status_code=404, detail={"error_code": "readiness_run_not_found"})
    if not request.app.state.readiness_repository.request_cancel(run_id): raise HTTPException(status_code=409, detail={"error_code": "readiness_cancelled"})
    return {"run_id": run_id, "status": "cancelled"}


@router.post("/readiness-runs/{run_id}/actions/manual", status_code=201)
def manual(run_id: str, payload: ManualActionRequest, request: Request, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
    _enabled(request)
    try: return request.app.state.readiness_repository.create_manual_action(run_id, title=payload.title, description=payload.description, materials=payload.materials, idempotency_key=_key(idempotency_key))
    except KeyError as exc: raise HTTPException(status_code=404, detail={"error_code": "readiness_run_not_found"}) from exc
    except ReadinessConflictError as exc: raise HTTPException(status_code=409, detail={"error_code": {"stale_run": "readiness_run_not_ready", "action_limit": "readiness_action_limit"}.get(str(exc), str(exc))}) from exc


@router.post("/readiness-actions/{action_id}/events")
def event(action_id: str, payload: EventRequest, request: Request, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
    _enabled(request)
    try: request.app.state.readiness_repository.append_event(action_id, event_type=payload.event_type, note=payload.note, idempotency_key=_key(idempotency_key))
    except KeyError as exc: raise HTTPException(status_code=404, detail={"error_code": "readiness_action_not_found"}) from exc
    except ReadinessConflictError as exc: raise HTTPException(status_code=409, detail={"error_code": {"stale_run": "readiness_run_not_ready"}.get(str(exc), "readiness_action_conflict")}) from exc
    return {"action_id": action_id, "event_type": payload.event_type}


@router.post("/readiness-actions/{action_id}/override")
def override(action_id: str, payload: OverrideRequest, request: Request, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
    _enabled(request)
    try: request.app.state.readiness_repository.append_override(action_id, patch=payload.model_dump(exclude_none=True), idempotency_key=_key(idempotency_key))
    except KeyError as exc: raise HTTPException(status_code=404, detail={"error_code": "readiness_action_not_found"}) from exc
    except ReadinessConflictError as exc: raise HTTPException(status_code=409, detail={"error_code": {"stale_run": "readiness_run_not_ready", "override_invalid": "readiness_override_invalid"}.get(str(exc), "readiness_action_conflict")}) from exc
    return {"action_id": action_id, "updated": True}
