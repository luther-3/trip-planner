"""Append-only persistence and recall helpers for restaurant decisions."""
from datetime import datetime, timezone
import hashlib
import json
import uuid

from ..db import Database
from ..models.restaurant import RestaurantPreferences
from ..models.jobs import JobTargetKind, JobType
from .job_repository import JobRepository
from ..services.entity_resolution import normalize_name
from .effective_knowledge_repository import EffectiveKnowledgeRepository


class RestaurantConflictError(RuntimeError):
    pass


class RestaurantRepository:
    def __init__(self, database: Database) -> None:
        self.database = database
        self.knowledge = EffectiveKnowledgeRepository(database)

    def recall(
        self, *, city: str, planner_meals: list[dict] | None = None,
        limit: int = 30, include_location_only: bool = False,
    ):
        """Return grouped effective knowledge plus low-trust planner meal hints."""
        results = list(self.knowledge.list_effective_restaurants(
            city=city, limit=limit, include_location_only=include_location_only,
        ))
        names = {item.normalized_name for item in results}
        for index, meal in enumerate(planner_meals or []):
            name = str(meal.get("name", "")).strip()
            if not name:
                continue
            normalized = normalize_name(name)
            if normalized in names:
                continue
            results.append({"name": name, "normalized_name": normalized, "source_kind": "planner_meal",
                            "planner_pointer": meal.get("pointer", f"/meals/{index}"), "signals": {}, "claims": ()})
        return results[:limit]

    def create_run(self, *, trip_id: str, trip_version_id: str, trip_version_no: int,
                   plan_hash: str, preferences: RestaurantPreferences | dict | None = None,
                   config: dict | None = None, provider_budget: dict | None = None,
                   idempotency_key: str = "") -> tuple[str, bool]:
        now = datetime.now(timezone.utc).isoformat()
        prefs = preferences.model_dump() if isinstance(preferences, RestaurantPreferences) else (preferences or {})
        idem = hashlib.sha256(idempotency_key.encode()).hexdigest()
        request_hash = hashlib.sha256(json.dumps({"trip_version_id": trip_version_id, "preferences": prefs}, sort_keys=True).encode()).hexdigest()
        with self.database.transaction() as connection:
            version = connection.execute("SELECT t.current_version_id,v.version_no,v.plan_hash FROM trips t JOIN trip_versions v ON v.id=? WHERE t.id=?", (trip_version_id, trip_id)).fetchone()
            if not version or version["current_version_id"] != trip_version_id or version["version_no"] != trip_version_no or version["plan_hash"] != plan_hash:
                raise RestaurantConflictError("version_conflict")
            existing = connection.execute("SELECT id FROM restaurant_runs WHERE trip_id=? AND idempotency_key_hash=?", (trip_id, idem)).fetchone()
            if existing:
                prior = connection.execute("SELECT request_hash FROM restaurant_runs WHERE id=?", (existing["id"],)).fetchone()
                if prior["request_hash"] != request_hash:
                    raise RestaurantConflictError("idempotency_conflict")
                return existing["id"], False
            # A new run on the current trip version supersedes all in-flight
            # and usable runs from older versions. Terminal failures/cancels
            # remain historical records and are not rewritten.
            connection.execute(
                "UPDATE restaurant_runs SET status='stale',updated_at=? "
                "WHERE trip_id=? AND trip_version_id<>? "
                "AND status IN ('queued','running','ready','partial')",
                (now, trip_id, trip_version_id),
            )
            run_id = str(uuid.uuid4())
            connection.execute("""INSERT INTO restaurant_runs(
                id,trip_id,trip_version_id,trip_version_no,plan_hash,preferences_json,knowledge_snapshot_json,
                config_snapshot,provider_budget_json,rules_version,status,idempotency_key_hash,request_hash,created_at,updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?, 'queued',?,?,?,?)""", (
                run_id, trip_id, trip_version_id, trip_version_no, plan_hash,
                json.dumps(prefs, ensure_ascii=False, sort_keys=True), '{}',
                json.dumps(config or {}, sort_keys=True), json.dumps(provider_budget or {}, sort_keys=True),
                "restaurant-v1", idem, request_hash, now, now,
            ))
        return run_id, True

    def create_run_with_job(self, *, trip_id: str, trip_version_id: str, trip_version_no: int,
                            plan_hash: str, preferences: RestaurantPreferences | dict | None = None,
                            config: dict | None = None, provider_budget: dict | None = None,
                            idempotency_key: str = "", max_attempts: int = 2) -> dict:
        """Create/replay a run and enqueue its research job in one transaction.

        The idempotency lookup and queue insert deliberately share the same
        SQLite transaction.  A request which replays an existing run therefore
        cannot create a second active job, even when two requests race.
        """
        now = datetime.now(timezone.utc).isoformat()
        prefs = preferences.model_dump() if isinstance(preferences, RestaurantPreferences) else (preferences or {})
        idem = hashlib.sha256(idempotency_key.encode()).hexdigest()
        request_hash = hashlib.sha256(json.dumps({"trip_version_id": trip_version_id, "preferences": prefs}, sort_keys=True).encode()).hexdigest()
        jobs = JobRepository(self.database)
        with self.database.transaction() as connection:
            version = connection.execute(
                "SELECT t.current_version_id,v.version_no,v.plan_hash FROM trips t JOIN trip_versions v ON v.id=? WHERE t.id=?",
                (trip_version_id, trip_id),
            ).fetchone()
            if not version or version["current_version_id"] != trip_version_id or version["version_no"] != trip_version_no or version["plan_hash"] != plan_hash:
                raise RestaurantConflictError("version_conflict")
            existing = connection.execute(
                "SELECT * FROM restaurant_runs WHERE trip_id=? AND idempotency_key_hash=?",
                (trip_id, idem),
            ).fetchone()
            if existing:
                if existing["request_hash"] != request_hash:
                    raise RestaurantConflictError("idempotency_conflict")
                job = connection.execute(
                    "SELECT id FROM jobs WHERE target_kind=? AND target_id=? AND job_type=? AND status IN ('queued','leased','retry_wait') ORDER BY created_at DESC LIMIT 1",
                    (JobTargetKind.RESTAURANT_RUN.value, existing["id"], JobType.RESTAURANT_RESEARCH.value),
                ).fetchone()
                # A completed/failed prior job is not re-enqueued by an
                # idempotent replay; the replay is a read of the original
                # request.  Active jobs are always reused.
                return {"run_id": existing["id"], "created": False, "reused": True,
                        "job_id": job["id"] if job else None, "job_created": False}
            connection.execute(
                "UPDATE restaurant_runs SET status='stale',updated_at=? "
                "WHERE trip_id=? AND trip_version_id<>? "
                "AND status IN ('queued','running','ready','partial')",
                (now, trip_id, trip_version_id),
            )
            run_id = str(uuid.uuid4())
            connection.execute("""INSERT INTO restaurant_runs(
                id,trip_id,trip_version_id,trip_version_no,plan_hash,preferences_json,knowledge_snapshot_json,
                config_snapshot,provider_budget_json,rules_version,status,idempotency_key_hash,request_hash,created_at,updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?, 'queued',?,?,?,?)""", (
                run_id, trip_id, trip_version_id, trip_version_no, plan_hash,
                json.dumps(prefs, ensure_ascii=False, sort_keys=True), '{}',
                json.dumps(config or {}, sort_keys=True), json.dumps(provider_budget or {}, sort_keys=True),
                "restaurant-v1", idem, request_hash, now, now,
            ))
            job_id, job_created = jobs.enqueue_in_connection(
                connection, JobTargetKind.RESTAURANT_RUN, run_id,
                JobType.RESTAURANT_RESEARCH, max_attempts=max_attempts,
            )
        return {"run_id": run_id, "created": True, "reused": False,
                "job_id": job_id, "job_created": job_created}

    def append_choice_event(self, anchor_id: str, *, event_type: str, idempotency_key: str,
                            note: str | None = None) -> bool:
        if event_type not in {"accept", "dismiss", "reopen"}:
            raise ValueError("invalid_choice_event")
        now = datetime.now(timezone.utc).isoformat()
        idem = hashlib.sha256(idempotency_key.encode()).hexdigest()
        request_hash = hashlib.sha256(json.dumps({"event_type": event_type, "note": note}, sort_keys=True).encode()).hexdigest()
        with self.database.transaction() as connection:
            anchor = connection.execute(
                "SELECT a.id,r.status,r.trip_id,r.trip_version_id,t.current_version_id "
                "FROM restaurant_anchors a JOIN restaurant_runs r ON r.id=a.run_id "
                "JOIN trips t ON t.id=r.trip_id WHERE a.id=?", (anchor_id,)
            ).fetchone()
            if not anchor:
                raise KeyError("restaurant anchor not found")
            if (anchor["status"] in {"stale", "cancelled", "failed"}
                    or anchor["trip_version_id"] != anchor["current_version_id"]):
                raise ValueError("restaurant_run_not_writable")
            existing = connection.execute("SELECT request_hash FROM restaurant_choice_events WHERE anchor_id=? AND idempotency_key_hash=?", (anchor_id, idem)).fetchone()
            if existing:
                if existing["request_hash"] != request_hash:
                    raise ValueError("idempotency_conflict")
                return False
            connection.execute("INSERT INTO restaurant_choice_events(id,anchor_id,event_type,actor,note,idempotency_key_hash,request_hash,created_at) VALUES(?,?,?,'local_user',?,?,?,?)", (str(uuid.uuid4()), anchor_id, event_type, note, idem, request_hash, now))
        return True

    def latest_choice(self, anchor_id: str) -> str | None:
        with self.database.connect() as connection:
            row = connection.execute("SELECT event_type FROM restaurant_choice_events WHERE anchor_id=? ORDER BY created_at DESC,id DESC LIMIT 1", (anchor_id,)).fetchone()
        return row["event_type"] if row else None

    def get_run(self, run_id: str) -> dict | None:
        with self.database.connect() as connection:
            row = connection.execute("SELECT * FROM restaurant_runs WHERE id=?", (run_id,)).fetchone()
            return self._project_run(connection, row) if row else None

    def get_current(self, trip_id: str) -> dict | None:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT r.* FROM restaurant_runs r JOIN trips t ON t.id=r.trip_id "
                "LEFT JOIN trip_versions current_v ON current_v.id=t.current_version_id "
                "WHERE r.trip_id=? AND (r.trip_version_id=t.current_version_id "
                "OR (current_v.created_by_job_id IS NOT NULL "
                "AND r.trip_version_id=current_v.parent_version_id)) "
                "ORDER BY CASE WHEN r.trip_version_id=t.current_version_id THEN 0 ELSE 1 END,"
                "r.created_at DESC LIMIT 1", (trip_id,)
            ).fetchone()
            return self._project_run(connection, row) if row else None

    def get_anchor(self, anchor_id: str) -> dict | None:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT a.*,c.id AS c_id,c.display_name,c.normalized_name,c.city,c.source_kind,c.source_ref,c.knowledge_entity_id,c.planner_pointer,c.property_id,c.amap_poi_id,c.resolution_status,c.knowledge_signals_json,c.dynamic_status,c.reservation_status,c.address,c.location_json,c.tel,c.eligibility,c.reasons_json FROM restaurant_anchors a JOIN restaurant_candidates c ON c.id=a.candidate_id WHERE a.id=?",
                (anchor_id,),
            ).fetchone()
            return self._project_anchor(connection, row) if row else None

    @staticmethod
    def _value_summary(value: object) -> object:
        """Return a bounded, non-source-text evidence value."""
        if isinstance(value, str):
            return value[:160]
        if isinstance(value, (int, float, bool)) or value is None:
            return value
        if isinstance(value, list):
            return [RestaurantRepository._value_summary(item) for item in value[:10]]
        if isinstance(value, dict):
            return {str(key): RestaurantRepository._value_summary(item) for key, item in list(value.items())[:10]}
        return str(value)[:160]

    @classmethod
    def _project_candidate(cls, connection, row) -> dict:
        candidate = {
            "id": row["c_id"], "display_name": row["display_name"], "normalized_name": row["normalized_name"],
            "city": row["city"], "source_kind": row["source_kind"], "source_ref": row["source_ref"],
            "knowledge_entity_id": row["knowledge_entity_id"], "planner_pointer": row["planner_pointer"],
            "property_id": row["property_id"], "amap_poi_id": row["amap_poi_id"],
            "resolution_status": row["resolution_status"], "dynamic_status": row["dynamic_status"],
            "reservation_status": row["reservation_status"], "address": row["address"],
            "location": json.loads(row["location_json"] or "null"), "tel": row["tel"],
            "eligibility": row["eligibility"], "reasons": json.loads(row["reasons_json"] or "[]"),
            "knowledge_signals": json.loads(row["knowledge_signals_json"] or "{}"),
        }
        evidence = []
        for item in connection.execute("SELECT id,predicate,value_json,evidence_snapshot_json,confirmed_at,valid_until,created_at FROM restaurant_candidate_evidence WHERE candidate_id=? ORDER BY created_at,id", (row["c_id"],)):
            try:
                value = json.loads(item["value_json"] or "null")
                snapshot = json.loads(item["evidence_snapshot_json"] or "{}")
            except (TypeError, ValueError):
                value, snapshot = None, {}
            evidence.append({
                "id": item["id"], "predicate": item["predicate"],
                "value_summary": cls._value_summary(value),
                "source_kind": snapshot.get("source_kind") or snapshot.get("authority") or "knowledge",
                "captured_at": item["confirmed_at"] or item["created_at"],
                "valid_until": item["valid_until"],
            })
        candidate["evidence"] = evidence
        return candidate

    @classmethod
    def _project_anchor(cls, connection, row) -> dict:
        return {
            "id": row["id"], "run_id": row["run_id"], "candidate_id": row["candidate_id"],
            "day_pointer": row["day_pointer"], "meal_segment": row["meal_segment"], "slot": row["slot"],
            "detour_seconds": row["detour_seconds"], "reason": row["reason"],
            "risk": json.loads(row["risk_json"] or "[]"),
            "candidate": cls._project_candidate(connection, row),
        }

    @classmethod
    def _project_run(cls, connection, row) -> dict:
        result = {"id": row["id"], "trip_id": row["trip_id"], "trip_version_id": row["trip_version_id"],
                  "trip_version_no": row["trip_version_no"], "plan_hash": row["plan_hash"], "status": row["status"],
                  "preferences": json.loads(row["preferences_json"] or "{}"),
                  "summary": json.loads(row["summary_json"] or "{}"), "created_at": row["created_at"],
                  "started_at": row["started_at"], "finished_at": row["finished_at"], "updated_at": row["updated_at"],
                  "cancel_requested": bool(row["cancel_requested"]),
                  "error_code": row["error_code"], "error_message": row["error_message"],
                  "knowledge_snapshot": json.loads(row["knowledge_snapshot_json"] or "{}"),
                  "config": json.loads(row["config_snapshot"] or "{}"),
                  "provider_budget": json.loads(row["provider_budget_json"] or "{}")}
        # New lightweight runs keep their richer meal-option contract in the
        # bounded summary JSON so old restaurant tables remain untouched.
        summary = result["summary"]
        result["meal_options"] = list(summary.get("meal_options") or [])
        result["breakfast_options"] = list(summary.get("breakfast_options") or [])
        anchors = []
        for anchor in connection.execute("SELECT a.*,c.id AS c_id,c.display_name,c.normalized_name,c.city,c.source_kind,c.source_ref,c.knowledge_entity_id,c.planner_pointer,c.property_id,c.amap_poi_id,c.resolution_status,c.knowledge_signals_json,c.dynamic_status,c.reservation_status,c.address,c.location_json,c.tel,c.eligibility,c.reasons_json FROM restaurant_anchors a JOIN restaurant_candidates c ON c.id=a.candidate_id WHERE a.run_id=? ORDER BY a.slot,a.created_at", (row["id"],)):
            item = cls._project_anchor(connection, anchor)
            item["choice"] = connection.execute("SELECT event_type FROM restaurant_choice_events WHERE anchor_id=? ORDER BY created_at DESC,id DESC LIMIT 1", (anchor["id"],)).fetchone()
            item["choice"] = item["choice"]["event_type"] if item["choice"] else None
            anchors.append(item)
        result["anchors"] = anchors
        result["candidates"] = []
        for candidate in connection.execute(
            "SELECT a.id AS c_id,a.display_name,a.normalized_name,a.city,a.source_kind,a.source_ref,"
            "a.knowledge_entity_id,a.planner_pointer,a.property_id,a.amap_poi_id,a.resolution_status,"
            "a.knowledge_signals_json,a.dynamic_status,a.reservation_status,a.address,a.location_json,"
            "a.tel,a.eligibility,a.reasons_json FROM restaurant_candidates a WHERE a.run_id=? "
            "ORDER BY a.logical_key,a.id", (row["id"],)
        ):
            result["candidates"].append(cls._project_candidate(connection, candidate))
        result["areas"] = []
        for area in connection.execute("SELECT * FROM restaurant_dining_areas WHERE run_id=? ORDER BY day_pointer,kind", (row["id"],)):
            result["areas"].append({"id": area["id"], "run_id": area["run_id"], "day_pointer": area["day_pointer"], "kind": area["kind"], "center": json.loads(area["center_json"] or "{}"), "radius_meters": area["radius_meters"], "label": area["label"], "anchor_poi": area["anchor_poi"], "nearby_poi_count": area["nearby_poi_count"], "knowledge_match_count": area["knowledge_match_count"], "applies_to": area["applies_to"], "risks": json.loads(area["risks_json"] or "[]")})
        result["source_attempts"] = [dict(item) for item in connection.execute(
            "SELECT provider,purpose,target_ref,status,attempt_no,error_code,started_at,finished_at "
            "FROM restaurant_source_attempts WHERE run_id=? ORDER BY started_at,id", (row["id"],)
        )]
        result["issues"] = []
        for issue in connection.execute(
            "SELECT id,target_kind,target_ref,status,details_json,resolution_json,created_at,resolved_at "
            "FROM restaurant_review_issues WHERE run_id=? ORDER BY created_at,id", (row["id"],)
        ):
            value = dict(issue)
            value["details"] = json.loads(value.pop("details_json") or "{}")
            value["resolution"] = json.loads(value.pop("resolution_json") or "null")
            result["issues"].append(value)
        return result

    def request_cancel(self, run_id: str) -> bool:
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            run = connection.execute(
                "SELECT status FROM restaurant_runs WHERE id=? AND status IN ('queued','running')",
                (run_id,),
            ).fetchone()
            if run is None:
                return False
            jobs = connection.execute(
                "SELECT status FROM jobs WHERE target_kind='restaurant_run' AND target_id=? "
                "AND status IN ('queued','retry_wait','leased')",
                (run_id,),
            ).fetchall()
            cancel_immediately = run["status"] == "queued" or not any(
                row["status"] == "leased" for row in jobs
            )
            terminal_status = "cancelled" if cancel_immediately else run["status"]
            changed = connection.execute(
                "UPDATE restaurant_runs SET cancel_requested=1,status=?,"
                "error_code=CASE WHEN ?='cancelled' THEN 'job_cancelled' ELSE error_code END,"
                "error_message=CASE WHEN ?='cancelled' THEN '餐厅研究任务已取消' ELSE error_message END,"
                "finished_at=CASE WHEN ?='cancelled' THEN ? ELSE finished_at END,updated_at=? "
                "WHERE id=? AND status IN ('queued','running')",
                (terminal_status, terminal_status, terminal_status, terminal_status, now, now, run_id),
            ).rowcount
            if changed:
                connection.execute(
                    "UPDATE jobs SET cancel_requested=1,status=CASE WHEN status IN ('queued','retry_wait') THEN 'cancelled' ELSE status END,"
                    "error_code=CASE WHEN status IN ('queued','retry_wait') THEN 'job_cancelled' ELSE error_code END,"
                    "error_message=CASE WHEN status IN ('queued','retry_wait') THEN '餐厅研究任务已取消' ELSE error_message END,"
                    "updated_at=? WHERE target_kind='restaurant_run' AND target_id=? AND status IN ('queued','retry_wait','leased')",
                    (now, run_id),
                )
        return changed == 1

    @staticmethod
    def _lease_is_current(connection, run_id: str,
                          lease_guard: tuple[str, str, int] | None,
                          now: datetime | None = None) -> bool:
        if lease_guard is None:
            return True
        job_id, owner, attempt_count = lease_guard
        current = now or datetime.now(timezone.utc)
        row = connection.execute(
            "SELECT 1 FROM jobs WHERE id=? AND target_kind='restaurant_run' AND target_id=? "
            "AND job_type='restaurant_research' AND status='leased' AND lease_owner=? "
            "AND attempt_count=? AND cancel_requested=0 AND lease_expires_at>?",
            (job_id, run_id, owner, attempt_count, current.isoformat()),
        ).fetchone()
        return row is not None

    @staticmethod
    def lease_cancel_requested(connection, run_id: str,
                               lease_guard: tuple[str, str, int]) -> bool:
        job_id, owner, attempt_count = lease_guard
        row = connection.execute(
            "SELECT 1 FROM jobs WHERE id=? AND target_kind='restaurant_run' AND target_id=? "
            "AND job_type='restaurant_research' AND status='leased' AND lease_owner=? "
            "AND attempt_count=? AND cancel_requested=1",
            (job_id, run_id, owner, attempt_count),
        ).fetchone()
        return row is not None

    def job_cancel_requested(self, run_id: str, lease_guard: tuple[str, str, int]) -> bool:
        with self.database.connect() as connection:
            return self.lease_cancel_requested(connection, run_id, lease_guard)

    def mark_running(self, run_id: str, *, lease_guard: tuple[str, str, int] | None = None) -> bool:
        current = datetime.now(timezone.utc)
        now = current.isoformat()
        with self.database.transaction() as connection:
            if not self._lease_is_current(connection, run_id, lease_guard, current):
                return False
            resumable_statuses = "('queued','running')" if lease_guard is not None else "('queued')"
            changed = connection.execute(
                "UPDATE restaurant_runs SET status='running',started_at=COALESCE(started_at,?),"
                "updated_at=? WHERE id=? AND status IN " + resumable_statuses + " AND cancel_requested=0",
                (now, now, run_id),
            ).rowcount
        return changed == 1

    def save_status(self, run_id: str, *, status: str, summary: dict,
                    error_code: str | None = None, error_message: str | None = None,
                    lease_guard: tuple[str, str, int] | None = None) -> bool:
        current = datetime.now(timezone.utc)
        now = current.isoformat()
        with self.database.transaction() as connection:
            if not self._lease_is_current(connection, run_id, lease_guard, current):
                return False
            changed = connection.execute(
                "UPDATE restaurant_runs SET status=?,summary_json=?,error_code=?,error_message=?,"
                "finished_at=?,updated_at=? WHERE id=? AND status IN ('queued','running')",
                (status, json.dumps(summary, ensure_ascii=False, sort_keys=True), error_code,
                 (error_message or "")[:500] or None, now, now, run_id),
            )
        return changed.rowcount == 1

    def save_result(
        self,
        run_id: str,
        *,
        candidates: list[dict],
        route_metrics: list[dict],
        anchors: list[dict],
        areas: list[dict],
        source_attempts: list[dict],
        review_issues: list[dict] | None = None,
        knowledge_snapshot: dict | None = None,
        summary: dict | None = None,
        status: str,
        error_code: str | None = None,
        error_message: str | None = None,
        lease_guard: tuple[str, str, int] | None = None,
    ) -> bool:
        """Persist one complete research snapshot atomically.

        External calls happen before this method.  The transaction only writes
        immutable evidence and the run projection, so a partial provider result
        cannot leave a half-built set of anchors visible to the UI.
        """
        if status not in {"ready", "partial", "failed", "cancelled", "stale"}:
            raise ValueError("invalid restaurant result status")
        now = datetime.now(timezone.utc).isoformat()
        review_issues = review_issues or []
        knowledge_snapshot = knowledge_snapshot or {}
        summary = summary or {}
        candidate_db_ids: dict[str, str] = {}
        route_db_ids: dict[tuple[str, str, str], str] = {}

        def value(value: object) -> object:
            return value.value if hasattr(value, "value") else value

        with self.database.transaction() as connection:
            if not self._lease_is_current(connection, run_id, lease_guard, datetime.now(timezone.utc)):
                return False
            run = connection.execute(
                "SELECT status FROM restaurant_runs WHERE id=?", (run_id,)
            ).fetchone()
            if run is None:
                raise KeyError("restaurant run not found")
            if run["status"] not in {"queued", "running"}:
                return False
            # A leased worker must never publish a duplicate snapshot after a
            # competing worker has already completed this run.
            existing = connection.execute(
                "SELECT 1 FROM restaurant_candidates WHERE run_id=? LIMIT 1", (run_id,)
            ).fetchone()
            if existing:
                return False

            for candidate in candidates:
                candidate_id = str(candidate.get("id") or uuid.uuid4())
                logical_key = str(candidate.get("logical_key") or candidate.get("normalized_name") or candidate_id)
                connection.execute(
                    """INSERT INTO restaurant_candidates(
                        id,run_id,logical_key,display_name,normalized_name,city,source_kind,
                        source_ref,knowledge_entity_id,planner_pointer,property_id,amap_poi_id,
                        resolution_status,knowledge_signals_json,dynamic_status,reservation_status,
                        address,location_json,tel,eligibility,reasons_json,created_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        candidate_id, run_id, logical_key,
                        str(candidate.get("display_name") or ""),
                        str(candidate.get("normalized_name") or ""),
                        str(candidate.get("city") or ""), value(candidate.get("source_kind", "knowledge")),
                        str(candidate.get("source_ref") or ""), candidate.get("knowledge_entity_id"),
                        candidate.get("planner_pointer"), candidate.get("property_id"),
                        candidate.get("amap_poi_id"), value(candidate.get("resolution_status", "unresolved")),
                        json.dumps(candidate.get("knowledge_signals") or {}, ensure_ascii=False, sort_keys=True),
                        value(candidate.get("dynamic_status", "unknown")),
                        value(candidate.get("reservation_status", "unknown")),
                        candidate.get("address"),
                        json.dumps(candidate.get("location"), ensure_ascii=False, sort_keys=True)
                        if candidate.get("location") is not None else None,
                        candidate.get("tel"), value(candidate.get("eligibility", "property_unknown")),
                        json.dumps(candidate.get("reasons") or [], ensure_ascii=False), now,
                    ),
                )
                candidate_db_ids[str(candidate.get("id") or logical_key)] = candidate_id
                for evidence in candidate.get("evidence") or []:
                    snapshot = dict(evidence.get("snapshot") or {})
                    if evidence.get("source_ref") and "source_ref" not in snapshot:
                        snapshot["source_ref"] = evidence["source_ref"]
                    if evidence.get("source_kind") and "source_kind" not in snapshot:
                        snapshot["source_kind"] = evidence["source_kind"]
                    connection.execute(
                        """INSERT INTO restaurant_candidate_evidence(
                            id,candidate_id,predicate,value_json,claim_id,evidence_snapshot_json,
                            confirmed_at,valid_until,created_at
                        ) VALUES (?,?,?,?,?,?,?,?,?)""",
                        (
                            str(uuid.uuid4()), candidate_id, str(evidence.get("predicate") or "unknown"),
                            json.dumps(evidence.get("value"), ensure_ascii=False, sort_keys=True),
                            evidence.get("claim_id"),
                            json.dumps(snapshot, ensure_ascii=False, sort_keys=True),
                            evidence.get("confirmed_at") or now, evidence.get("valid_until"), now,
                        ),
                    )

            for metric in route_metrics:
                candidate_id = candidate_db_ids.get(str(metric.get("candidate_id")))
                if candidate_id is None:
                    continue
                metric_id = str(metric.get("id") or uuid.uuid4())
                key = (str(metric.get("candidate_id")), str(metric.get("day_pointer")), str(metric.get("meal_segment", "unspecified")))
                route_db_ids[key] = metric_id
                connection.execute(
                    """INSERT INTO restaurant_route_metrics(
                        id,run_id,candidate_id,day_pointer,meal_segment,origin_ref,destination_ref,
                        origin_to_restaurant_seconds,restaurant_to_destination_seconds,
                        origin_to_destination_seconds,detour_seconds,status,source_ref,captured_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        metric_id, run_id, candidate_id, str(metric.get("day_pointer") or "/days/0"),
                        str(metric.get("meal_segment") or "unspecified"), str(metric.get("origin_ref") or ""),
                        str(metric.get("destination_ref") or ""), metric.get("origin_to_restaurant_seconds"),
                        metric.get("restaurant_to_destination_seconds"), metric.get("origin_to_destination_seconds"),
                        metric.get("detour_seconds"), value(metric.get("status", "unknown")),
                        str(metric.get("source_ref") or "amap:route"), metric.get("captured_at") or now,
                    ),
                )

            for anchor in anchors:
                source_candidate_id = str(anchor.get("candidate_id"))
                candidate_id = candidate_db_ids.get(source_candidate_id)
                if candidate_id is None:
                    continue
                day_pointer = str(anchor.get("day_pointer") or "/days/0")
                meal_segment = str(anchor.get("meal_segment") or "unspecified")
                metric_id = route_db_ids.get((source_candidate_id, day_pointer, meal_segment))
                connection.execute(
                    """INSERT INTO restaurant_anchors(
                        id,run_id,candidate_id,day_pointer,meal_segment,slot,route_metric_id,
                        detour_seconds,reason,risk_json,created_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        str(anchor.get("id") or uuid.uuid4()), run_id, candidate_id, day_pointer,
                        meal_segment, value(anchor.get("slot", "unselected")), metric_id,
                        max(0, int(anchor.get("detour_seconds", 0) or 0)),
                        str(anchor.get("reason") or ""), json.dumps(list(anchor.get("risk") or []), ensure_ascii=False), now,
                    ),
                )

            for area in areas:
                center = area.get("center") or {}
                connection.execute(
                    """INSERT INTO restaurant_dining_areas(
                        id,run_id,day_pointer,kind,center_json,radius_meters,label,anchor_poi,
                        nearby_poi_count,knowledge_match_count,source_refs_json,applies_to,risks_json,created_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        str(area.get("id") or uuid.uuid4()), run_id, str(area.get("day_pointer") or "/days/0"),
                        value(area.get("kind", "fallback")), json.dumps(center, ensure_ascii=False, sort_keys=True),
                        max(1, int(area.get("radius_meters", 800) or 800)), str(area.get("label") or "附近"),
                        area.get("anchor_poi"), max(0, int(area.get("nearby_poi_count", 0) or 0)),
                        max(0, int(area.get("knowledge_match_count", 0) or 0)),
                        json.dumps(area.get("source_refs") or [], ensure_ascii=False),
                        str(area.get("applies_to") or area.get("kind") or "fallback"),
                        json.dumps(list(area.get("risks") or []), ensure_ascii=False), now,
                    ),
                )

            for attempt in source_attempts:
                connection.execute(
                    """INSERT INTO restaurant_source_attempts(
                        id,run_id,provider,purpose,target_ref,status,attempt_no,error_code,
                        error_message,started_at,finished_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        str(attempt.get("id") or uuid.uuid4()), run_id, str(attempt.get("provider") or "amap"),
                        str(attempt.get("purpose") or "research"), str(attempt.get("target_ref") or ""),
                        value(attempt.get("status", "failed")), int(attempt.get("attempt_no", 1) or 1),
                        attempt.get("error_code"), (attempt.get("error_message") or "")[:500] or None,
                        attempt.get("started_at") or now, attempt.get("finished_at") or now,
                    ),
                )

            for issue in review_issues:
                connection.execute(
                    """INSERT INTO restaurant_review_issues(
                        id,run_id,target_kind,target_ref,status,details_json,created_at,updated_at
                    ) VALUES (?,?,?,?,?,?,?,?)""",
                    (
                        str(issue.get("id") or uuid.uuid4()), run_id,
                        value(issue.get("target_kind", "property_match")), str(issue.get("target_ref") or ""),
                        value(issue.get("status", "open")),
                        json.dumps(issue.get("details") or {}, ensure_ascii=False, sort_keys=True), now, now,
                    ),
                )

            connection.execute(
                """UPDATE restaurant_runs SET status=?,knowledge_snapshot_json=?,summary_json=?,
                   error_code=?,error_message=?,finished_at=?,updated_at=?
                   WHERE id=? AND status IN ('queued','running')""",
                (
                    status, json.dumps(knowledge_snapshot, ensure_ascii=False, sort_keys=True),
                    json.dumps(summary, ensure_ascii=False, sort_keys=True), error_code,
                    (error_message or "")[:500] or None, now, now, run_id,
                ),
            )
        return True

    def finalization_anchors(self, *, trip_id: str, trip_version_id: str, connection=None) -> dict:
        """Return the latest non-dismissed anchors for final hotel routing.

        ``connection`` is optional for backwards compatibility.  The hotel
        finalizer supplies its own ``BEGIN IMMEDIATE`` connection so the
        restaurant snapshot used to build the LLM input and the snapshot
        checked before TripVersion commit come from the same SQLite view.
        """
        owned = connection is None
        connection = connection or self.database.connect()
        try:
            run = connection.execute(
                """SELECT * FROM restaurant_runs WHERE trip_id=? AND trip_version_id=?
                   AND status IN ('ready','partial') ORDER BY created_at DESC LIMIT 1""",
                (trip_id, trip_version_id),
            ).fetchone()
            if run is None:
                return {"run_id": None, "status": "absent", "anchors": []}
            rows = connection.execute(
                """SELECT a.*,c.id AS c_id,c.display_name,c.normalized_name,c.city,c.source_kind,
                          c.source_ref,c.knowledge_entity_id,c.planner_pointer,c.property_id,c.amap_poi_id,
                          c.resolution_status,c.knowledge_signals_json,c.dynamic_status,c.reservation_status,
                          c.address,c.location_json,c.tel,c.eligibility,c.reasons_json
                     FROM restaurant_anchors a JOIN restaurant_candidates c ON c.id=a.candidate_id
                    WHERE a.run_id=? ORDER BY a.slot,a.created_at""", (run["id"],)
            ).fetchall()
            anchors = []
            for row in rows:
                choice = connection.execute(
                    "SELECT event_type FROM restaurant_choice_events WHERE anchor_id=? ORDER BY created_at DESC,id DESC LIMIT 1",
                    (row["id"],),
                ).fetchone()
                if choice and choice["event_type"] == "dismiss":
                    continue
                item = self._project_anchor(connection, row)
                item["choice"] = choice["event_type"] if choice else None
                anchors.append(item)
            return {"run_id": run["id"], "status": run["status"], "anchors": anchors,
                    "meal_options": json.loads(run["summary_json"] or "{}").get("meal_options", []),
                    "breakfast_options": json.loads(run["summary_json"] or "{}").get("breakfast_options", []),
                    "knowledge_snapshot": json.loads(run["knowledge_snapshot_json"] or "{}")}
        finally:
            if owned:
                connection.close()

    def latest_meal_options(self, *, trip_id: str, trip_version_id: str, connection=None) -> dict:
        """Read the newest lightweight meal snapshot for one immutable version."""

        owned = connection is None
        connection = connection or self.database.connect()
        try:
            row = connection.execute(
                """SELECT id,status,summary_json FROM restaurant_runs
                   WHERE trip_id=? AND trip_version_id=?
                     AND status IN ('ready','partial')
                   ORDER BY created_at DESC LIMIT 1""",
                (trip_id, trip_version_id),
            ).fetchone()
            if row is None:
                return {"run_id": None, "status": "absent", "meal_options": [], "breakfast_options": []}
            try:
                summary = json.loads(row["summary_json"] or "{}")
            except (TypeError, ValueError):
                summary = {}
            if summary.get("mode") != "meal_options_v1":
                return {"run_id": row["id"], "status": row["status"], "meal_options": [], "breakfast_options": []}
            return {
                "run_id": row["id"], "status": row["status"],
                "meal_options": list(summary.get("meal_options") or []),
                "breakfast_options": list(summary.get("breakfast_options") or []),
            }
        finally:
            if owned:
                connection.close()
