"""Safe public and persistence contracts for recoverable planning requests."""

from dataclasses import dataclass
from enum import StrEnum
import re
from typing import Any


MAX_PLANNING_REQUEST_BYTES = 32 * 1024
IDEMPOTENCY_KEY_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")
SUMMARY_FIELDS = (
    "city",
    "start_date",
    "end_date",
    "travel_days",
    "transportation",
    "accommodation",
    "preferences",
)
PUBLIC_PLANNING_ERROR_CODES = frozenset(
    {
        "attractions_unavailable",
        "job_cancelled",
        "planning_failed",
        "planning_interrupted",
        "planning_knowledge_unavailable",
        "planning_persistence_failed",
        "planning_request_corrupt",
        "planning_result_invalid",
        "planner_failed",
        "planner_unavailable",
        "planner_output_invalid",
        "provider_unavailable",
    }
)
PUBLIC_PLANNING_ERROR_MESSAGES = {
    "attractions_unavailable": "未能获得可用景点事实，未保存行程",
    "job_cancelled": "规划任务已取消",
    "planning_interrupted": "规划任务中断，未自动重试",
    "planning_knowledge_unavailable": "本地知识读取失败，未生成行程",
    "planning_persistence_failed": "行程来源或结果保存失败，未保存行程",
    "planning_request_corrupt": "已暂存的规划请求无效，未执行",
    "planning_result_invalid": "规划器未返回有效结果，未保存行程",
    "planner_failed": "旅行计划生成失败，未保存行程",
    "planner_output_invalid": "规划结果无效，未保存行程",
    "provider_unavailable": "可信规划服务不可用，未保存行程",
    "planning_failed": "规划失败，未保存行程",
    "planner_unavailable": "规划服务不可用，未保存行程",
}


class PlanningRequestStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    INTERRUPTED = "interrupted"
    CANCELLED = "cancelled"


class PlanningRequestError(ValueError):
    """An expected, safe planning-request persistence error."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class PlanningRequestLeaseLost(RuntimeError):
    """The shared Job is no longer writable by this worker attempt."""


def planning_request_status(job_status: str, job_error_code: str | None) -> PlanningRequestStatus:
    """Project the shared job's single authoritative lifecycle to the DTO."""
    if job_status in {"queued", "retry_wait"}:
        return PlanningRequestStatus.QUEUED
    if job_status == "leased":
        return PlanningRequestStatus.RUNNING
    if job_status == "succeeded":
        return PlanningRequestStatus.SUCCEEDED
    if job_status == "cancelled":
        return PlanningRequestStatus.CANCELLED
    if job_status == "failed" and job_error_code in {
        "planning_interrupted",
        "lease_expired",
    }:
        return PlanningRequestStatus.INTERRUPTED
    if job_status == "failed":
        return PlanningRequestStatus.FAILED
    raise ValueError("unsupported shared planning job status")


def safe_planning_error_code(value: str | None) -> str:
    """Reduce arbitrary worker/Provider text to the public stable code set."""
    if value == "lease_expired":
        return "planning_interrupted"
    return value if value in PUBLIC_PLANNING_ERROR_CODES else "planning_failed"


def safe_planning_error_message(value: str | None) -> str:
    code = safe_planning_error_code(value)
    return PUBLIC_PLANNING_ERROR_MESSAGES.get(code, PUBLIC_PLANNING_ERROR_MESSAGES["planning_failed"])


def public_planning_error_code(
    status: PlanningRequestStatus, job_error_code: str | None, request_error_code: str | None
) -> str | None:
    """Never project provider text or arbitrary shared-job error values."""
    if status == PlanningRequestStatus.INTERRUPTED:
        return "planning_interrupted"
    if status == PlanningRequestStatus.CANCELLED:
        return "planning_failed" if request_error_code == "planning_failed" else "job_cancelled"
    if status != PlanningRequestStatus.FAILED:
        return None
    candidate = request_error_code or job_error_code
    return safe_planning_error_code(candidate)


@dataclass(frozen=True)
class PlanningRequestSnapshot:
    request_id: str
    job_id: str
    status: PlanningRequestStatus
    server_id: str
    request_hash: str
    request_summary: dict[str, Any]
    planning_run_id: str | None
    trip_id: str | None
    trip_version_id: str | None
    version_no: int | None
    result_available: bool
    error_code: str | None
    created_at: str
    updated_at: str
    started_at: str | None
    finished_at: str | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "request_id": self.request_id,
            "job_id": self.job_id,
            "status": self.status.value,
            "server_id": self.server_id,
            "request_hash": self.request_hash,
            "request_summary": self.request_summary,
            "planning_run_id": self.planning_run_id,
            "trip_id": self.trip_id,
            "trip_version_id": self.trip_version_id,
            "version_no": self.version_no,
            "result_available": self.result_available,
            "error_code": self.error_code,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }
