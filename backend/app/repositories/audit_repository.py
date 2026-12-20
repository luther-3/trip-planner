"""Short-transaction persistence for audit runs and their evidence graph."""

from datetime import datetime, timezone
import hashlib
import json
import uuid

from ..db import Database
from ..models.jobs import JobTargetKind, JobType
from .job_repository import JobRepository


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class AuditRepository:
    def __init__(self, database: Database) -> None:
        self.database = database
        self.jobs = JobRepository(database)

    def create_run(self, trip_id: str, *, idempotency_key: str, request: dict, config: dict, max_attempts: int = 2,
                   previous_run_id: str | None = None) -> tuple[dict, bool]:
        now = datetime.now(timezone.utc).isoformat()
        request_hash = _hash(json.dumps(request, sort_keys=True, separators=(",", ":")))
        key_hash = _hash(idempotency_key)
        with self.database.transaction() as connection:
            existing = connection.execute("SELECT * FROM audit_runs WHERE trip_id=? AND idempotency_key_hash=?", (trip_id, key_hash)).fetchone()
            if existing:
                if existing["request_hash"] != request_hash:
                    raise ValueError("idempotency_conflict")
                return self._run_dict(existing), True
            version = connection.execute(
                "SELECT t.current_version_id,v.version_no,v.plan_hash FROM trips t JOIN trip_versions v ON v.id=t.current_version_id WHERE t.id=?", (trip_id,)
            ).fetchone()
            if version is None:
                raise KeyError("trip not found")
            run_id = str(uuid.uuid4())
            connection.execute(
                "INSERT INTO audit_runs(id,trip_id,trip_version_id,trip_version_no,plan_hash,status,idempotency_key_hash,request_hash,config_snapshot,previous_run_id,created_at,updated_at) VALUES (?,?,?,?,?,'queued',?,?,?,?,?,?)",
                (run_id, trip_id, version["current_version_id"], version["version_no"], version["plan_hash"], key_hash, request_hash, json.dumps(config, sort_keys=True), previous_run_id, now, now),
            )
            job_id, _ = self.jobs.enqueue_in_connection(connection, JobTargetKind.AUDIT_RUN, run_id, JobType.TRIP_AUDIT, max_attempts=max_attempts)
            row = connection.execute("SELECT * FROM audit_runs WHERE id=?", (run_id,)).fetchone()
        result = self._run_dict(row); result["job_id"] = job_id
        return result, False

    def get_run(self, run_id: str) -> dict | None:
        with self.database.connect() as connection:
            row = connection.execute("SELECT * FROM audit_runs WHERE id=?", (run_id,)).fetchone()
        return self._run_dict(row) if row else None

    def get_detail(self, run_id: str) -> dict | None:
        run = self.get_run(run_id)
        if run is None:
            return None
        with self.database.connect() as connection:
            findings = [dict(row) for row in connection.execute("SELECT id,rule_code,target_kind,target_pointer,target_label,target_hash,status,severity,message,details_json,checked_at,error_code FROM audit_findings WHERE audit_run_id=? ORDER BY severity DESC,id", (run_id,))]
            evidence = [dict(row) for row in connection.execute("SELECT id,finding_id,source_kind,authority_level,source_ref,source_url,title,excerpt,fact_json,captured_at,valid_until,is_stale FROM audit_evidence WHERE finding_id IN (SELECT id FROM audit_findings WHERE audit_run_id=?)", (run_id,))]
            suggestions = [dict(row) for row in connection.execute("SELECT id,finding_id,kind,summary,rationale,base_plan_hash,operations_json,created_at FROM audit_patch_suggestions WHERE audit_run_id=?", (run_id,))]
            readiness = [dict(row) for row in connection.execute("SELECT id,finding_id,target_pointer,requirement_status,reservation_type,official_url,release_time_text,real_name_required,deadline_text,checked_at FROM audit_booking_readiness WHERE audit_run_id=?", (run_id,))]
        run.update({"findings": findings, "evidence": evidence, "suggestions": suggestions, "booking_readiness": readiness})
        return run

    def mark_running(self, run_id: str) -> bool:
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as c:
            result = c.execute("UPDATE audit_runs SET status='running',started_at=COALESCE(started_at,?),updated_at=? WHERE id=? AND status='queued'", (now, now, run_id))
        return result.rowcount == 1

    def request_cancel(self, run_id: str) -> bool:
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as c:
            result = c.execute("UPDATE audit_runs SET cancel_requested=1,updated_at=? WHERE id=? AND status IN ('queued','running')", (now, run_id))
            c.execute("UPDATE jobs SET cancel_requested=1,status=CASE WHEN status IN ('queued','retry_wait') THEN 'cancelled' ELSE status END,updated_at=? WHERE target_kind='audit_run' AND target_id=? AND status IN ('queued','retry_wait','leased')", (now, run_id))
            c.execute("UPDATE audit_runs SET status='cancelled',finished_at=?,updated_at=? WHERE id=? AND status='queued'", (now, now, run_id))
        return result.rowcount == 1

    def save_summary(self, run_id: str, *, status: str, summary: dict, error_code: str | None = None) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as c:
            c.execute("UPDATE audit_runs SET status=?,summary_json=?,error_code=?,finished_at=?,updated_at=? WHERE id=? AND status IN ('queued','running')", (status, json.dumps(summary, ensure_ascii=False, sort_keys=True), error_code, now, now, run_id))

    def save_finding(self, *, run_id: str, finding: dict, evidence: list[dict] | None = None) -> None:
        with self.database.transaction() as c:
            c.execute("INSERT OR REPLACE INTO audit_findings(id,audit_run_id,rule_code,target_kind,target_pointer,target_label,target_hash,status,severity,message,details_json,checked_at,error_code) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", (finding["id"], run_id, finding["rule_code"], finding["target_kind"], finding["target_pointer"], finding["target_label"], finding["target_hash"], finding["status"], finding["severity"], finding["message"], json.dumps(finding.get("details", {}), ensure_ascii=False), finding["checked_at"], finding.get("error_code")))
            for item in evidence or []:
                c.execute("INSERT INTO audit_evidence(id,finding_id,source_kind,authority_level,source_ref,source_url,title,excerpt,fact_json,captured_at,valid_until,content_hash,is_stale) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", (item["id"], finding["id"], item["source_kind"], item["authority_level"], item["source_ref"], item.get("source_url"), item.get("title"), (item.get("excerpt") or "")[:2000], json.dumps(item.get("fact", {}), ensure_ascii=False), item["captured_at"], item.get("valid_until"), item["content_hash"], int(item.get("is_stale", False))))

    def record_source_attempt(
        self, run_id: str, *, provider: str, purpose: str, target_pointer: str,
        status: str, attempt_no: int = 1, error_code: str | None = None,
        error_message: str | None = None,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as c:
            c.execute(
                """INSERT INTO audit_source_attempts(
                    id,audit_run_id,provider,purpose,target_pointer,status,attempt_no,
                    error_code,error_message,started_at,finished_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    str(uuid.uuid4()), run_id, provider, purpose, target_pointer,
                    status, attempt_no, error_code,
                    (error_message or "")[:500] or None, now, now,
                ),
            )

    def save_booking_readiness(self, run_id: str, readiness: dict) -> None:
        with self.database.transaction() as c:
            c.execute(
                """INSERT OR REPLACE INTO audit_booking_readiness(
                    id,audit_run_id,finding_id,target_pointer,requirement_status,
                    reservation_type,official_url,release_time_text,real_name_required,
                    deadline_text,checked_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    readiness["id"], run_id, readiness.get("finding_id"),
                    readiness["target_pointer"], readiness["requirement_status"],
                    readiness["reservation_type"], readiness.get("official_url"),
                    readiness.get("release_time_text"),
                    None if readiness.get("real_name_required") is None else int(readiness["real_name_required"]),
                    readiness.get("deadline_text"), readiness["checked_at"],
                ),
            )

    def get_suggestion(self, run_id: str, suggestion_id: str) -> dict | None:
        with self.database.connect() as connection:
            row = connection.execute("SELECT * FROM audit_patch_suggestions WHERE id=? AND audit_run_id=?", (suggestion_id, run_id)).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["operations"] = json.loads(result.pop("operations_json"))
        return result

    @staticmethod
    def _run_dict(row) -> dict:
        return {"id": row["id"], "trip_id": row["trip_id"], "trip_version_id": row["trip_version_id"], "trip_version_no": row["trip_version_no"], "plan_hash": row["plan_hash"], "status": row["status"], "cancel_requested": bool(row["cancel_requested"]), "created_at": row["created_at"], "started_at": row["started_at"], "finished_at": row["finished_at"], "summary": json.loads(row["summary_json"]) if row["summary_json"] else None}
