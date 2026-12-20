"""Idempotent storage for queued planning requests and shared jobs."""

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import uuid
from typing import Any

from pydantic import ValidationError

from ..db import Database
from ..models.jobs import JobStatus, JobTargetKind, JobType
from ..models.planning import (
    PlanningKnowledgeSnapshot,
    PlanningProviderResult,
    PlanningResult,
    PlanningRunStatus,
    planning_request_hash,
    planning_request_summary,
)
from ..models.planning_request import (
    IDEMPOTENCY_KEY_PATTERN,
    MAX_PLANNING_REQUEST_BYTES,
    PlanningRequestError,
    PlanningRequestLeaseLost,
    PlanningRequestSnapshot,
    SUMMARY_FIELDS,
    planning_request_status,
    public_planning_error_code,
    safe_planning_error_code,
    safe_planning_error_message,
)
from ..models.schemas import TripPlan, TripRequest
from .job_repository import Job, JobRepository
from .planning_repository import PlanningRunRepository


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class PlanningRequestAttempt:
    request_id: str
    job_id: str
    run_id: str
    lease_owner: str
    attempt_count: int
    request_hash: str
    call_budget: int
    request: TripRequest


@dataclass(frozen=True)
class PlanningRequestPublished:
    trip_id: str
    trip_version_id: str
    version_no: int


_SNAPSHOT_SELECT = """SELECT
    request.id,request.job_id,request.request_hash,request.request_summary_json,
    request.planning_run_id,request.trip_id,request.trip_version_id,request.error_code,
    request.created_at,request.updated_at,request.started_at,request.finished_at,
    job.status AS job_status,job.error_code AS job_error_code,
    version.id AS available_version_id,version.version_no,
    version.created_by_job_id AS version_created_by_job_id,
    version.planning_run_id AS version_planning_run_id,
    trip.id AS available_trip_id,identity.server_id
FROM planning_requests AS request
LEFT JOIN jobs AS job ON job.id=request.job_id
LEFT JOIN trip_versions AS version
       ON version.id=request.trip_version_id AND version.trip_id=request.trip_id
LEFT JOIN trips AS trip ON trip.id=request.trip_id
LEFT JOIN server_identity AS identity ON identity.id=1
"""


