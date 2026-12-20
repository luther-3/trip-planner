"""Authenticated, manual-only ticket readiness API."""
import re
from typing import Literal

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from ...repositories.ticket_repository import TicketRepositoryError

router = APIRouter(tags=["ticket-readiness"])
KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")


class TicketRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_trip_version_id: str = Field(min_length=1, max_length=128)
    audit_run_id: str | None = Field(default=None, max_length=128)


class UserEvidenceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=10000)
    source_url: str | None = Field(default=None, max_length=2000)
    selected_target: str = Field(min_length=1, max_length=200)


class ResolveIssueRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["resolved", "rejected"]
    note: str | None = Field(default=None, max_length=1000)


def _key(value: str | None) -> str:
    if not value or not KEY_RE.fullmatch(value):
        raise HTTPException(status_code=400, detail={"error_code": "invalid_idempotency_key"})
    return value


def _enabled(request: Request) -> None:
    if not request.app.state.settings.ticket_enabled:
        raise HTTPException(status_code=503, detail={"error_code": "ticket_disabled"})


def _repo(request: Request):
    return request.app.state.ticket_repository


@router.post("/trips/{trip_id}/ticket-runs", status_code=202)
def create_run(trip_id: str, payload: TicketRunRequest, request: Request, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
    _enabled(request); key = _key(idempotency_key)
    with request.app.state.database.connect() as c:
        version = c.execute("SELECT t.current_version_id,v.version_no,v.plan_hash FROM trips t JOIN trip_versions v ON v.id=t.current_version_id WHERE t.id=?", (trip_id,)).fetchone()
    if not version:
        raise HTTPException(status_code=404, detail={"error_code": "ticket_trip_not_found"})
    if version["current_version_id"] != payload.expected_trip_version_id:
        raise HTTPException(status_code=409, detail={"error_code": "ticket_version_conflict"})
    try:
        result, reused = _repo(request).create_run(trip_id, idempotency_key=key, request=payload.model_dump(), audit_run_id=payload.audit_run_id, config={"timezone": request.app.state.settings.ticket_timezone, "max_external_calls": request.app.state.settings.ticket_max_external_calls, "dynamic_ttl_days": request.app.state.settings.ticket_dynamic_ttl_days})
    except TicketRepositoryError as exc:
        code = exc.code
        status = 409 if code in {"idempotency_conflict", "audit_incompatible"} else 404 if code == "trip_not_found" else 400
        raise HTTPException(status_code=status, detail={"error_code": f"ticket_{code}"}) from exc
    return {"run_id": result["id"], "trip_id": trip_id, "trip_version_id": result["trip_version_id"], "status": result["status"], "reused": reused, "job_id": result.get("job_id")}


@router.get("/trips/{trip_id}/tickets/current")
def current(trip_id: str, request: Request):
    _enabled(request)
    result = _repo(request).get_current(trip_id)
    if result is None: raise HTTPException(status_code=404, detail={"error_code": "ticket_run_not_found"})
    return result


@router.get("/ticket-runs/{run_id}")
def detail(run_id: str, request: Request):
    _enabled(request)
    result = _repo(request).get_detail(run_id)
    if result is None: raise HTTPException(status_code=404, detail={"error_code": "ticket_run_not_found"})
    return result


@router.post("/ticket-runs/{run_id}/cancel")
def cancel(run_id: str, request: Request):
    _enabled(request)
    if _repo(request).get_run(run_id) is None: raise HTTPException(status_code=404, detail={"error_code": "ticket_run_not_found"})
    if not _repo(request).request_cancel(run_id): raise HTTPException(status_code=409, detail={"error_code": "ticket_run_conflict"})
    return {"run_id": run_id, "status": "cancelled"}


@router.post("/ticket-items/{item_id}/evidence")
def add_evidence(item_id: str, payload: UserEvidenceRequest, request: Request, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
    _enabled(request); _key(idempotency_key)
    try:
        request_key = _key(idempotency_key)
        evidence_id = _repo(request).add_user_evidence(item_id, text=payload.text, source_url=payload.source_url, selected_target=payload.selected_target, idempotency_key=request_key)
    except TicketRepositoryError as exc:
        status = 409 if exc.code in {"identity_target_mismatch", "idempotency_conflict"} else 400 if exc.code in {"sensitive_identifier", "unsafe_url"} else 404
        raise HTTPException(status_code=status, detail={"error_code": f"ticket_{exc.code}"}) from exc
    with request.app.state.database.connect() as c:
        binding = c.execute("SELECT r.trip_id,r.audit_run_id FROM ticket_items i JOIN ticket_runs r ON r.id=i.run_id WHERE i.id=?", (item_id,)).fetchone()
    rerun_id = None
    if binding:
        try:
            rerun, _ = _repo(request).create_run(binding["trip_id"], idempotency_key=f"{request_key}:{evidence_id}", request={"user_evidence_id": evidence_id}, audit_run_id=binding["audit_run_id"], config={"timezone": request.app.state.settings.ticket_timezone, "max_external_calls": request.app.state.settings.ticket_max_external_calls, "dynamic_ttl_days": request.app.state.settings.ticket_dynamic_ttl_days})
            rerun_id = rerun["id"]
        except TicketRepositoryError as exc:
            raise HTTPException(status_code=409, detail={"error_code": f"ticket_{exc.code}"}) from exc
    return {"evidence_id": evidence_id, "item_id": item_id, "status": "accepted_for_review", "rerun_id": rerun_id}


@router.get("/ticket-review-issues")
def issues(request: Request, run_id: str | None = None, status: Literal["open", "resolved", "rejected"] = "open"):
    _enabled(request)
    return {"issues": _repo(request).list_issues(run_id=run_id, status=status)}


@router.post("/ticket-review-issues/{issue_id}/resolve")
def resolve_issue(issue_id: str, payload: ResolveIssueRequest, request: Request, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
    _enabled(request); _key(idempotency_key)
    try:
        resolved = _repo(request).resolve_issue(issue_id, status=payload.status, resolution={"note": payload.note} if payload.note else {}, idempotency_key=_key(idempotency_key))
    except TicketRepositoryError as exc:
        if exc.code == "idempotency_conflict":
            raise HTTPException(status_code=409, detail={"error_code": "ticket_idempotency_conflict"}) from exc
        raise HTTPException(status_code=400, detail={"error_code": f"ticket_{exc.code}"}) from exc
    if not resolved:
        raise HTTPException(status_code=404, detail={"error_code": "ticket_issue_not_found"})
    return {"issue_id": issue_id, "status": payload.status}
