"""Recoverable trip-plan requests over the shared background Job worker."""

from __future__ import annotations

import asyncio
from contextlib import closing
import json
import logging
from typing import NoReturn

from fastapi import APIRouter, HTTPException, Request

from ...models.planning_request import PlanningRequestError, PlanningRequestStatus
from ...models.schemas import PlanningMetadata, TripPlanResponse
from ...repositories.planning_request_repository import PlanningRequestRepository
from ...services.hotel_selection_projection import selected_hotel_metadata
from ...services.trip_public_projection import public_trip_plan

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/trip/plan-requests", tags=["可恢复旅行规划"])

# This is only a transport bound. The durable 32 KiB limit is applied later to
# the canonical JSON of the known TripRequest fields by the repository.
MAX_RAW_JSON_BYTES = 256 * 1024

_ERROR_MESSAGES = {
    "invalid": "旅行请求格式无效",
    "too_large": "旅行请求过大，请精简后重试",
    "conflict": "此幂等键已用于不同的规划请求",
    "worker_unavailable": "异步规划当前不可用",
    "not_found": "规划请求或结果不存在",
    "result_not_ready": "旅行规划结果尚未就绪",
    "result_missing": "该规划结果已不可读取",
    "planning_failed": "规划请求暂时不可用",
}


def _raise_api_error(code: str, status_code: int) -> NoReturn:
    message = _ERROR_MESSAGES.get(code, _ERROR_MESSAGES["planning_failed"])
    raise HTTPException(
        status_code=status_code,
        detail={"error_code": code, "message": message},
    )


def _map_repository_error(exc: PlanningRequestError) -> NoReturn:
    if exc.code == "planning_request_too_large":
        _raise_api_error("too_large", 413)
    if exc.code == "idempotency_conflict":
        _raise_api_error("conflict", 409)
    if exc.code in {"invalid_idempotency_key", "invalid_request", "invalid_limit"}:
        _raise_api_error("invalid", 422)
    if exc.code in {"request_job_missing", "server_identity_missing", "stored_request_invalid"}:
        _raise_api_error("planning_failed", 500)
    logger.error("Planning request storage rejected a read (%s)", exc.code)
    _raise_api_error("planning_failed", 500)


def _repository(request: Request) -> PlanningRequestRepository:
    value = getattr(request.app.state, "planning_request_repository", None)
    if value is None:
        _raise_api_error("planning_failed", 500)
    return value


def _require_live_worker(request: Request) -> None:
    worker = getattr(request.app.state, "job_worker", None)
    if worker is None or not worker.is_running:
        _raise_api_error("worker_unavailable", 503)


async def _read_bounded_json(request: Request) -> dict:
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        _raise_api_error("invalid", 422)

    raw_chunks: list[bytes] = []
    total_bytes = 0
    async for chunk in request.stream():
        total_bytes += len(chunk)
        if total_bytes > MAX_RAW_JSON_BYTES:
            _raise_api_error("too_large", 413)
        raw_chunks.append(chunk)
    try:
        value = json.loads(b"".join(raw_chunks))
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
        _raise_api_error("invalid", 422)
    if not isinstance(value, dict):
        _raise_api_error("invalid", 422)
    return value


def _load_snapshot(request: Request, request_id: str):
    try:
        snapshot = _repository(request).get(request_id)
    except PlanningRequestError as exc:
        _map_repository_error(exc)
    except Exception as exc:
        logger.error("Planning request lookup failed (%s)", type(exc).__name__)
        _raise_api_error("planning_failed", 500)
    if snapshot is None:
        _raise_api_error("not_found", 404)
    return snapshot


