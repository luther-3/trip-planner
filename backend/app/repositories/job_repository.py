"""Shared SQLite lease queue for knowledge and trip-audit work."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import random
import sqlite3
import uuid

from ..db import Database
from ..models.jobs import JobStatus, JobTargetKind, JobType
from ..models.planning_request import (
    planning_request_status,
    public_planning_error_code,
    safe_planning_error_code,
    safe_planning_error_message,
)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class Job:
    id: str
    target_kind: JobTargetKind
    target_id: str
    job_type: JobType
    status: JobStatus
    attempt_count: int
    max_attempts: int
    lease_owner: str | None
    lease_expires_at: str | None
    cancel_requested: bool


class JobRepository:
    ACTIVE_STATUSES = ("queued", "leased", "retry_wait")
    TARGET_TABLES = {
        JobTargetKind.KNOWLEDGE_ITEM: "knowledge_items",
        JobTargetKind.AUDIT_RUN: "audit_runs",
        JobTargetKind.HOTEL_IMPORT: "hotel_imports",
        JobTargetKind.HOTEL_SEARCH_SESSION: "hotel_search_sessions",
        JobTargetKind.HOTEL_PROPERTY: "hotel_properties",
        JobTargetKind.HOTEL_DECISION_RUN: "hotel_decision_runs",
        JobTargetKind.HOTEL_LIST_BATCH: "hotel_list_batches",
        JobTargetKind.READINESS_RUN: "readiness_runs",
        JobTargetKind.RESTAURANT_RUN: "restaurant_runs",
        JobTargetKind.TICKET_RUN: "ticket_runs",
        JobTargetKind.PLANNING_REQUEST: "planning_requests",
    }
    TARGET_JOB_TYPES = {
        JobTargetKind.KNOWLEDGE_ITEM: {
            JobType.KNOWLEDGE_OCR,
            JobType.KNOWLEDGE_EXTRACT,
            JobType.KNOWLEDGE_PURGE,
        },
        JobTargetKind.AUDIT_RUN: {JobType.TRIP_AUDIT},
        JobTargetKind.HOTEL_IMPORT: {JobType.HOTEL_OCR, JobType.HOTEL_EXTRACT},
        JobTargetKind.HOTEL_SEARCH_SESSION: {JobType.HOTEL_DISCOVER},
        JobTargetKind.HOTEL_PROPERTY: {JobType.HOTEL_EVIDENCE},
        JobTargetKind.HOTEL_DECISION_RUN: {JobType.HOTEL_DECIDE},
        JobTargetKind.HOTEL_LIST_BATCH: {
            JobType.HOTEL_LIST_PROCESS,
            JobType.HOTEL_LIST_SHORTLIST,
            JobType.HOTEL_ITINERARY_FINALIZE,
        },
        JobTargetKind.READINESS_RUN: {JobType.READINESS_GENERATE},
        JobTargetKind.RESTAURANT_RUN: {JobType.RESTAURANT_RESEARCH},
        JobTargetKind.TICKET_RUN: {JobType.TICKET_RESEARCH},
        JobTargetKind.PLANNING_REQUEST: {JobType.TRIP_PLAN},
    }

    def __init__(self, database: Database) -> None:
        self.database = database

    def enqueue(
        self, target_kind: JobTargetKind, target_id: str, job_type: JobType, *,
        max_attempts: int, available_at: datetime | None = None,
    ) -> tuple[str, bool]:
        if target_kind == JobTargetKind.PLANNING_REQUEST and max_attempts != 1:
            raise ValueError("planning request jobs must have exactly one attempt")
        now = utc_now()
        available = available_at or now
        with self.database.transaction() as connection:
            self._validate_target(connection, target_kind, target_id, job_type)
            existing = connection.execute(
            "SELECT id FROM jobs WHERE target_kind=? AND target_id=? AND job_type=? "
                "AND status IN ('queued','leased','retry_wait') AND cancel_requested=0 ORDER BY created_at DESC LIMIT 1",
                (target_kind.value, target_id, job_type.value),
            ).fetchone()
            if existing:
                return existing["id"], False
            job_id = str(uuid.uuid4())
            connection.execute(
                "INSERT INTO jobs(id,target_kind,target_id,job_type,status,attempt_count,max_attempts,available_at,created_at,updated_at) "
                "VALUES (?,?,?,?, 'queued',0,?,?,?,?)",
                (job_id, target_kind.value, target_id, job_type.value, max_attempts,
                 available.isoformat(), now.isoformat(), now.isoformat()),
            )
        return job_id, True

    def enqueue_in_connection(self, connection: sqlite3.Connection, target_kind: JobTargetKind, target_id: str,
                              job_type: JobType, *, max_attempts: int, available_at: datetime | None = None,
                              job_id: str | None = None) -> tuple[str, bool]:
        if target_kind == JobTargetKind.PLANNING_REQUEST and max_attempts != 1:
            raise ValueError("planning request jobs must have exactly one attempt")
        now = utc_now(); available = available_at or now
        self._validate_target(connection, target_kind, target_id, job_type)
        existing = connection.execute(
            "SELECT id FROM jobs WHERE target_kind=? AND target_id=? AND job_type=? AND status IN ('queued','leased','retry_wait') AND cancel_requested=0 LIMIT 1",
            (target_kind.value, target_id, job_type.value),
        ).fetchone()
        if existing:
            return existing["id"], False
        job_id = job_id or str(uuid.uuid4())
        connection.execute(
            "INSERT INTO jobs(id,target_kind,target_id,job_type,status,attempt_count,max_attempts,available_at,created_at,updated_at) VALUES (?,?,?,?, 'queued',0,?,?,?,?)",
            (job_id, target_kind.value, target_id, job_type.value, max_attempts, available.isoformat(), now.isoformat(), now.isoformat()),
        )
        return job_id, True

    @classmethod
    def _validate_target(
        cls,
        connection: sqlite3.Connection,
        target_kind: JobTargetKind,
        target_id: str,
        job_type: JobType,
    ) -> None:
        if job_type not in cls.TARGET_JOB_TYPES[target_kind]:
            raise ValueError(
                f"job type {job_type.value} is invalid for {target_kind.value}"
            )
        table = cls.TARGET_TABLES[target_kind]
        if connection.execute(
            f"SELECT 1 FROM {table} WHERE id=?", (target_id,)
        ).fetchone() is None:
            raise ValueError(f"job target does not exist: {target_kind.value}/{target_id}")

    def lease_next(self, owner: str, *, lease_seconds: int, now: datetime | None = None) -> Job | None:
        with self.database.transaction() as connection:
            current = now or utc_now()
            expires = current + timedelta(seconds=lease_seconds)
            self._recover_expired_in_connection(connection, current)
            row = connection.execute(
                "SELECT * FROM jobs WHERE status IN ('queued','retry_wait') AND cancel_requested=0 "
                "AND available_at <= ? ORDER BY available_at,created_at LIMIT 1",
                (current.isoformat(),),
            ).fetchone()
            if row is None:
                return None
            updated = connection.execute(
                "UPDATE jobs SET status='leased',attempt_count=attempt_count+1,lease_owner=?,lease_expires_at=?,updated_at=? "
                "WHERE id=? AND status IN ('queued','retry_wait') AND cancel_requested=0",
                (owner, expires.isoformat(), current.isoformat(), row["id"]),
            )
            if updated.rowcount != 1:
                return None
            leased = connection.execute("SELECT * FROM jobs WHERE id=?", (row["id"],)).fetchone()
        return self._from_row(leased)

    def renew(self, job_id: str, owner: str, *, lease_seconds: int, attempt_count: int | None = None,
              now: datetime | None = None) -> bool:
        with self.database.transaction() as connection:
            current = now or utc_now()
            expires = current + timedelta(seconds=lease_seconds)
            attempt_clause = " AND attempt_count=?" if attempt_count is not None else ""
            parameters: tuple[object, ...] = (expires.isoformat(), current.isoformat(), job_id, owner)
            if attempt_count is not None:
                parameters += (attempt_count,)
            parameters += (current.isoformat(),)
            result = connection.execute(
                "UPDATE jobs SET lease_expires_at=?,updated_at=? WHERE id=? AND status='leased' AND lease_owner=?"
                + attempt_clause + " AND cancel_requested=0 AND lease_expires_at>?",
                parameters,
            )
        return result.rowcount == 1

    def release_lease(self, job_id: str, owner: str, *, attempt_count: int,
                      now: datetime | None = None) -> bool:
        """Return an undispatched lease to the queue without cancelling its target."""
        with self.database.transaction() as connection:
            current = now or utc_now()
            row = connection.execute(
                "SELECT target_kind,target_id,cancel_requested FROM jobs "
                "WHERE id=? AND status='leased' AND lease_owner=? AND attempt_count=?",
                (job_id, owner, attempt_count),
            ).fetchone()
            if row is None:
                return False
            status = "cancelled" if row["cancel_requested"] else "queued"
            result = connection.execute(
                "UPDATE jobs SET status=?,attempt_count=CASE WHEN attempt_count>0 "
                "THEN attempt_count-1 ELSE attempt_count END,"
                "available_at=CASE WHEN ?='queued' THEN ? ELSE available_at END,"
                "lease_owner=NULL,lease_expires_at=NULL,error_code=CASE WHEN ?='cancelled' THEN 'job_cancelled' ELSE error_code END,"
                "error_message=CASE WHEN ?='cancelled' THEN '任务已取消' ELSE error_message END,updated_at=? "
                "WHERE id=? AND status='leased' AND lease_owner=? AND attempt_count=?",
                (status, status, current.isoformat(), status, status, current.isoformat(),
                 job_id, owner, attempt_count),
            )
            if result.rowcount == 1 and status == "cancelled":
                self._sync_restaurant_terminal(
                    connection, row["target_kind"], row["target_id"], status,
                    "job_cancelled", "任务已取消", current,
                )
                self._sync_readiness_terminal(
                    connection, row["target_kind"], row["target_id"], status,
                    "job_cancelled", "任务已取消", current,
                )
                self._sync_planning_request_terminal(
                    connection, row["target_kind"], row["target_id"], status,
                    "job_cancelled", "任务已取消", current,
                )
        return result.rowcount == 1

    def request_cancel(self, job_id: str, *, owner: str | None = None,
                       attempt_count: int | None = None, now: datetime | None = None) -> bool:
        if (owner is None) != (attempt_count is None):
            raise ValueError("owner and attempt_count must be supplied together")
        owner_clause = " AND status='leased' AND lease_owner=? AND attempt_count=? AND lease_expires_at>?" if owner else ""
        with self.database.transaction() as connection:
            current = now or utc_now()
            parameters: tuple[object, ...] = (job_id,)
            if owner is not None:
                parameters += (owner, attempt_count, current.isoformat())
            row = connection.execute(
                "SELECT target_kind,target_id,status FROM jobs WHERE id=? AND status NOT IN ('succeeded','failed','cancelled')"
                + owner_clause,
                parameters,
            ).fetchone()
            if row is None:
                return False
            update_parameters: tuple[object, ...] = (current.isoformat(), job_id)
            if owner is not None:
                update_parameters += (owner, attempt_count, current.isoformat())
            result = connection.execute(
                "UPDATE jobs SET cancel_requested=1,status=CASE WHEN status='queued' OR status='retry_wait' THEN 'cancelled' ELSE status END,updated_at=? "
                "WHERE id=? AND status NOT IN ('succeeded','failed','cancelled')" + owner_clause,
                update_parameters,
            )
            if result.rowcount and row["status"] in {"queued", "retry_wait"}:
                self._sync_restaurant_terminal(
                    connection, row["target_kind"], row["target_id"], "cancelled",
                    "job_cancelled", "餐厅研究任务已取消", current,
                )
                self._sync_readiness_terminal(
                    connection, row["target_kind"], row["target_id"], "cancelled",
                    "job_cancelled", "任务已取消", current,
                )
                self._sync_planning_request_terminal(
                    connection, row["target_kind"], row["target_id"], "cancelled",
                    "job_cancelled", "任务已取消", current,
                )
        return result.rowcount == 1

    def succeed(self, job_id: str, owner: str, *, attempt_count: int | None = None,
                now: datetime | None = None) -> bool:
        with self.database.transaction() as connection:
            current = now or utc_now()
            attempt_clause = " AND attempt_count=?" if attempt_count is not None else ""
            parameters: tuple[object, ...] = (job_id, owner)
            if attempt_count is not None:
                parameters += (attempt_count,)
            parameters += (current.isoformat(),)
            row = connection.execute(
                "SELECT target_kind,target_id,cancel_requested FROM jobs WHERE id=? AND status='leased' AND lease_owner=?"
                + attempt_clause + " AND lease_expires_at>?",
                parameters,
            ).fetchone()
            if row is None:
                return False
            if (
                row["target_kind"] == JobTargetKind.PLANNING_REQUEST.value
                and not row["cancel_requested"]
                and not self._planning_request_result_committed(
                    connection, job_id, row["target_id"]
                )
            ):
                message = "规划任务未能原子发布行程结果"
                failed = connection.execute(
                    "UPDATE jobs SET status='failed',lease_owner=NULL,lease_expires_at=NULL,"
                    "error_code='planning_result_invalid',error_message=?,updated_at=? "
                    "WHERE id=? AND status='leased' AND lease_owner=?" + attempt_clause
                    + " AND cancel_requested=0 AND lease_expires_at>?",
                    (message, current.isoformat(), job_id, owner)
                    + ((attempt_count,) if attempt_count is not None else ())
                    + (current.isoformat(),),
                )
                if failed.rowcount == 1:
                    self._sync_planning_request_terminal(
                        connection, row["target_kind"], row["target_id"], "failed",
                        "planning_result_invalid", message, current,
                    )
                return False
            if (
                row["target_kind"] == JobTargetKind.READINESS_RUN.value
                and not row["cancel_requested"]
                and not self._readiness_result_committed(connection, row["target_id"])
            ):
                message = "准备任务未能原子发布准备清单"
                failed = connection.execute(
                    "UPDATE jobs SET status='failed',lease_owner=NULL,lease_expires_at=NULL,"
                    "error_code='readiness_result_invalid',error_message=?,updated_at=? "
                    "WHERE id=? AND status='leased' AND lease_owner=?" + attempt_clause
                    + " AND cancel_requested=0 AND lease_expires_at>?",
                    (message, current.isoformat(), job_id, owner)
                    + ((attempt_count,) if attempt_count is not None else ())
                    + (current.isoformat(),),
                )
                if failed.rowcount == 1:
                    self._sync_readiness_terminal(
                        connection, row["target_kind"], row["target_id"], "failed",
                        "readiness_result_invalid", message, current,
                    )
                return False
            status = "cancelled" if row["cancel_requested"] else "succeeded"
            code = "job_cancelled" if status == "cancelled" else None
            message = "任务已取消" if status == "cancelled" else None
            result = connection.execute(
                "UPDATE jobs SET status=?,lease_owner=NULL,lease_expires_at=NULL,error_code=?,error_message=?,updated_at=? "
                "WHERE id=? AND status='leased' AND lease_owner=?" + attempt_clause,
                (status, code, message, current.isoformat(), job_id, owner)
                + ((attempt_count,) if attempt_count is not None else ()),
            )
            if result.rowcount == 1 and status == "cancelled":
                self._sync_restaurant_terminal(
                    connection, row["target_kind"], row["target_id"], "cancelled",
                    code, message, current,
                )
                self._sync_readiness_terminal(
                    connection, row["target_kind"], row["target_id"], "cancelled",
                    code, message, current,
                )
                self._sync_planning_request_terminal(
                    connection, row["target_kind"], row["target_id"], "cancelled",
                    code, message, current,
                )
        return result.rowcount == 1

    def fail(self, job_id: str, owner: str, *, code: str, message: str, retryable: bool,
             attempt_count: int | None = None, now: datetime | None = None,
             jitter_seconds: float | None = None) -> JobStatus | None:
        with self.database.transaction() as connection:
            current = now or utc_now()
            attempt_clause = " AND attempt_count=?" if attempt_count is not None else ""
            parameters: tuple[object, ...] = (job_id, owner)
            if attempt_count is not None:
                parameters += (attempt_count,)
            parameters += (current.isoformat(),)
            row = connection.execute(
                "SELECT * FROM jobs WHERE id=? AND status='leased' AND lease_owner=?" + attempt_clause
                + " AND lease_expires_at>?", parameters,
            ).fetchone()
            if row is None:
                return None
            if row["target_kind"] == JobTargetKind.PLANNING_REQUEST.value:
                code = safe_planning_error_code(code)
                message = safe_planning_error_message(code)
            should_retry = retryable and row["attempt_count"] < row["max_attempts"] and not row["cancel_requested"]
            if should_retry:
                base_delay = 30 if row["attempt_count"] == 1 else 120
                jitter = random.uniform(0, 5) if jitter_seconds is None else jitter_seconds
                available = current + timedelta(seconds=base_delay + max(0, jitter))
                status = JobStatus.RETRY_WAIT
            else:
                available = current
                status = JobStatus.CANCELLED if row["cancel_requested"] else JobStatus.FAILED
            result = connection.execute(
                "UPDATE jobs SET status=?,available_at=?,lease_owner=NULL,lease_expires_at=NULL,error_code=?,error_message=?,updated_at=? WHERE id=?",
                (status.value, available.isoformat(), code, message[:500], current.isoformat(), job_id),
            )
            if result.rowcount == 1 and status in {JobStatus.FAILED, JobStatus.CANCELLED}:
                self._sync_restaurant_terminal(
                    connection, row["target_kind"], row["target_id"], status.value,
                    code, message, current,
                )
                self._sync_readiness_terminal(
                    connection, row["target_kind"], row["target_id"], status.value,
                    code, message, current,
                )
                self._sync_planning_request_terminal(
                    connection, row["target_kind"], row["target_id"], status.value,
                    code, message, current,
                )
        return status

    def recover_expired(self, *, now: datetime | None = None) -> int:
        with self.database.transaction() as connection:
            current = now or utc_now()
            return self._recover_expired_in_connection(connection, current)

    @staticmethod
    def _recover_expired_in_connection(connection: sqlite3.Connection, now: datetime) -> int:
        expired = connection.execute(
            "SELECT target_kind,target_id,cancel_requested,attempt_count,max_attempts FROM jobs "
            "WHERE status='leased' AND lease_expires_at <= ?",
            (now.isoformat(),),
        ).fetchall()
        result = connection.execute(
            "UPDATE jobs SET status=CASE WHEN cancel_requested=1 THEN 'cancelled' WHEN attempt_count < max_attempts THEN 'queued' ELSE 'failed' END, "
            "available_at=?,lease_owner=NULL,lease_expires_at=NULL,error_code='lease_expired',error_message='任务租约过期，已恢复',updated_at=? "
            "WHERE status='leased' AND lease_expires_at <= ?",
            (now.isoformat(), now.isoformat(), now.isoformat()),
        )
        for row in expired:
            if row["cancel_requested"]:
                status = "cancelled"
            elif row["attempt_count"] >= row["max_attempts"]:
                status = "failed"
            else:
                continue
            JobRepository._sync_restaurant_terminal(
                connection, row["target_kind"], row["target_id"], status,
                "lease_expired", "任务租约过期，已终止", now,
            )
            JobRepository._sync_readiness_terminal(
                connection, row["target_kind"], row["target_id"], status,
                "lease_expired", "任务租约过期，已终止", now,
            )
            JobRepository._sync_planning_request_terminal(
                connection, row["target_kind"], row["target_id"], status,
                "lease_expired", "任务租约过期，已终止", now,
            )
        return result.rowcount

    @staticmethod
    def _planning_request_result_committed(
        connection: sqlite3.Connection, job_id: str, request_id: str
    ) -> bool:
        return connection.execute(
            """SELECT 1
                 FROM planning_requests AS request
                 JOIN planning_runs AS run ON run.id=request.planning_run_id
                 JOIN trip_versions AS version
                   ON version.id=request.trip_version_id AND version.trip_id=request.trip_id
                WHERE request.id=? AND request.job_id=?
                  AND request.private_request_json IS NULL AND request.finished_at IS NOT NULL
                  AND request.trip_id IS NOT NULL AND request.trip_version_id IS NOT NULL
                  AND run.status IN ('success','partial')
                  AND run.trip_id=request.trip_id AND run.trip_version_id=request.trip_version_id
                  AND version.created_by_job_id=request.job_id
                  AND version.planning_run_id=run.id""",
            (request_id, job_id),
        ).fetchone() is not None

    @staticmethod
    def _readiness_result_committed(connection: sqlite3.Connection, run_id: str) -> bool:
        return connection.execute(
            "SELECT 1 FROM readiness_runs WHERE id=? AND status IN ('ready','partial','failed','cancelled','stale')",
            (run_id,),
        ).fetchone() is not None

    @staticmethod
    def _sync_planning_request_terminal(
        connection: sqlite3.Connection,
        target_kind: str,
        target_id: str,
        status: str,
        error_code: str | None,
        error_message: str | None,
        now: datetime,
    ) -> None:
        """Close request/run state when generic shared-job lifecycle wins."""
        if target_kind != JobTargetKind.PLANNING_REQUEST.value or status not in {
            JobStatus.FAILED.value,
            JobStatus.CANCELLED.value,
        }:
            return
        request = connection.execute(
            "SELECT job_id,planning_run_id,finished_at FROM planning_requests WHERE id=?",
            (target_id,),
        ).fetchone()
        if request is None or request["finished_at"] is not None:
            return
        projected_status = planning_request_status(status, error_code)
        public_code = public_planning_error_code(projected_status, error_code, None)
        run_id = request["planning_run_id"]
        if run_id:
            run = connection.execute(
                "SELECT status FROM planning_runs WHERE id=?", (run_id,)
            ).fetchone()
            if run is not None and run["status"] == "running":
                connection.execute(
                    "UPDATE planning_runs SET status='failed',error_code=?,finished_at=? "
                    "WHERE id=? AND status='running'",
                    (public_code, now.isoformat(), run_id),
                )
                connection.execute(
                    "DELETE FROM planning_knowledge_refs WHERE planning_run_id=?", (run_id,)
                )
        connection.execute(
            "UPDATE planning_requests SET error_code=?,private_request_json=NULL,"
            "finished_at=COALESCE(finished_at,?),updated_at=? "
            "WHERE id=? AND job_id=? AND finished_at IS NULL",
            (public_code, now.isoformat(), now.isoformat(), target_id, request["job_id"]),
        )

    @staticmethod
    def _sync_restaurant_terminal(
        connection: sqlite3.Connection, target_kind: str, target_id: str, status: str,
        error_code: str | None, error_message: str | None, now: datetime,
    ) -> None:
        """Keep a restaurant run's public terminal state aligned with its queue job."""
        if target_kind != JobTargetKind.RESTAURANT_RUN.value or status not in {"failed", "cancelled"}:
            return
        connection.execute(
            "UPDATE restaurant_runs SET status=?,cancel_requested=CASE WHEN ?='cancelled' THEN 1 ELSE cancel_requested END,"
            "error_code=?,error_message=?,finished_at=?,updated_at=? WHERE id=? AND status IN ('queued','running')",
            (status, status, error_code, (error_message or "")[:500] or None,
             now.isoformat(), now.isoformat(), target_id),
        )

    @staticmethod
    def _sync_readiness_terminal(
        connection: sqlite3.Connection, target_kind: str, target_id: str, status: str,
        error_code: str | None, error_message: str | None, now: datetime,
    ) -> None:
        """Keep readiness domain state terminal when its shared job is cancelled or exhausted."""
        if target_kind != JobTargetKind.READINESS_RUN.value or status not in {"failed", "cancelled"}:
            return
        run = connection.execute(
            "SELECT r.status,r.trip_version_id,t.current_version_id FROM readiness_runs r "
            "JOIN trips t ON t.id=r.trip_id WHERE r.id=?",
            (target_id,),
        ).fetchone()
        if run is None or run["status"] not in {"queued", "running"}:
            return
        domain_status = status
        domain_code = error_code
        domain_message = (error_message or "")[:500] or None
        if status == "failed" and run["trip_version_id"] != run["current_version_id"]:
            domain_status = "stale"
            domain_code = "trip_version_changed"
            domain_message = "行程版本已变化，准备清单已过期"
        connection.execute(
            "UPDATE readiness_runs SET status=?,cancel_requested=CASE WHEN ?='cancelled' THEN 1 ELSE cancel_requested END,"
            "summary_json=COALESCE(summary_json,'{}'),error_code=?,error_message=?,finished_at=COALESCE(finished_at,?),updated_at=? "
            "WHERE id=? AND status IN ('queued','running')",
            (domain_status, domain_status, domain_code, domain_message,
             now.isoformat(), now.isoformat(), target_id),
        )

    @staticmethod
    def _from_row(row: sqlite3.Row) -> Job:
        return Job(
            id=row["id"], target_kind=JobTargetKind(row["target_kind"]), target_id=row["target_id"],
            job_type=JobType(row["job_type"]), status=JobStatus(row["status"]),
            attempt_count=row["attempt_count"], max_attempts=row["max_attempts"],
            lease_owner=row["lease_owner"], lease_expires_at=row["lease_expires_at"],
            cancel_requested=bool(row["cancel_requested"]),
        )