class PlanningRequestRepository:
    """Create and recover requests without ever persisting a raw key."""

    def __init__(self, database: Database, *, server_id: str | None = None) -> None:
        self.database = database
        self.server_id = server_id
        self.jobs = JobRepository(database)

    def create(
        self, idempotency_key: str, request: TripRequest | dict[str, Any]
    ) -> tuple[PlanningRequestSnapshot, bool]:
        key_hash = self._key_hash(idempotency_key)
        normalized = self._normalize_request(request)
        private_request_json = _canonical_json(normalized.model_dump(mode="json"))
        if len(private_request_json.encode("utf-8")) > MAX_PLANNING_REQUEST_BYTES:
            raise PlanningRequestError("planning_request_too_large")
        summary = planning_request_summary(normalized)
        request_hash = planning_request_hash(normalized)
        summary_json = _canonical_json(summary)

        with self.database.transaction() as connection:
            existing = connection.execute(
                "SELECT id,request_hash FROM planning_requests WHERE idempotency_key_hash=?",
                (key_hash,),
            ).fetchone()
            if existing is not None:
                if existing["request_hash"] != request_hash:
                    raise PlanningRequestError("idempotency_conflict")
                snapshot = self._snapshot_in_connection(connection, existing["id"])
                return snapshot, True

            request_id = str(uuid.uuid4())
            job_id = str(uuid.uuid4())
            now = _utc_now().isoformat()
            # job_id is a deferred FK so the request can be inserted first and
            # the shared Job can point back to it in the same SQLite commit.
            connection.execute(
                """INSERT INTO planning_requests(
                       id,idempotency_key_hash,request_hash,request_summary_json,
                       private_request_json,job_id,created_at,updated_at
                   ) VALUES(?,?,?,?,?,?,?,?)""",
                (
                    request_id,
                    key_hash,
                    request_hash,
                    summary_json,
                    private_request_json,
                    job_id,
                    now,
                    now,
                ),
            )
            inserted_job_id, created = self.jobs.enqueue_in_connection(
                connection,
                JobTargetKind.PLANNING_REQUEST,
                request_id,
                JobType.TRIP_PLAN,
                max_attempts=1,
                job_id=job_id,
            )
            if not created or inserted_job_id != job_id:
                raise RuntimeError("planning request job was not created atomically")
            return self._snapshot_in_connection(connection, request_id), False

    def get(self, request_id: str) -> PlanningRequestSnapshot | None:
        with closing(self.database.connect()) as connection:
            return self._snapshot_in_connection(connection, request_id)

    def get_by_key(self, idempotency_key: str) -> PlanningRequestSnapshot | None:
        key_hash = self._key_hash(idempotency_key)
        with closing(self.database.connect()) as connection:
            row = connection.execute(
                "SELECT id FROM planning_requests WHERE idempotency_key_hash=?", (key_hash,)
            ).fetchone()
            return self._snapshot_in_connection(connection, row["id"]) if row else None

    def list_recent(self, *, limit: int = 10) -> dict[str, Any]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 20:
            raise PlanningRequestError("invalid_limit")
        with closing(self.database.connect()) as connection:
            rows = connection.execute(
                _SNAPSHOT_SELECT
                + " ORDER BY request.created_at DESC,request.id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            snapshots = [
                self._snapshot_from_row(row, server_id=self.server_id) for row in rows
            ]
        return {
            "schema_version": 1,
            "requests": [snapshot.as_dict() for snapshot in snapshots],
            "limit": limit,
        }

    def begin_attempt(
        self,
        job: Job,
        *,
        call_budget: int,
        now: datetime | None = None,
    ) -> PlanningRequestAttempt:
        """Fence the leased request, validate its saved body, and start its run."""
        if isinstance(call_budget, bool) or not isinstance(call_budget, int) or call_budget < 0:
            raise PlanningRequestError("planning_result_invalid")
        with self.database.transaction() as connection:
            current = now or datetime.now(timezone.utc)
            current_iso = current.isoformat()
            if self._leased_job_row(connection, job, current_iso) is None:
                raise PlanningRequestLeaseLost("planning request lease is no longer writable")
            request_row = connection.execute(
                "SELECT * FROM planning_requests WHERE id=? AND job_id=?",
                (job.target_id, job.id),
            ).fetchone()
            if request_row is None:
                raise PlanningRequestError("planning_request_corrupt")
            if (
                request_row["private_request_json"] is None
                or request_row["planning_run_id"] is not None
                or request_row["started_at"] is not None
                or request_row["finished_at"] is not None
                or request_row["trip_id"] is not None
                or request_row["trip_version_id"] is not None
            ):
                raise PlanningRequestError("planning_request_corrupt")
            normalized = self._decode_private_request(request_row)
            run_id = str(uuid.uuid4())
            summary_json = _canonical_json(planning_request_summary(normalized))
            connection.execute(
                """INSERT INTO planning_runs(
                       id,city,status,call_budget,calls_used,request_hash,
                       request_summary_json,created_at,started_at
                   ) VALUES(?,?,'running',?,0,?,?,?,?)""",
                (
                    run_id,
                    normalized.city,
                    call_budget,
                    request_row["request_hash"],
                    summary_json,
                    current_iso,
                    current_iso,
                ),
            )
            updated = connection.execute(
                """UPDATE planning_requests
                      SET planning_run_id=?,started_at=?,updated_at=?
                    WHERE id=? AND job_id=? AND private_request_json IS NOT NULL
                      AND planning_run_id IS NULL AND started_at IS NULL AND finished_at IS NULL""",
                (run_id, current_iso, current_iso, job.target_id, job.id),
            )
            if updated.rowcount != 1:
                raise PlanningRequestLeaseLost("planning request changed before attempt start")
        return PlanningRequestAttempt(
            request_id=job.target_id,
            job_id=job.id,
            run_id=run_id,
            lease_owner=job.lease_owner or "",
            attempt_count=job.attempt_count,
            request_hash=request_row["request_hash"],
            call_budget=call_budget,
            request=normalized,
        )

    def record_knowledge_snapshot_for_attempt(
        self,
        job: Job,
        attempt: PlanningRequestAttempt,
        run_id: str,
        snapshot: PlanningKnowledgeSnapshot | Any,
        *,
        now: datetime | None = None,
    ) -> None:
        """Persist Planner input knowledge only while its exact Job lease is valid."""
        with self.database.transaction() as connection:
            current_iso = (now or datetime.now(timezone.utc)).isoformat()
            if self._leased_job_row(connection, job, current_iso) is None:
                raise PlanningRequestLeaseLost("planning request lease is no longer writable")
            if (
                attempt.run_id != run_id
                or self._attempt_request_row(connection, job, attempt) is None
            ):
                raise PlanningRequestLeaseLost("planning request attempt is no longer writable")
            PlanningRunRepository.record_knowledge_snapshot_in_connection(
                connection, run_id, snapshot, now=current_iso
            )

    def publish_success(
        self,
        job: Job,
        attempt: PlanningRequestAttempt,
        trip_repository,
        result: PlanningResult,
        plan: TripPlan,
        *,
        now: datetime | None = None,
    ) -> PlanningRequestPublished | None:
        """Atomically publish trip, provenance, request binding, and Job success.

        A ``None`` return means this attempt lost its owner/attempt/expiry/cancel
        fence.  No database changes from this transaction are committed in that
        case, so a late Planner result cannot become a second TripVersion.
        """
        if attempt.request_id != job.target_id or attempt.job_id != job.id:
            raise PlanningRequestError("planning_request_corrupt")
        if result.run_id != attempt.run_id or result.status not in {
            PlanningRunStatus.SUCCESS,
            PlanningRunStatus.PARTIAL,
        }:
            raise PlanningRequestError("planning_result_invalid")
        if (
            isinstance(result.calls_used, bool)
            or not isinstance(result.calls_used, int)
            or result.calls_used < 0
            or result.calls_used > attempt.call_budget
        ):
            raise PlanningRequestError("planning_result_invalid")

        with self.database.transaction() as connection:
            current_iso = (now or _utc_now()).isoformat()
            job_row = self._leased_job_row(connection, job, current_iso)
            if job_row is None:
                return None
            request_row = self._attempt_request_row(connection, job, attempt)
            if request_row is None:
                return None
            run = connection.execute(
                "SELECT call_budget,status FROM planning_runs WHERE id=?",
                (attempt.run_id,),
            ).fetchone()
            if run is None or run["status"] != "running" or run["call_budget"] != attempt.call_budget:
                raise PlanningRequestError("planning_result_invalid")

            if result.knowledge_context is not None:
                PlanningRunRepository.record_knowledge_snapshot_in_connection(
                    connection,
                    attempt.run_id,
                    result.knowledge_context.to_snapshot(),
                    now=current_iso,
                )
            PlanningRunRepository.record_results_in_connection(
                connection, attempt.run_id, result.sources, now=current_iso
            )
            trip_id = trip_repository.save_in_connection(
                connection,
                plan,
                planning_run_id=attempt.run_id,
                planning_status=result.status.value,
                planning_calls_used=result.calls_used,
                planning_summary={"sources": result.source_dicts()},
                planning_error_code=result.error_code,
                planning_knowledge_used_refs=result.knowledge_used_refs,
                created_by_job_id=job.id,
            )
            version = connection.execute(
                """SELECT t.current_version_id,v.version_no,v.created_by_job_id,v.planning_run_id
                     FROM trips t JOIN trip_versions v ON v.id=t.current_version_id
                    WHERE t.id=? AND v.trip_id=t.id""",
                (trip_id,),
            ).fetchone()
            if (
                version is None
                or version["created_by_job_id"] != job.id
                or version["planning_run_id"] != attempt.run_id
            ):
                raise PlanningRequestError("planning_result_invalid")

            # Saving the run, sources, refs and TripVersion can take long
            # enough for this lease to expire. SQLite's write lock prevents
            # heartbeats from extending it while this transaction is open, so
            # the final CAS must compare against a fresh clock reading rather
            # than the timestamp captured at transaction entry. An explicit
            # ``now`` remains fixed for deterministic repository tests.
            publish_iso = (now or _utc_now()).isoformat()

            request_updated = connection.execute(
                """UPDATE planning_requests
                      SET trip_id=?,trip_version_id=?,error_code=NULL,
                          private_request_json=NULL,finished_at=?,updated_at=?
                    WHERE id=? AND job_id=? AND planning_run_id=?
                      AND private_request_json IS NOT NULL AND finished_at IS NULL""",
                (
                    trip_id,
                    version["current_version_id"],
                    publish_iso,
                    publish_iso,
                    attempt.request_id,
                    job.id,
                    attempt.run_id,
                ),
            )
            if request_updated.rowcount != 1:
                raise PlanningRequestLeaseLost("planning request changed before publish")
            job_updated = connection.execute(
                """UPDATE jobs
                      SET status='succeeded',lease_owner=NULL,lease_expires_at=NULL,
                          error_code=NULL,error_message=NULL,updated_at=?
                    WHERE id=? AND target_kind='planning_request' AND target_id=?
                      AND job_type='trip_plan' AND status='leased' AND lease_owner=?
                      AND attempt_count=? AND max_attempts=1 AND cancel_requested=0
                      AND lease_expires_at>?""",
                (
                    publish_iso,
                    job.id,
                    job.target_id,
                    attempt.lease_owner,
                    attempt.attempt_count,
                    publish_iso,
                ),
            )
            if job_updated.rowcount != 1:
                raise PlanningRequestLeaseLost("planning request lease was lost before publish")
            return PlanningRequestPublished(
                trip_id=trip_id,
                trip_version_id=version["current_version_id"],
                version_no=version["version_no"],
            )

    def finish_failure(
        self,
        job: Job,
        attempt: PlanningRequestAttempt | None,
        *,
        error_code: str,
        sources: tuple[PlanningProviderResult[Any], ...] = (),
        calls_used: int = 0,
        summary: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> bool:
        """Finish a failed attempt only under its current shared-job fence."""
        safe_code = safe_planning_error_code(error_code)
        with self.database.transaction() as connection:
            current_iso = (now or _utc_now()).isoformat()
            job_row = self._leased_job_row(connection, job, current_iso)
            if job_row is None:
                return False
            request_row = connection.execute(
                "SELECT * FROM planning_requests WHERE id=? AND job_id=?",
                (job.target_id, job.id),
            ).fetchone()
            if request_row is None or request_row["finished_at"] is not None:
                return False
            run_id = attempt.run_id if attempt is not None else request_row["planning_run_id"]
            if attempt is not None and (
                attempt.request_id != job.target_id
                or attempt.job_id != job.id
                or attempt.lease_owner != job.lease_owner
                or attempt.attempt_count != job.attempt_count
                or request_row["planning_run_id"] != attempt.run_id
            ):
                return False
            bounded_calls = max(0, int(calls_used))
            if run_id:
                run = connection.execute(
                    "SELECT call_budget,status FROM planning_runs WHERE id=?", (run_id,)
                ).fetchone()
                if run is None:
                    return False
                if run["status"] != "running":
                    return False
                bounded_calls = min(bounded_calls, int(run["call_budget"]))
                PlanningRunRepository.record_results_in_connection(
                    connection, run_id, sources, now=current_iso
                )
                safe_summary = summary or {
                    "sources": [source.public_dict() for source in sources]
                }
            # Source persistence is part of this transaction and can itself
            # outlive the lease while renewal is blocked by SQLite's write
            # lock. Do not let a stale failure close the run/request either.
            failure_iso = (now or _utc_now()).isoformat()
            if run_id:
                connection.execute(
                    """UPDATE planning_runs
                          SET status='failed',calls_used=?,error_code=?,summary_json=?,finished_at=?
                        WHERE id=? AND status='running'""",
                    (
                        bounded_calls,
                        safe_code,
                        json.dumps(safe_summary, ensure_ascii=False, sort_keys=True),
                        failure_iso,
                        run_id,
                    ),
                )
                connection.execute(
                    "DELETE FROM planning_knowledge_refs WHERE planning_run_id=?", (run_id,)
                )
            request_updated = connection.execute(
                """UPDATE planning_requests
                      SET error_code=?,private_request_json=NULL,finished_at=?,updated_at=?
                    WHERE id=? AND job_id=? AND finished_at IS NULL""",
                (safe_code, failure_iso, failure_iso, job.target_id, job.id),
            )
            if request_updated.rowcount != 1:
                return False
            job_updated = connection.execute(
                """UPDATE jobs
                      SET status='failed',lease_owner=NULL,lease_expires_at=NULL,
                          error_code=?,error_message=?,updated_at=?
                    WHERE id=? AND target_kind='planning_request' AND target_id=?
                      AND job_type='trip_plan' AND status='leased' AND lease_owner=?
                      AND attempt_count=? AND max_attempts=1 AND cancel_requested=0
                      AND lease_expires_at>?""",
                (
                    safe_code,
                    safe_planning_error_message(safe_code),
                    failure_iso,
                    job.id,
                    job.target_id,
                    job.lease_owner,
                    job.attempt_count,
                    failure_iso,
                ),
            )
            if job_updated.rowcount != 1:
                raise PlanningRequestLeaseLost("planning request lease was lost before failure publish")
            return True

    @staticmethod
    def _leased_job_row(connection, job: Job, now_iso: str):
        if (
            job.target_kind != JobTargetKind.PLANNING_REQUEST
            or job.job_type != JobType.TRIP_PLAN
            or job.status != JobStatus.LEASED
            or job.max_attempts != 1
            or job.attempt_count != 1
            or not job.lease_owner
        ):
            return None
        return connection.execute(
            """SELECT * FROM jobs
                WHERE id=? AND target_kind='planning_request' AND target_id=?
                  AND job_type='trip_plan' AND status='leased' AND lease_owner=?
                  AND attempt_count=? AND max_attempts=1 AND cancel_requested=0
                  AND lease_expires_at>?""",
            (job.id, job.target_id, job.lease_owner, job.attempt_count, now_iso),
        ).fetchone()

    def _attempt_request_row(self, connection, job: Job, attempt: PlanningRequestAttempt):
        if (
            attempt.request_id != job.target_id
            or attempt.job_id != job.id
            or attempt.lease_owner != job.lease_owner
            or attempt.attempt_count != job.attempt_count
        ):
            return None
        row = connection.execute(
            "SELECT * FROM planning_requests WHERE id=? AND job_id=?",
            (attempt.request_id, attempt.job_id),
        ).fetchone()
        if (
            row is None
            or row["planning_run_id"] != attempt.run_id
            or row["started_at"] is None
            or row["finished_at"] is not None
            or row["private_request_json"] is None
            or row["trip_id"] is not None
            or row["trip_version_id"] is not None
        ):
            return None
        stored_request = self._decode_private_request(row)
        if (
            row["request_hash"] != attempt.request_hash
            or planning_request_hash(stored_request) != attempt.request_hash
            or planning_request_hash(attempt.request) != attempt.request_hash
        ):
            raise PlanningRequestError("planning_request_corrupt")
        return row

    @classmethod
    def _decode_private_request(cls, row: Any) -> TripRequest:
        raw = row["private_request_json"]
        if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_PLANNING_REQUEST_BYTES:
            raise PlanningRequestError("planning_request_corrupt")
        try:
            decoded = json.loads(raw)
            request = TripRequest.model_validate(decoded)
            summary = json.loads(row["request_summary_json"])
        except (TypeError, ValueError, ValidationError, json.JSONDecodeError) as exc:
            raise PlanningRequestError("planning_request_corrupt") from exc
        normalized = _canonical_json(request.model_dump(mode="json"))
        if (
            normalized != raw
            or planning_request_hash(request) != row["request_hash"]
            or summary != planning_request_summary(request)
        ):
            raise PlanningRequestError("planning_request_corrupt")
        return request

    @staticmethod
    def _key_hash(idempotency_key: str) -> str:
        if not isinstance(idempotency_key, str) or not IDEMPOTENCY_KEY_PATTERN.fullmatch(
            idempotency_key
        ):
            raise PlanningRequestError("invalid_idempotency_key")
        return _sha256_text(idempotency_key)

    @staticmethod
    def _normalize_request(request: TripRequest | dict[str, Any]) -> TripRequest:
        try:
            return TripRequest.model_validate(request)
        except (ValidationError, TypeError, ValueError) as exc:
            raise PlanningRequestError("invalid_request") from exc

    def _snapshot_in_connection(
        self, connection, request_id: str
    ) -> PlanningRequestSnapshot | None:
        row = connection.execute(_SNAPSHOT_SELECT + " WHERE request.id=?", (request_id,)).fetchone()
        if row is None:
            return None
        if row["job_status"] is None:
            raise PlanningRequestError("request_job_missing")
        server_id = self.server_id or row["server_id"]
        if not server_id:
            raise PlanningRequestError("server_identity_missing")
        return self._snapshot_from_row(row, server_id=server_id)

    def _snapshot_from_row(
        self, row, *, server_id: str | None = None
    ) -> PlanningRequestSnapshot:
        try:
            stored_summary = json.loads(row["request_summary_json"])
        except (TypeError, json.JSONDecodeError) as exc:
            raise PlanningRequestError("stored_request_invalid") from exc
        if not isinstance(stored_summary, dict):
            raise PlanningRequestError("stored_request_invalid")
        summary = {key: stored_summary[key] for key in SUMMARY_FIELDS if key in stored_summary}
        if len(summary) != len(SUMMARY_FIELDS):
            raise PlanningRequestError("stored_request_invalid")

        status = planning_request_status(row["job_status"], row["job_error_code"])
        error_code = public_planning_error_code(
            status, row["job_error_code"], row["error_code"]
        )
        resolved_server_id = server_id or row["server_id"]
        if not resolved_server_id:
            raise PlanningRequestError("server_identity_missing")
        available = bool(
            row["job_status"] == "succeeded"
            and row["trip_id"]
            and row["trip_version_id"]
            and row["available_trip_id"]
            and row["available_version_id"]
            and row["version_created_by_job_id"] == row["job_id"]
            and row["planning_run_id"]
            and row["version_planning_run_id"] == row["planning_run_id"]
        )
        return PlanningRequestSnapshot(
            request_id=row["id"],
            job_id=row["job_id"],
            status=status,
            server_id=resolved_server_id,
            request_hash=row["request_hash"],
            request_summary=summary,
            planning_run_id=row["planning_run_id"],
            trip_id=row["trip_id"],
            trip_version_id=row["trip_version_id"],
            version_no=row["version_no"] if available else None,
            result_available=available,
            error_code=error_code,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            started_at=row["started_at"],
            finished_at=row["finished_at"],
        )