@router.post("", status_code=202)
async def create_planning_request(request: Request):
    """Create or replay one durable request; never run a planner in this route."""
    _require_live_worker(request)
    idempotency_key = request.headers.get("idempotency-key")
    try:
        body = await _read_bounded_json(request)
        snapshot, _reused = await asyncio.to_thread(
            _repository(request).create, idempotency_key, body
        )
    except HTTPException:
        raise
    except PlanningRequestError as exc:
        _map_repository_error(exc)
    except Exception as exc:
        logger.error("Planning request creation failed (%s)", type(exc).__name__)
        _raise_api_error("planning_failed", 500)
    return snapshot.as_dict()


@router.get("")
def list_planning_requests(request: Request, limit: str | None = None):
    if limit is None:
        parsed_limit = 10
    elif not limit.isascii() or not limit.isdecimal():
        _raise_api_error("invalid", 422)
    else:
        try:
            parsed_limit = int(limit)
        except ValueError:
            _raise_api_error("invalid", 422)
    if not 1 <= parsed_limit <= 20:
        _raise_api_error("invalid", 422)
    try:
        return _repository(request).list_recent(limit=parsed_limit)
    except PlanningRequestError as exc:
        _map_repository_error(exc)
    except Exception as exc:
        logger.error("Planning request list failed (%s)", type(exc).__name__)
        _raise_api_error("planning_failed", 500)


@router.get("/by-key")
def get_planning_request_by_key(request: Request):
    idempotency_key = request.headers.get("idempotency-key")
    try:
        snapshot = _repository(request).get_by_key(idempotency_key)
    except PlanningRequestError as exc:
        _map_repository_error(exc)
    except Exception as exc:
        logger.error("Planning request key lookup failed (%s)", type(exc).__name__)
        _raise_api_error("planning_failed", 500)
    if snapshot is None:
        _raise_api_error("not_found", 404)
    return snapshot.as_dict()


@router.get("/{request_id}/result", response_model=TripPlanResponse)
def get_planning_request_result(request_id: str, request: Request) -> TripPlanResponse:
    snapshot = _load_snapshot(request, request_id)
    if snapshot.status != PlanningRequestStatus.SUCCEEDED:
        _raise_api_error("result_not_ready", 409)
    if not snapshot.result_available or not snapshot.trip_id or not snapshot.trip_version_id:
        _raise_api_error("result_missing", 404)

    try:
        version = request.app.state.trip_repository.get_version(
            snapshot.trip_id, snapshot.trip_version_id
        )
        if (
            version is None
            or version.trip_id != snapshot.trip_id
            or version.version_id != snapshot.trip_version_id
            or version.created_by_job_id != snapshot.job_id
            or version.planning_run_id != snapshot.planning_run_id
            or not snapshot.planning_run_id
        ):
            _raise_api_error("result_missing", 404)
        run = request.app.state.planning_repository.get(snapshot.planning_run_id)
        if (
            run is None
            or run.status not in {"success", "partial"}
            or run.trip_id != snapshot.trip_id
            or run.trip_version_id != snapshot.trip_version_id
        ):
            _raise_api_error("result_missing", 404)
        with closing(request.app.state.database.connect()) as connection:
            job = connection.execute(
                "SELECT target_kind,target_id,job_type,status FROM jobs WHERE id=?",
                (snapshot.job_id,),
            ).fetchone()
        if (
            job is None
            or job["target_kind"] != "planning_request"
            or job["target_id"] != snapshot.request_id
            or job["job_type"] != "trip_plan"
            or job["status"] != "succeeded"
        ):
            _raise_api_error("result_missing", 404)
        return TripPlanResponse(
            success=True,
            message="旅行计划读取成功",
            trip_id=snapshot.trip_id,
            data=public_trip_plan(version.plan),
            planning=PlanningMetadata.model_validate(run.as_dict()),
            hotel_selection=selected_hotel_metadata(request.app.state.database, version),
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Planning request result read failed (%s)", type(exc).__name__)
        _raise_api_error("result_missing", 404)


@router.get("/{request_id}")
def get_planning_request(request_id: str, request: Request):
    return _load_snapshot(request, request_id).as_dict()
