"""Append-only ticket runs, items and evidence with version/idempotency guards."""
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import uuid

from ..db import Database
from ..models.jobs import JobTargetKind, JobType
from ..models.ticket import TicketItem
from ..services.ticket_policy import ticket_expiry_state
from .job_repository import JobRepository
from .ticket_evidence_repository import TicketEvidenceError, contains_sensitive_identifier, sanitize_ticket_url


def _hash(value) -> str:
    raw = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class TicketRepositoryError(RuntimeError):
    def __init__(self, code: str, message: str = "ticket repository error") -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


class TicketRepository:
    def __init__(self, database: Database, *, max_items: int = 100, job_max_attempts: int = 2) -> None:
        self.database = database
        self.jobs = JobRepository(database)
        self.max_items = max_items
        self.job_max_attempts = job_max_attempts

    def create_run(self, trip_id: str, *, idempotency_key: str, request: dict | None = None,
                   config: dict | None = None, audit_run_id: str | None = None,
                   extractor_version: str = "ticket-rule-extraction-v1", rules_version: str = "ticket-rules-v1") -> tuple[dict, bool]:
        request = request or {}
        config = config or {}
        key_hash = _hash(idempotency_key)
        request_hash = _hash(request)
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as c:
            existing = c.execute("SELECT * FROM ticket_runs WHERE trip_id=? AND idempotency_key_hash=?", (trip_id, key_hash)).fetchone()
            if existing:
                if existing["request_hash"] != request_hash:
                    raise TicketRepositoryError("idempotency_conflict")
                return self._run_dict(existing), True
            version = c.execute("SELECT t.current_version_id,v.version_no,v.plan_hash FROM trips t JOIN trip_versions v ON v.id=t.current_version_id WHERE t.id=?", (trip_id,)).fetchone()
            if version is None:
                raise TicketRepositoryError("trip_not_found")
            if audit_run_id:
                audit = c.execute("SELECT trip_id,trip_version_id,plan_hash,status FROM audit_runs WHERE id=?", (audit_run_id,)).fetchone()
                if audit is None or audit["trip_id"] != trip_id or audit["trip_version_id"] != version["current_version_id"] or audit["plan_hash"] != version["plan_hash"] or audit["status"] not in {"completed", "partial"}:
                    raise TicketRepositoryError("audit_incompatible")
            run_id = str(uuid.uuid4())
            c.execute("INSERT INTO ticket_runs(id,trip_id,trip_version_id,trip_version_no,plan_hash,audit_run_id,config_snapshot,provider_budget_json,extractor_version,rules_version,status,idempotency_key_hash,request_hash,created_at,updated_at) VALUES(?,?,?,?,?,?,?, ?,?,?, 'queued',?,?,?,?)", (run_id, trip_id, version["current_version_id"], version["version_no"], version["plan_hash"], audit_run_id, json.dumps(config, ensure_ascii=False, sort_keys=True), json.dumps({"max_items": self.max_items, "max_external_calls": config.get("max_external_calls", 60)}, sort_keys=True), extractor_version, rules_version, key_hash, request_hash, now, now))
            job_id, _ = self.jobs.enqueue_in_connection(c, JobTargetKind.TICKET_RUN, run_id, JobType.TICKET_RESEARCH, max_attempts=self.job_max_attempts)
            row = c.execute("SELECT * FROM ticket_runs WHERE id=?", (run_id,)).fetchone()
        result = self._run_dict(row)
        result["job_id"] = job_id
        return result, False

    def get_run(self, run_id: str) -> dict | None:
        with closing(self.database.connect()) as c:
            row = c.execute("SELECT * FROM ticket_runs WHERE id=?", (run_id,)).fetchone()
        return self._run_dict(row) if row else None

    def get_current(self, trip_id: str, *, now: datetime | None = None) -> dict | None:
        with closing(self.database.connect()) as c:
            row = c.execute("SELECT r.* FROM ticket_runs r JOIN trips t ON t.id=r.trip_id AND t.current_version_id=r.trip_version_id JOIN trip_versions v ON v.id=r.trip_version_id AND v.plan_hash=r.plan_hash WHERE r.trip_id=? AND r.status IN ('ready','partial','review_required') ORDER BY r.created_at DESC LIMIT 1", (trip_id,)).fetchone()
        return self.get_detail(row["id"], now=now) if row else None

    def get_detail(self, run_id: str, *, now: datetime | None = None) -> dict | None:
        run = self.get_run(run_id)
        if run is None:
            return None
        current = now or datetime.now(timezone.utc)
        with closing(self.database.connect()) as c:
            items = [dict(row) for row in c.execute("SELECT * FROM ticket_items WHERE run_id=? ORDER BY target_pointer,item_version", (run_id,))]
            evid = [dict(row) for row in c.execute("SELECT e.* FROM ticket_evidence e JOIN ticket_items i ON i.id=e.item_id WHERE i.run_id=? ORDER BY e.item_id,e.captured_at", (run_id,))]
            candidates = [dict(row) for row in c.execute("SELECT * FROM ticket_rule_candidates WHERE item_id IN (SELECT id FROM ticket_items WHERE run_id=?) ORDER BY created_at", (run_id,))]
            attempts = [dict(row) for row in c.execute("SELECT * FROM ticket_source_attempts WHERE run_id=? ORDER BY started_at", (run_id,))]
            issues = [dict(row) for row in c.execute("SELECT * FROM ticket_review_issues WHERE run_id=? ORDER BY created_at", (run_id,))]
            for row in items:
                for key in ("release_rule_json", "materials_json"):
                    row[key[:-5] if key.endswith("_json") else key] = json.loads(row.pop(key))
                item_evidence = [item for item in evid if item["item_id"] == row["id"]]
                for item in item_evidence:
                    item["is_expired"] = bool(item.get("is_stale")) or ticket_expiry_state(item.get("valid_until"), now=current) == "expired"
                row["evidence"] = item_evidence
                row["is_expired"] = ticket_expiry_state(row.get("valid_until"), item_evidence, now=current) == "expired"
                if row["is_expired"]:
                    row["stored_status"] = row["status"]
                    row["history"] = {
                        key: row.get(key)
                        for key in (
                            "status", "requirement", "real_name_status", "release_rule",
                            "official_open_at", "official_deadline", "suggested_check_at",
                            "official_url", "materials", "ticket_price_text", "rule_text",
                            "checked_at", "valid_until", "item_version",
                        )
                    }
                    row["status"] = "unknown"
                    row["requirement"] = "unknown"
                    row["real_name_status"] = "unknown"
                    row["release_rule"] = {"kind": "unknown", "timezone": "Asia/Shanghai"}
                    row["official_open_at"] = None
                    row["official_deadline"] = None
                    row["suggested_check_at"] = current.astimezone(timezone.utc).isoformat()
                    row["official_url"] = None
                    row["materials"] = []
                    row["ticket_price_text"] = None
                    row["rule_text"] = None
            for row in candidates:
                row["candidate"] = json.loads(row.pop("candidate_json")); row["evidence_spans"] = json.loads(row.pop("evidence_spans_json"))
        run.update({"items": items, "candidates": candidates, "source_attempts": attempts, "issues": issues})
        return run

    def mark_running(self, run_id: str) -> bool:
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as c:
            result = c.execute("UPDATE ticket_runs SET status='running',started_at=COALESCE(started_at,?),updated_at=? WHERE id=? AND status='queued'", (now, now, run_id))
        return result.rowcount == 1

    def save_item(self, run_id: str, item: dict, *, evidence: list[dict] | None = None,
                  candidate: dict | None = None, issues: list[dict] | None = None) -> str:
        try:
            # Validate all durable item fields before opening the write
            # transaction; this prevents bypassing the strict domain model.
            TicketItem.model_validate({"id": item.get("id", "pending"), "run_id": run_id, **item, "item_version": item.get("item_version", 1), "checked_at": item["checked_at"]})
        except Exception as exc:
            raise TicketRepositoryError("item_invalid") from exc
        with self.database.transaction() as c:
            run = c.execute("SELECT 1 FROM ticket_runs WHERE id=?", (run_id,)).fetchone()
            if run is None:
                raise TicketRepositoryError("ticket_run_not_found")
            count = c.execute("SELECT COUNT(*) FROM ticket_items WHERE run_id=?", (run_id,)).fetchone()[0]
            if count >= self.max_items:
                raise TicketRepositoryError("item_limit")
            item_id = item.get("id") or str(uuid.uuid4())
            c.execute("INSERT INTO ticket_items(id,run_id,target_pointer,target_label,target_hash,visit_date,requirement,real_name_status,release_rule_json,official_open_at,official_deadline,suggested_check_at,official_url,materials_json,ticket_price_text,rule_text,status,checked_at,valid_until,item_version) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (item_id, run_id, item["target_pointer"], item["target_label"], item["target_hash"], item["visit_date"], item["requirement"], item["real_name_status"], json.dumps(item.get("release_rule", {}), ensure_ascii=False, sort_keys=True), item.get("official_open_at"), item.get("official_deadline"), item.get("suggested_check_at"), sanitize_ticket_url(item.get("official_url")) if item.get("official_url") else None, json.dumps(item.get("materials", []), ensure_ascii=False), item.get("ticket_price_text"), item.get("rule_text"), item.get("status", "unknown"), item["checked_at"], item.get("valid_until"), item.get("item_version", 1)))
            for ev in evidence or []:
                text = ev.get("excerpt") or ""
                if contains_sensitive_identifier(text):
                    raise TicketRepositoryError("sensitive_identifier")
                c.execute("INSERT INTO ticket_evidence(id,item_id,source_kind,authority,source_ref,source_url,title,excerpt,fact_json,captured_at,valid_until,content_hash,is_stale) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", (ev.get("id", str(uuid.uuid4())), item_id, ev["source_kind"], ev["authority"], ev["source_ref"], sanitize_ticket_url(ev.get("source_url")) if ev.get("source_url") else None, ev.get("title"), text[:2000], json.dumps(ev.get("fact", {}), ensure_ascii=False, sort_keys=True), ev["captured_at"], ev.get("valid_until"), ev["content_hash"], int(ev.get("is_stale", False))))
            if candidate:
                c.execute("INSERT INTO ticket_rule_candidates(id,item_id,source_kind,candidate_json,evidence_spans_json,status,created_at) VALUES(?,?,?,?,?,'accepted',?)", (candidate.get("id", str(uuid.uuid4())), item_id, candidate.get("source_kind", "official"), json.dumps(candidate.get("candidate", candidate), ensure_ascii=False, sort_keys=True), json.dumps(candidate.get("evidence_spans", {}), ensure_ascii=False, sort_keys=True), datetime.now(timezone.utc).isoformat()))
            for issue in issues or []:
                c.execute("INSERT INTO ticket_review_issues(id,run_id,item_id,target_pointer,kind,status,details_json,created_at) VALUES(?,?,?,?,?,'open',?,?)", (str(uuid.uuid4()), run_id, item_id, issue.get("target_pointer", item["target_pointer"]), issue.get("kind", "evidence_invalid"), json.dumps(issue, ensure_ascii=False, sort_keys=True), datetime.now(timezone.utc).isoformat()))
        return item_id

    def save_source_attempt(self, run_id: str, attempt: dict) -> None:
        with self.database.transaction() as c:
            c.execute("INSERT INTO ticket_source_attempts(id,run_id,provider,purpose,target_pointer,status,attempt_no,error_code,error_message,started_at,finished_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)", (attempt.get("id", str(uuid.uuid4())), run_id, attempt["provider"], attempt["purpose"], attempt["target_pointer"], attempt["status"], attempt.get("attempt_no", 1), attempt.get("error_code"), (attempt.get("error_message") or "")[:500] or None, attempt["started_at"], attempt.get("finished_at")))

    def save_summary(self, run_id: str, *, status: str, summary: dict, error_code: str | None = None) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as c:
            c.execute("UPDATE ticket_runs SET status=?,summary_json=?,error_code=?,finished_at=?,updated_at=? WHERE id=? AND status IN ('queued','running')", (status, json.dumps(summary, ensure_ascii=False, sort_keys=True), error_code, now, now, run_id))

    def request_cancel(self, run_id: str) -> bool:
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as c:
            result = c.execute("UPDATE ticket_runs SET cancel_requested=1,status=CASE WHEN status='queued' THEN 'cancelled' ELSE status END,finished_at=CASE WHEN status='queued' THEN ? ELSE finished_at END,updated_at=? WHERE id=? AND status IN ('queued','running')", (now, now, run_id))
            c.execute("UPDATE jobs SET cancel_requested=1,status=CASE WHEN status IN ('queued','retry_wait') THEN 'cancelled' ELSE status END,updated_at=? WHERE target_kind='ticket_run' AND target_id=? AND status IN ('queued','retry_wait','leased')", (now, run_id))
        return result.rowcount == 1

    def add_user_evidence(self, item_id: str, *, text: str, source_url: str | None, selected_target: str, idempotency_key: str) -> str:
        if contains_sensitive_identifier(text):
            raise TicketRepositoryError("sensitive_identifier")
        try:
            cleaned = sanitize_ticket_url(source_url) if source_url else None
        except TicketEvidenceError as exc:
            raise TicketRepositoryError(exc.code) from exc
        with self.database.transaction() as c:
            target = c.execute("SELECT target_label FROM ticket_items WHERE id=?", (item_id,)).fetchone()
            if target is None:
                raise TicketRepositoryError("ticket_item_not_found")
            if target["target_label"].casefold() != selected_target.strip().casefold():
                raise TicketRepositoryError("identity_target_mismatch")
            evidence_id = _hash(f"{item_id}|{idempotency_key}")
            existing = c.execute("SELECT content_hash FROM ticket_user_evidence WHERE id=?", (evidence_id,)).fetchone()
            request_hash = _hash({"text": text, "source_url": cleaned, "selected_target": selected_target.strip()})
            if existing:
                if existing["content_hash"] != request_hash:
                    raise TicketRepositoryError("idempotency_conflict")
                return evidence_id
            c.execute("INSERT INTO ticket_user_evidence(id,item_id,source_url,user_text,selected_target,content_hash,created_at) VALUES(?,?,?,?,?,?,?)", (evidence_id, item_id, cleaned, text[:10000], selected_target[:200], request_hash, datetime.now(timezone.utc).isoformat()))
        return evidence_id

    def list_issues(self, *, run_id: str | None = None, status: str = "open") -> list[dict]:
        with self.database.connect() as c:
            if run_id:
                rows = c.execute("SELECT * FROM ticket_review_issues WHERE run_id=? AND status=? ORDER BY created_at", (run_id, status)).fetchall()
            else:
                rows = c.execute("SELECT * FROM ticket_review_issues WHERE status=? ORDER BY created_at DESC", (status,)).fetchall()
        return [dict(row) for row in rows]

    def resolve_issue(self, issue_id: str, *, status: str, resolution: dict | None = None, idempotency_key: str | None = None) -> bool:
        if status not in {"resolved", "rejected"}:
            raise TicketRepositoryError("invalid_issue_status")
        with self.database.transaction() as c:
            existing = c.execute("SELECT status,resolution_json FROM ticket_review_issues WHERE id=?", (issue_id,)).fetchone()
            if existing is None:
                return False
            payload = dict(resolution or {})
            request_hash = _hash({"status": status, "resolution": payload})
            if existing["status"] != "open":
                try: previous = json.loads(existing["resolution_json"] or "{}")
                except json.JSONDecodeError: previous = {}
                if idempotency_key and previous.get("idempotency_key") == _hash(idempotency_key) and previous.get("request_hash") == request_hash:
                    return True
                raise TicketRepositoryError("idempotency_conflict")
            if idempotency_key:
                payload["idempotency_key"] = _hash(idempotency_key)
                payload["request_hash"] = request_hash
            result = c.execute("UPDATE ticket_review_issues SET status=?,resolution_json=?,resolved_at=? WHERE id=? AND status='open'", (status, json.dumps(payload, ensure_ascii=False, sort_keys=True), datetime.now(timezone.utc).isoformat(), issue_id))
        return result.rowcount == 1

    @staticmethod
    def _run_dict(row):
        return {"id": row["id"], "trip_id": row["trip_id"], "trip_version_id": row["trip_version_id"], "trip_version_no": row["trip_version_no"], "plan_hash": row["plan_hash"], "audit_run_id": row["audit_run_id"], "status": row["status"], "cancel_requested": bool(row["cancel_requested"]), "provider_budget": json.loads(row["provider_budget_json"] or "{}"), "summary": json.loads(row["summary_json"]) if row["summary_json"] else None, "created_at": row["created_at"], "started_at": row["started_at"], "finished_at": row["finished_at"]}
