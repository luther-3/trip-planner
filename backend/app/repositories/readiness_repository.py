"""Short-transaction persistence for versioned readiness runs and actions."""

from datetime import datetime, timezone
from contextlib import closing
import hashlib
import json
import uuid

from ..db import Database
from ..models.jobs import JobTargetKind, JobType
from ..services.readiness_projection import expired_ticket_action_ids, project_run
from ..services.ticket_policy import ticket_expiry_state
from .job_repository import JobRepository


def _hash(value: object) -> str:
    payload = value if isinstance(value, str) else json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class ReadinessConflictError(RuntimeError):
    pass


class ReadinessRepository:
    def __init__(self, database: Database, *, job_max_attempts: int = 2, user_action_limit: int = 100):
        self.database = database
        self.jobs = JobRepository(database)
        self.job_max_attempts = job_max_attempts
        self.user_action_limit = user_action_limit

    def create_run(self, trip_id: str, *, expected_trip_version_id: str, audit_run_id: str | None = None,
                   idempotency_key: str, request: dict | None = None, config: dict | None = None,
                   producer_versions: dict | None = None) -> tuple[dict, bool]:
        now = datetime.now(timezone.utc).isoformat(); request = request or {}; config = config or {}
        key_hash = _hash(idempotency_key); request_hash = _hash(request)
        with self.database.transaction() as connection:
            existing = connection.execute("SELECT * FROM readiness_runs WHERE trip_id=? AND idempotency_key_hash=?", (trip_id, key_hash)).fetchone()
            if existing:
                if existing["request_hash"] != request_hash:
                    raise ReadinessConflictError("idempotency_conflict")
                return self._run_dict(existing), True
            version = connection.execute("SELECT t.current_version_id,v.* FROM trips t JOIN trip_versions v ON v.id=t.current_version_id WHERE t.id=?", (trip_id,)).fetchone()
            if version is None:
                raise KeyError("trip not found")
            if version["current_version_id"] != expected_trip_version_id:
                raise ReadinessConflictError("version_conflict")
            audit = None
            if audit_run_id:
                audit = connection.execute("SELECT * FROM audit_runs WHERE id=?", (audit_run_id,)).fetchone()
                if audit is None or audit["trip_id"] != trip_id or audit["trip_version_id"] != version["id"] or audit["plan_hash"] != version["plan_hash"] or audit["status"] not in ("completed", "partial"):
                    raise ReadinessConflictError("audit_incompatible")
            else:
                audit = connection.execute("SELECT * FROM audit_runs WHERE trip_id=? AND trip_version_id=? AND plan_hash=? AND status IN ('completed','partial') ORDER BY created_at DESC LIMIT 1", (trip_id, version["id"], version["plan_hash"])).fetchone()
            previous = connection.execute("SELECT id FROM readiness_runs WHERE trip_id=? AND trip_version_id<>? ORDER BY created_at DESC LIMIT 1", (trip_id, version["id"])).fetchone()
            connection.execute("UPDATE readiness_runs SET status='stale',updated_at=? WHERE trip_id=? AND trip_version_id<>? AND status NOT IN ('failed','cancelled','stale')", (now, trip_id, version["id"]))
            run_id = str(uuid.uuid4())
            connection.execute("INSERT INTO readiness_runs(id,trip_id,trip_version_id,trip_version_no,plan_hash,source_audit_run_id,producer_versions_json,config_snapshot,status,idempotency_key_hash,request_hash,previous_run_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,'queued',?,?,?,?,?)", (run_id, trip_id, version["id"], version["version_no"], version["plan_hash"], audit["id"] if audit else None, json.dumps(producer_versions or {}, sort_keys=True), json.dumps(config, sort_keys=True), key_hash, request_hash, previous["id"] if previous else None, now, now))
            job_id, _ = self.jobs.enqueue_in_connection(connection, JobTargetKind.READINESS_RUN, run_id, JobType.READINESS_GENERATE, max_attempts=self.job_max_attempts)
            row = connection.execute("SELECT * FROM readiness_runs WHERE id=?", (run_id,)).fetchone()
        result = self._run_dict(row); result["job_id"] = job_id
        return result, False

    def get_run(self, run_id: str) -> dict | None:
        with closing(self.database.connect()) as connection:
            row = connection.execute("SELECT * FROM readiness_runs WHERE id=?", (run_id,)).fetchone()
        return self._run_dict(row) if row else None

    def get_current(self, trip_id: str, *, now: datetime | None = None) -> dict | None:
        with closing(self.database.connect()) as connection:
            row = connection.execute("SELECT r.* FROM readiness_runs r JOIN trips t ON t.id=r.trip_id WHERE r.trip_id=? AND r.trip_version_id=t.current_version_id ORDER BY r.created_at DESC LIMIT 1", (trip_id,)).fetchone()
        return self.get_detail(row["id"], now=now) if row else None

    def get_detail(self, run_id: str, *, now: datetime | None = None) -> dict | None:
        now_utc = now or datetime.now(timezone.utc)
        with closing(self.database.connect()) as connection:
            run = connection.execute("SELECT * FROM readiness_runs WHERE id=?", (run_id,)).fetchone()
            if not run: return None
            actions = [dict(row) for row in connection.execute("SELECT * FROM readiness_actions WHERE readiness_run_id=? ORDER BY created_at,id", (run_id,))]
            for action in actions:
                action["materials"] = json.loads(action.pop("materials_json"))
            evidence = [dict(row) for row in connection.execute("SELECT action_id,source_kind,source_ref,authority,title,excerpt,captured_at,valid_until,content_hash FROM readiness_action_evidence WHERE action_id IN (SELECT id FROM readiness_actions WHERE readiness_run_id=?) ORDER BY created_at", (run_id,))]
            events = [dict(row) for row in connection.execute("SELECT * FROM readiness_action_events WHERE action_id IN (SELECT id FROM readiness_actions WHERE readiness_run_id=?) ORDER BY created_at", (run_id,))]
            overrides = [dict(row) for row in connection.execute("SELECT * FROM readiness_action_overrides WHERE action_id IN (SELECT id FROM readiness_actions WHERE readiness_run_id=?) ORDER BY created_at", (run_id,))]
            issues = [dict(row) for row in connection.execute("SELECT * FROM readiness_producer_issues WHERE readiness_run_id=? ORDER BY created_at", (run_id,))]
            trip_current = connection.execute("SELECT current_version_id FROM trips WHERE id=?", (run["trip_id"],)).fetchone()
        by_action: dict[str, list[dict]] = {}
        for item in evidence:
            item["validity_status"] = ticket_expiry_state(item.get("valid_until"), now=now_utc)
            item["is_expired"] = item["validity_status"] == "expired"
            by_action.setdefault(item["action_id"], []).append(item)
        expired_action_ids = expired_ticket_action_ids(actions, by_action, now=now_utc)
        result = project_run(
            self._run_dict(run), actions, events, overrides,
            current_version_id=trip_current["current_version_id"] if trip_current else None,
            expired_action_ids=expired_action_ids,
            now=now_utc,
        )
        for item in result["actions"]:
            item["evidence"] = by_action.get(item["id"], [])
        result["producer_issues"] = issues
        return result

    def mark_running(self, run_id: str, *, lease_guard: tuple[str, str, int] | None = None) -> bool:
        now = datetime.now(timezone.utc)
        now_text = now.isoformat()
        with self.database.transaction() as connection:
            if lease_guard is not None and not self._has_active_lease(connection, run_id, lease_guard, now):
                return False
            run = connection.execute(
                "SELECT r.status,r.cancel_requested,r.trip_version_id,t.current_version_id "
                "FROM readiness_runs r JOIN trips t ON t.id=r.trip_id WHERE r.id=?",
                (run_id,),
            ).fetchone()
            if not run or run["status"] not in (("queued",) if lease_guard is None else ("queued", "running")):
                return False
            if run["cancel_requested"]:
                return False
            if run["trip_version_id"] != run["current_version_id"]:
                if lease_guard is not None:
                    connection.execute(
                        "UPDATE readiness_runs SET status='stale',error_code='trip_version_changed',"
                        "error_message='行程版本已变化，准备清单已过期',summary_json=COALESCE(summary_json,'{}'),"
                        "finished_at=COALESCE(finished_at,?),updated_at=? "
                        "WHERE id=? AND status IN ('queued','running') AND cancel_requested=0",
                        (now_text, now_text, run_id),
                    )
                return False
            result = connection.execute(
                "UPDATE readiness_runs SET status='running',started_at=COALESCE(started_at,?),updated_at=? "
                "WHERE id=? AND status IN (" + ("'queued'" if lease_guard is None else "'queued','running'") + ") "
                "AND cancel_requested=0 AND trip_version_id=(SELECT current_version_id FROM trips WHERE id=readiness_runs.trip_id)",
                (now_text, now_text, run_id),
            )
        return result.rowcount == 1

    def request_cancel(self, run_id: str) -> bool:
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            result = connection.execute("UPDATE readiness_runs SET cancel_requested=1,status=CASE WHEN status='queued' THEN 'cancelled' ELSE status END,finished_at=CASE WHEN status='queued' THEN ? ELSE finished_at END,updated_at=? WHERE id=? AND status IN ('queued','running')", (now, now, run_id))
            connection.execute("UPDATE jobs SET cancel_requested=1,status=CASE WHEN status IN ('queued','retry_wait') THEN 'cancelled' ELSE status END,updated_at=? WHERE target_kind='readiness_run' AND target_id=? AND status IN ('queued','retry_wait','leased')", (now, run_id))
        return result.rowcount == 1

    def publish_result(
        self, run_id: str, *, lease_guard: tuple[str, str, int], status: str,
        actions: list[dict], issues: list[dict], summary: dict, error_code: str | None = None,
    ) -> bool:
        """Atomically publish one complete readiness result under its live job lease."""
        if status not in {"ready", "partial", "failed"}:
            raise ValueError("invalid_readiness_result_status")
        now = datetime.now(timezone.utc)
        now_text = now.isoformat()
        with self.database.transaction() as connection:
            if not self._has_active_lease(connection, run_id, lease_guard, now):
                return False
            run = connection.execute(
                "SELECT r.status,r.cancel_requested,r.trip_version_id,t.current_version_id "
                "FROM readiness_runs r JOIN trips t ON t.id=r.trip_id WHERE r.id=?",
                (run_id,),
            ).fetchone()
            if not run or run["status"] != "running" or run["cancel_requested"]:
                return False
            if run["trip_version_id"] != run["current_version_id"]:
                connection.execute(
                    "UPDATE readiness_runs SET status='stale',error_code='trip_version_changed',"
                    "error_message='行程版本已变化，准备清单已过期',summary_json=COALESCE(summary_json,'{}'),"
                    "finished_at=COALESCE(finished_at,?),updated_at=? "
                    "WHERE id=? AND status='running' AND cancel_requested=0",
                    (now_text, now_text, run_id),
                )
                return False

            for action in actions:
                inserted = connection.execute(
                    "INSERT OR IGNORE INTO readiness_actions(id,readiness_run_id,action_key,origin,domain,action_type,target_kind,target_pointer,target_label,target_hash,title,description,severity,official_open_at,official_deadline,suggested_check_at,deadline_kind,trusted_url,materials_json,source_rule,source_rule_version,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (action["id"], run_id, action["action_key"], action.get("origin", "system"), action["domain"], action["action_type"], action["target_kind"], action["target_pointer"], action["target_label"], action["target_hash"], action["title"], action["description"], action["severity"], action.get("official_open_at"), action.get("official_deadline"), action.get("suggested_check_at"), action.get("deadline_kind", "none"), action.get("trusted_url"), json.dumps(action.get("materials", []), ensure_ascii=False), action.get("source_rule", ""), action.get("source_rule_version", ""), action.get("created_at", now_text)),
                )
                if inserted.rowcount != 1:
                    continue
                for evidence in action.get("evidence", []):
                    connection.execute(
                        "INSERT INTO readiness_action_evidence(id,action_id,source_kind,source_ref,authority,title,excerpt,fact_snapshot_json,captured_at,valid_until,content_hash,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (evidence.get("id", str(uuid.uuid4())), action["id"], evidence["source_kind"], evidence["source_ref"], evidence["authority"], evidence.get("title"), evidence.get("excerpt"), json.dumps(evidence.get("fact_snapshot", {}), ensure_ascii=False), evidence["captured_at"], evidence.get("valid_until"), evidence["content_hash"], now_text),
                    )

            for issue in issues:
                details_json = json.dumps(issue.get("details", issue), sort_keys=True, ensure_ascii=False)
                producer = issue.get("producer", "unknown")
                code = issue.get("code", "producer_issue")
                target_pointer = issue.get("target_pointer")
                connection.execute(
                    "INSERT INTO readiness_producer_issues(id,readiness_run_id,producer,target_pointer,code,details_json,created_at) "
                    "SELECT ?,?,?,?,?,?,? WHERE NOT EXISTS (SELECT 1 FROM readiness_producer_issues "
                    "WHERE readiness_run_id=? AND producer=? AND target_pointer IS ? AND code=? AND details_json=?)",
                    (str(uuid.uuid4()), run_id, producer, target_pointer, code, details_json, now_text,
                     run_id, producer, target_pointer, code, details_json),
                )

            published = connection.execute(
                "UPDATE readiness_runs SET status=?,summary_json=?,error_code=?,finished_at=?,updated_at=? "
                "WHERE id=? AND status='running' AND cancel_requested=0 "
                "AND trip_version_id=(SELECT current_version_id FROM trips WHERE id=readiness_runs.trip_id)",
                (status, json.dumps(summary, ensure_ascii=False), error_code, now_text, now_text, run_id),
            )
            if published.rowcount != 1:
                raise RuntimeError("readiness_result_publish_lost")
        return True

    @staticmethod
    def _has_active_lease(connection, run_id: str, lease_guard: tuple[str, str, int], now: datetime) -> bool:
        if not isinstance(lease_guard, tuple) or len(lease_guard) != 3:
            return False
        job_id, owner, attempt_count = lease_guard
        if not job_id or not owner or not isinstance(attempt_count, int):
            return False
        return connection.execute(
            "SELECT 1 FROM jobs WHERE id=? AND target_kind='readiness_run' AND target_id=? "
            "AND job_type='readiness_generate' AND status='leased' AND lease_owner=? "
            "AND attempt_count=? AND cancel_requested=0 AND lease_expires_at>?",
            (job_id, run_id, owner, attempt_count, now.isoformat()),
        ).fetchone() is not None

    def create_manual_action(self, run_id: str, *, title: str, description: str = "", materials: list[str] | None = None, idempotency_key: str) -> dict:
        with self.database.transaction() as connection:
            run = connection.execute("SELECT * FROM readiness_runs WHERE id=?", (run_id,)).fetchone()
            if not run: raise KeyError("run not found")
            if not self._run_is_current(connection, run): raise ReadinessConflictError("stale_run")
            count = connection.execute("SELECT COUNT(*) FROM readiness_actions WHERE readiness_run_id=? AND origin='user'", (run_id,)).fetchone()[0]
            if count >= self.user_action_limit: raise ReadinessConflictError("action_limit")
            key = _hash([run["trip_version_id"], title, description, idempotency_key]); action_id = str(uuid.uuid4()); now = datetime.now(timezone.utc).isoformat()
            existing = connection.execute("SELECT * FROM readiness_actions WHERE readiness_run_id=? AND action_key=?", (run_id, key)).fetchone()
            if existing:
                return dict(existing)
            connection.execute("INSERT INTO readiness_actions(id,readiness_run_id,action_key,origin,domain,action_type,target_kind,target_pointer,target_label,title,description,severity,official_open_at,official_deadline,suggested_check_at,deadline_kind,materials_json,source_rule,source_rule_version,created_at,target_hash) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (action_id, run_id, key, "user", "manual", "other", "manual", "manual", title, title, description, "info", None, None, None, "none", json.dumps(materials or [], ensure_ascii=False), "user_manual", "1", now, _hash(title)))
            connection.execute("INSERT INTO readiness_action_evidence(id,action_id,source_kind,source_ref,authority,fact_snapshot_json,captured_at,content_hash,created_at) VALUES(?,?,?,?,?,?,?,?,?)", (str(uuid.uuid4()), action_id, "user", "local_user", "user", "{}", now, _hash(title), now))
            return dict(connection.execute("SELECT * FROM readiness_actions WHERE id=?", (action_id,)).fetchone())

    def append_event(self, action_id: str, *, event_type: str, idempotency_key: str, note: str | None = None) -> bool:
        now = datetime.now(timezone.utc).isoformat(); key = _hash(idempotency_key)
        with self.database.transaction() as connection:
            action = connection.execute("SELECT a.*,r.status FROM readiness_actions a JOIN readiness_runs r ON r.id=a.readiness_run_id WHERE a.id=?", (action_id,)).fetchone()
            if not action: raise KeyError("action not found")
            run = connection.execute("SELECT * FROM readiness_runs WHERE id=?", (action["readiness_run_id"],)).fetchone()
            if not self._run_is_current(connection, run): raise ReadinessConflictError("stale_run")
            if event_type not in {"complete", "dismiss", "reopen"}: raise ReadinessConflictError("invalid_event")
            existing = connection.execute("SELECT 1 FROM readiness_action_events WHERE action_id=? AND idempotency_key_hash=?", (action_id, key)).fetchone()
            if existing: return False
            connection.execute("INSERT INTO readiness_action_events(id,action_id,event_type,note,idempotency_key_hash,request_hash,created_at) VALUES(?,?,?,?,?,?,?)", (str(uuid.uuid4()), action_id, event_type, note, key, _hash({"event_type": event_type, "note": note}), now))
        return True

    def append_override(self, action_id: str, *, patch: dict, idempotency_key: str) -> bool:
        now = datetime.now(timezone.utc).isoformat(); key = _hash(idempotency_key)
        with self.database.transaction() as connection:
            action = connection.execute("SELECT a.*,r.status FROM readiness_actions a JOIN readiness_runs r ON r.id=a.readiness_run_id WHERE a.id=?", (action_id,)).fetchone()
            if not action: raise KeyError("action not found")
            run = connection.execute("SELECT * FROM readiness_runs WHERE id=?", (action["readiness_run_id"],)).fetchone()
            if not self._run_is_current(connection, run): raise ReadinessConflictError("stale_run")
            allowed = {"display_title", "user_note", "user_due_at", "extra_materials"}
            if not isinstance(patch, dict) or set(patch) - allowed: raise ReadinessConflictError("override_invalid")
            if not self._valid_override(patch): raise ReadinessConflictError("override_invalid")
            existing = connection.execute("SELECT request_hash FROM readiness_action_overrides WHERE action_id=? AND idempotency_key_hash=?", (action_id, key)).fetchone()
            if existing:
                if existing["request_hash"] != _hash(patch): raise ReadinessConflictError("idempotency_conflict")
                return False
            connection.execute("INSERT INTO readiness_action_overrides(id,action_id,patch_json,idempotency_key_hash,request_hash,created_at) VALUES(?,?,?,?,?,?)", (str(uuid.uuid4()), action_id, json.dumps(patch, ensure_ascii=False), key, _hash(patch), now))
        return True

    @staticmethod
    def _run_is_current(connection, run) -> bool:
        if not run or run["status"] not in ("queued", "running", "ready", "partial"):
            return False
        current = connection.execute("SELECT current_version_id FROM trips WHERE id=?", (run["trip_id"],)).fetchone()
        return bool(current and current["current_version_id"] == run["trip_version_id"])

    @staticmethod
    def _valid_override(patch: dict) -> bool:
        for field in ("display_title", "user_note", "user_due_at"):
            if field in patch and patch[field] is not None and not isinstance(patch[field], str):
                return False
        if "display_title" in patch and patch["display_title"] is not None and not 1 <= len(patch["display_title"]) <= 300:
            return False
        if "user_note" in patch and patch["user_note"] is not None and len(patch["user_note"]) > 2000:
            return False
        if "user_due_at" in patch and patch["user_due_at"] is not None:
            try:
                parsed = datetime.fromisoformat(patch["user_due_at"].replace("Z", "+00:00"))
            except ValueError:
                return False
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                return False
        materials = patch.get("extra_materials")
        return not (materials is not None and (not isinstance(materials, list) or len(materials) > 50 or any(not isinstance(item, str) or len(item) > 500 for item in materials)))

    @staticmethod
    def _run_dict(row) -> dict:
        result = dict(row)
        for key in ("producer_versions_json", "config_snapshot", "summary_json"):
            if result.get(key):
                result[key.removesuffix("_json")] = json.loads(result[key])
        return result
