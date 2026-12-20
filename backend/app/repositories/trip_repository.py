"""Persistence for stable trips and immutable trip plan versions."""

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import uuid

from pydantic import ValidationError

from ..db import CorruptDataError, Database, UnsupportedSchemaError
from ..models.planning import PlanningKnowledgeRef
from ..models.schemas import TripPlan
from .planning_repository import PlanningRunRepository

SCHEMA_VERSION = 1


class TripVersionConflictError(RuntimeError):
    """The requested version or patch no longer matches the current trip."""


@dataclass(frozen=True)
class TripVersionSnapshot:
    trip_id: str
    version_id: str
    version_no: int
    parent_version_id: str | None
    plan_schema_version: int
    plan_hash: str
    plan: TripPlan
    created_at: str
    created_by_job_id: str | None = None
    generation_source: str = "legacy"
    planning_run_id: str | None = None

    @property
    def legacy(self) -> bool:
        return self.generation_source == "legacy"


def _normalize_uuid(value: str) -> str | None:
    try:
        return str(uuid.UUID(value, version=4))
    except (ValueError, AttributeError, TypeError):
        return None


def _canonical_json(plan: TripPlan) -> str:
    return json.dumps(plan.model_dump(mode="json"), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _plan_hash(plan_json: str) -> str:
    return hashlib.sha256(plan_json.encode("utf-8")).hexdigest()


class TripRepository:
    """Keep the old save/get API while persisting immutable version snapshots."""

    def __init__(self, database: Database) -> None:
        self.database = database

    def save(
        self,
        plan: TripPlan,
        *,
        planning_run_id: str | None = None,
        planning_status: str | None = None,
        planning_calls_used: int | None = None,
        planning_summary: dict | None = None,
        planning_error_code: str | None = None,
        planning_knowledge_used_refs: tuple[PlanningKnowledgeRef, ...] | list[PlanningKnowledgeRef] = (),
        created_by_job_id: str | None = None,
    ) -> str:
        with self.database.transaction() as connection:
            return self.save_in_connection(
                connection,
                plan,
                planning_run_id=planning_run_id,
                planning_status=planning_status,
                planning_calls_used=planning_calls_used,
                planning_summary=planning_summary,
                planning_error_code=planning_error_code,
                planning_knowledge_used_refs=planning_knowledge_used_refs,
                created_by_job_id=created_by_job_id,
            )

    def save_in_connection(
        self,
        connection,
        plan: TripPlan,
        *,
        planning_run_id: str | None = None,
        planning_status: str | None = None,
        planning_calls_used: int | None = None,
        planning_summary: dict | None = None,
        planning_error_code: str | None = None,
        planning_knowledge_used_refs: tuple[PlanningKnowledgeRef, ...] | list[PlanningKnowledgeRef] = (),
        created_by_job_id: str | None = None,
    ) -> str:
        """Persist one immutable version inside a caller-owned transaction.

        Shared planning jobs use this method so the trip/version, provenance,
        request binding, and queue success can commit as one SQLite unit.
        ``save`` remains the transaction-owning compatibility wrapper used by
        the synchronous planning path.
        """
        if not connection.in_transaction:
            raise RuntimeError("save_in_connection requires a caller-owned transaction")
        if created_by_job_id and not planning_run_id:
            raise ValueError("job-created trip versions require a planning run")
        trip_id = str(uuid.uuid4())
        version_id = str(uuid.uuid4())
        now = datetime.now(timezone.utc).isoformat()
        payload = _canonical_json(plan)
        plan_hash = _plan_hash(payload)
        used_refs = tuple(planning_knowledge_used_refs or ())
        connection.execute(
            "INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (trip_id, version_id, now, now, SCHEMA_VERSION, plan.city, plan.start_date, plan.end_date, payload),
        )
        connection.execute(
            "INSERT INTO trip_versions(id,trip_id,version_no,parent_version_id,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at,created_by_job_id,generation_source,planning_run_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (version_id, trip_id, 1, None, SCHEMA_VERSION, plan_hash, plan.city, plan.start_date, plan.end_date, payload, now,
             created_by_job_id, "planning" if planning_run_id else "legacy", planning_run_id),
        )
        if planning_run_id:
            status = planning_status or "success"
            result = connection.execute(
                """UPDATE planning_runs
                   SET trip_id=?,trip_version_id=?,status=?,calls_used=COALESCE(?,calls_used),
                       summary_json=COALESCE(?,summary_json),error_code=?,finished_at=?
                   WHERE id=? AND status='running'""",
                (
                    trip_id,
                    version_id,
                    status,
                    planning_calls_used,
                    json.dumps(planning_summary, ensure_ascii=False, sort_keys=True) if planning_summary is not None else None,
                    planning_error_code,
                    now,
                    planning_run_id,
                ),
            )
            if result.rowcount != 1:
                # Roll back the trip/version insert as well.  A version
                # must never claim a missing or already-finished run.
                raise TripVersionConflictError("planning run changed")
            if used_refs:
                snapshot = connection.execute(
                    "SELECT considered_claim_ids_json FROM planning_knowledge_snapshots WHERE planning_run_id=?",
                    (planning_run_id,),
                ).fetchone()
                if snapshot is None:
                    raise TripVersionConflictError("planning knowledge snapshot missing")
                try:
                    considered = set(json.loads(snapshot["considered_claim_ids_json"]))
                except (TypeError, json.JSONDecodeError) as exc:
                    raise TripVersionConflictError("planning knowledge snapshot invalid") from exc
                if any(item.claim_id not in considered for item in used_refs):
                    raise TripVersionConflictError("used knowledge claim was not considered")
                PlanningRunRepository.insert_knowledge_refs_in_connection(
                    connection, planning_run_id, used_refs
                )
        return trip_id

    def get(self, trip_id: str) -> TripPlan | None:
        snapshot = self.get_current_snapshot(trip_id)
        return snapshot.plan if snapshot else None

    def get_current_snapshot(self, trip_id: str) -> TripVersionSnapshot | None:
        normalized = _normalize_uuid(trip_id)
        if normalized is None:
            return None
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT t.schema_version AS mirror_schema_version, t.plan_json AS mirror_plan_json, "
                "v.* FROM trips t LEFT JOIN trip_versions v ON v.id=t.current_version_id "
                "WHERE t.id = ?", (normalized,)
            ).fetchone()
        if row is None:
            return None
        if row["mirror_schema_version"] != SCHEMA_VERSION:
            raise UnsupportedSchemaError("unsupported trip schema version")
        if row["id"] is None or row["trip_id"] != normalized:
            raise CorruptDataError("stored trip version pointer is invalid")
        if row["mirror_plan_json"] != row["plan_json"]:
            raise CorruptDataError("stored trip data is invalid")
        try:
            plan = TripPlan.model_validate(json.loads(row["plan_json"]))
        except (json.JSONDecodeError, ValidationError, TypeError) as exc:
            raise CorruptDataError("stored trip data is invalid") from exc
        return TripVersionSnapshot(
            trip_id=normalized, version_id=row["id"], version_no=row["version_no"],
            parent_version_id=row["parent_version_id"], plan_schema_version=row["plan_schema_version"],
            plan_hash=row["plan_hash"], plan=plan, created_at=row["created_at"],
            created_by_job_id=row["created_by_job_id"] if "created_by_job_id" in row.keys() else None,
            generation_source=row["generation_source"] if "generation_source" in row.keys() else "legacy",
            planning_run_id=row["planning_run_id"] if "planning_run_id" in row.keys() else None,
        )

    def get_version(self, trip_id: str, version_id: str) -> TripVersionSnapshot | None:
        normalized_trip = _normalize_uuid(trip_id)
        normalized_version = _normalize_uuid(version_id)
        if normalized_trip is None or normalized_version is None:
            return None
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT * FROM trip_versions WHERE id=? AND trip_id=?",
                (normalized_version, normalized_trip),
            ).fetchone()
        return self._snapshot_from_row(normalized_trip, row) if row else None

    def list_versions(self, trip_id: str) -> list[TripVersionSnapshot]:
        normalized = _normalize_uuid(trip_id)
        if normalized is None:
            return []
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM trip_versions WHERE trip_id=? ORDER BY version_no DESC", (normalized,)
            ).fetchall()
        return [self._snapshot_from_row(normalized, row) for row in rows]

    @staticmethod
    def _snapshot_from_row(trip_id: str, row) -> TripVersionSnapshot:
        try:
            plan = TripPlan.model_validate(json.loads(row["plan_json"]))
        except (json.JSONDecodeError, ValidationError, TypeError) as exc:
            raise CorruptDataError("stored trip data is invalid") from exc
        return TripVersionSnapshot(
            trip_id=trip_id, version_id=row["id"], version_no=row["version_no"],
            parent_version_id=row["parent_version_id"], plan_schema_version=row["plan_schema_version"],
            plan_hash=row["plan_hash"], plan=plan, created_at=row["created_at"],
            created_by_job_id=row["created_by_job_id"] if "created_by_job_id" in row.keys() else None,
            generation_source=row["generation_source"] if "generation_source" in row.keys() else "legacy",
            planning_run_id=row["planning_run_id"] if "planning_run_id" in row.keys() else None,
        )

    def assert_consistent(self) -> None:
        with self.database.connect() as connection:
            broken = connection.execute(
                "SELECT t.id FROM trips t LEFT JOIN trip_versions v ON v.id=t.current_version_id "
                "WHERE v.id IS NULL OR v.trip_id <> t.id"
            ).fetchall()
            if broken:
                raise CorruptDataError("trip current version pointer is invalid")

    def create_child_version(self, trip_id: str, *, expected_version_id: str, expected_plan_hash: str,
                             audit_run_id: str, suggestion_id: str, idempotency_key: str,
                             operations: list[dict]) -> TripVersionSnapshot:
        normalized = _normalize_uuid(trip_id)
        if normalized is None:
            raise TripVersionConflictError("trip not found")
        key_hash = _plan_hash(idempotency_key)
        with self.database.transaction() as connection:
            prior = connection.execute("SELECT result_version_id FROM audit_patch_applications WHERE audit_run_id=? AND idempotency_key_hash=?", (audit_run_id, key_hash)).fetchone()
            if prior:
                row = connection.execute("SELECT * FROM trip_versions WHERE id=?", (prior["result_version_id"],)).fetchone()
                if row is None:
                    raise CorruptDataError("application result is missing")
                return self._snapshot_from_row(normalized, row)
            current = connection.execute("SELECT t.current_version_id,v.* FROM trips t JOIN trip_versions v ON v.id=t.current_version_id WHERE t.id=?", (normalized,)).fetchone()
            if current is None or current["current_version_id"] != expected_version_id or current["plan_hash"] != expected_plan_hash:
                raise TripVersionConflictError("trip version changed")
            try:
                payload = json.loads(current["plan_json"])
            except json.JSONDecodeError as exc:
                raise CorruptDataError("stored trip data is invalid") from exc
            for operation in operations:
                if operation.get("op") != "remove" or not isinstance(operation.get("path"), str):
                    raise TripVersionConflictError("unsupported patch")
                parts = operation["path"].split("/")
                if len(parts) != 5 or parts[1] != "days" or parts[3] != "attractions":
                    raise TripVersionConflictError("unsupported patch path")
                try:
                    day_index, attraction_index = int(parts[2]), int(parts[4])
                except (ValueError, IndexError) as exc:
                    raise TripVersionConflictError("invalid patch path") from exc
                try:
                    payload["days"][day_index]["attractions"].pop(attraction_index)
                except (KeyError, IndexError, TypeError) as exc:
                    raise TripVersionConflictError("patch target not found") from exc
            plan = TripPlan.model_validate(payload)
            plan_json = _canonical_json(plan)
            now = datetime.now(timezone.utc).isoformat()
            version_id = str(uuid.uuid4())
            version_no = current["version_no"] + 1
            connection.execute(
                "INSERT INTO trip_versions(id,trip_id,version_no,parent_version_id,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at,generation_source,planning_run_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    version_id, normalized, version_no, expected_version_id, SCHEMA_VERSION,
                    _plan_hash(plan_json), plan.city, plan.start_date, plan.end_date, plan_json,
                    now, current["generation_source"] if "generation_source" in current.keys() else "legacy",
                    current["planning_run_id"] if "planning_run_id" in current.keys() else None,
                ),
            )
            connection.execute("INSERT INTO audit_patch_applications(id,audit_run_id,suggestion_id,idempotency_key_hash,base_version_id,result_version_id,created_at) VALUES (?,?,?,?,?,?,?)", (str(uuid.uuid4()), audit_run_id, suggestion_id, key_hash, expected_version_id, version_id, now))
            connection.execute("UPDATE trips SET current_version_id=?,updated_at=?,schema_version=?,city=?,start_date=?,end_date=?,plan_json=? WHERE id=?", (version_id, now, SCHEMA_VERSION, plan.city, plan.start_date, plan.end_date, plan_json, normalized))
            row = connection.execute("SELECT * FROM trip_versions WHERE id=?", (version_id,)).fetchone()
        return self._snapshot_from_row(normalized, row)

    def create_finalized_child_version_in_connection(
        self, connection, trip_id: str, *, expected_version_id: str,
        expected_plan_hash: str, plan: TripPlan, job_id: str | None,
    ) -> TripVersionSnapshot:
        """Insert one finalizer child and advance the current mirror atomically.

        The caller owns a ``BEGIN IMMEDIATE`` transaction that also updates the
        hotel confirmation.  This intentionally has no audit-patch lookup: the
        finalization confirmation/job is the sole idempotency owner.
        """
        normalized = _normalize_uuid(trip_id)
        if normalized is None:
            raise TripVersionConflictError("trip not found")
        current = connection.execute(
            "SELECT t.current_version_id,v.* FROM trips t JOIN trip_versions v "
            "ON v.id=t.current_version_id WHERE t.id=?", (normalized,),
        ).fetchone()
        if current is None or current["current_version_id"] != expected_version_id or current["plan_hash"] != expected_plan_hash:
            raise TripVersionConflictError("trip version changed")
        plan_json = _canonical_json(plan)
        now = datetime.now(timezone.utc).isoformat()
        version_id = str(uuid.uuid4())
        version_no = current["version_no"] + 1
        connection.execute(
            "INSERT INTO trip_versions(id,trip_id,version_no,parent_version_id,plan_schema_version,"
            "plan_hash,city,start_date,end_date,plan_json,created_at,created_by_job_id,generation_source,planning_run_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (version_id, normalized, version_no, expected_version_id, SCHEMA_VERSION,
             _plan_hash(plan_json), plan.city, plan.start_date, plan.end_date, plan_json,
             now, job_id,
             current["generation_source"] if "generation_source" in current.keys() else "legacy",
             current["planning_run_id"] if "planning_run_id" in current.keys() else None),
        )
        connection.execute(
            "UPDATE trips SET current_version_id=?,updated_at=?,schema_version=?,city=?,"
            "start_date=?,end_date=?,plan_json=? WHERE id=?",
            (version_id, now, SCHEMA_VERSION, plan.city, plan.start_date, plan.end_date,
             plan_json, normalized),
        )
        row = connection.execute("SELECT * FROM trip_versions WHERE id=?", (version_id,)).fetchone()
        return self._snapshot_from_row(normalized, row)

    def create_finalized_child_version(
        self, trip_id: str, *, expected_version_id: str, expected_plan_hash: str,
        plan: TripPlan, job_id: str | None,
    ) -> TripVersionSnapshot:
        with self.database.transaction() as connection:
            return self.create_finalized_child_version_in_connection(
                connection, trip_id, expected_version_id=expected_version_id,
                expected_plan_hash=expected_plan_hash, plan=plan, job_id=job_id,
            )
