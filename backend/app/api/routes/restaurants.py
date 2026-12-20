"""Authenticated restaurant planning API."""
import re
from typing import Literal

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from ...models.restaurant import RestaurantPreferences
from ...repositories.restaurant_repository import RestaurantConflictError, RestaurantRepository
from ...models.jobs import JobTargetKind, JobType

router = APIRouter(tags=["餐厅建议"])
KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")


class RestaurantRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_trip_version_id: str = Field(min_length=1, max_length=128)
    budget_per_person_minor: int | None = Field(default=None, ge=0)
    dietary_restrictions: list[str] = Field(default_factory=list, max_length=20)
    preferred_tags: list[str] = Field(default_factory=list, max_length=20)
    avoid_tags: list[str] = Field(default_factory=list, max_length=20)
    party_size: int | None = Field(default=None, ge=1, le=100)


class ChoiceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event_type: Literal["accept", "dismiss", "reopen"]
    note: str | None = Field(default=None, max_length=1000)


class MealRefreshRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_trip_version_id: str = Field(min_length=1, max_length=128)


def _key(value: str | None) -> str:
    if not value or not KEY_RE.fullmatch(value):
        raise HTTPException(status_code=400, detail={"error_code": "invalid_idempotency_key"})
    return value


def _enabled(request: Request) -> None:
    if not request.app.state.settings.restaurant_enabled:
        raise HTTPException(status_code=503, detail={"error_code": "restaurant_disabled"})


def _repo(request: Request) -> RestaurantRepository:
    return request.app.state.restaurant_repository


@router.post("/trips/{trip_id}/restaurant-runs", status_code=202)
def create_run(trip_id: str, payload: RestaurantRunRequest, request: Request, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
    _enabled(request)
    with request.app.state.database.connect() as connection:
        version = connection.execute("SELECT t.current_version_id,v.version_no,v.plan_hash FROM trips t JOIN trip_versions v ON v.id=t.current_version_id WHERE t.id=?", (trip_id,)).fetchone()
    if not version:
        raise HTTPException(status_code=404, detail={"error_code": "restaurant_trip_not_found"})
    if version["current_version_id"] != payload.expected_trip_version_id:
        raise HTTPException(status_code=409, detail={"error_code": "restaurant_version_conflict"})
    prefs = payload.model_dump(exclude={"expected_trip_version_id"})
    try:
        result = _repo(request).create_run_with_job(
            trip_id=trip_id, trip_version_id=version["current_version_id"],
            trip_version_no=version["version_no"], plan_hash=version["plan_hash"],
            preferences=prefs,
            config={
                "mode": "meal_options_v1",
                "max_recall": request.app.state.settings.restaurant_max_recall,
            },
            provider_budget={
                "max_external_calls": min(request.app.state.settings.restaurant_max_external_calls, 24),
            },
            idempotency_key=_key(idempotency_key),
            max_attempts=request.app.state.settings.restaurant_job_max_attempts,
        )
    except RestaurantConflictError as exc:
        raise HTTPException(status_code=409, detail={"error_code": str(exc)}) from exc
    return {"run_id": result["run_id"], "trip_id": trip_id, "trip_version_id": version["current_version_id"],
            "status": "queued", "created": result["created"], "reused": result["reused"],
            "job_id": result["job_id"], "job_created": result["job_created"]}


@router.get("/trips/{trip_id}/restaurants/current")
def current(trip_id: str, request: Request):
    _enabled(request)
    result = _repo(request).get_current(trip_id)
    if result is None: raise HTTPException(status_code=404, detail={"error_code": "restaurant_run_not_found"})
    return result


@router.post("/trips/{trip_id}/meal-refresh", status_code=202)
def refresh_meals(trip_id: str, payload: MealRefreshRequest, request: Request,
                  idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
    _enabled(request)
    key = _key(idempotency_key)
    snapshot = request.app.state.trip_repository.get_current_snapshot(trip_id)
    if snapshot is None:
        raise HTTPException(status_code=404, detail={"error_code": "restaurant_trip_not_found"})
    if snapshot.version_id != payload.expected_trip_version_id:
        raise HTTPException(status_code=409, detail={"error_code": "restaurant_version_conflict"})
    if not snapshot.plan.days or any(day.hotel is None for day in snapshot.plan.days):
        raise HTTPException(status_code=409, detail={"error_code": "restaurant_final_hotel_missing"})
    previous = _repo(request).get_current(trip_id)
    preferences = (previous or {}).get("preferences") or {}
    try:
        result = _repo(request).create_run_with_job(
            trip_id=trip_id, trip_version_id=snapshot.version_id,
            trip_version_no=snapshot.version_no, plan_hash=snapshot.plan_hash,
            preferences=preferences,
            config={"mode": "meal_options_v1", "project_meals": True,
                    "max_recall": request.app.state.settings.restaurant_max_recall},
            provider_budget={"max_external_calls": min(request.app.state.settings.restaurant_max_external_calls, 24)},
            idempotency_key=f"meal-refresh:{key}",
            max_attempts=request.app.state.settings.restaurant_job_max_attempts,
        )
    except RestaurantConflictError as exc:
        raise HTTPException(status_code=409, detail={"error_code": str(exc)}) from exc
    return {**result, "status": "queued", "trip_id": trip_id, "trip_version_id": snapshot.version_id}


@router.get("/restaurant-runs/{run_id}")
def detail(run_id: str, request: Request):
    _enabled(request)
    result = _repo(request).get_run(run_id)
    if result is None: raise HTTPException(status_code=404, detail={"error_code": "restaurant_run_not_found"})
    return result


@router.get("/restaurant-anchors/{anchor_id}")
def anchor(anchor_id: str, request: Request):
    _enabled(request)
    result = _repo(request).get_anchor(anchor_id)
    if result is None:
        raise HTTPException(status_code=404, detail={"error_code": "restaurant_anchor_not_found"})
    return result


@router.post("/restaurant-runs/{run_id}/cancel")
def cancel(run_id: str, request: Request):
    _enabled(request)
    if _repo(request).get_run(run_id) is None: raise HTTPException(status_code=404, detail={"error_code": "restaurant_run_not_found"})
    if not _repo(request).request_cancel(run_id): raise HTTPException(status_code=409, detail={"error_code": "restaurant_run_conflict"})
    return {"run_id": run_id, "status": "cancelled"}


@router.post("/restaurant-anchors/{anchor_id}/events")
def choice(anchor_id: str, payload: ChoiceRequest, request: Request, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
    _enabled(request)
    try:
        created = _repo(request).append_choice_event(anchor_id, event_type=payload.event_type, note=payload.note, idempotency_key=_key(idempotency_key))
    except KeyError as exc: raise HTTPException(status_code=404, detail={"error_code": "restaurant_anchor_not_found"}) from exc
    except ValueError as exc: raise HTTPException(status_code=409, detail={"error_code": str(exc)}) from exc
    return {"anchor_id": anchor_id, "event_type": payload.event_type, "created": created, "reused": not created}
