"""Persistence for trusted planning runs and immutable provider attempts."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import uuid
from typing import Any, Iterable

from ..db import Database
from ..models.planning import (
    PlanningProviderResult,
    PlanningKnowledgeRef,
    PlanningKnowledgeSnapshot,
    PlanningRunSnapshot,
    PlanningRunStatus,
    planning_request_hash,
    planning_request_summary,
)


class PlanningRunRepository:
    """Store bounded planning provenance without storing provider error text."""

    def __init__(self, database: Database) -> None:
        self.database = database

    def start(self, request: Any, *, call_budget: int) -> PlanningRunSnapshot:
        now = datetime.now(timezone.utc).isoformat()
        run_id = str(uuid.uuid4())
        summary = planning_request_summary(request)
        city = str(summary.get("city") or "")
        with self.database.transaction() as connection:
            connection.execute(
                """INSERT INTO planning_runs(
                    id,city,status,call_budget,calls_used,request_hash,
                    request_summary_json,created_at,started_at
                ) VALUES(?,?, 'running', ?, 0, ?, ?, ?, ?)""",
                (
                    run_id,
                    city,
                    max(0, int(call_budget)),
                    planning_request_hash(request),
                    json.dumps(summary, ensure_ascii=False, sort_keys=True),
                    now,
                    now,
                ),
            )
            row = connection.execute("SELECT * FROM planning_runs WHERE id=?", (run_id,)).fetchone()
        return self._snapshot(row)

    def record_result(self, run_id: str, result: PlanningProviderResult[Any], *, attempt_no: int = 1) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            self.record_result_in_connection(
                connection, run_id, result, attempt_no=attempt_no, now=now
            )

    @staticmethod
    def record_result_in_connection(
        connection,
        run_id: str,
        result: PlanningProviderResult[Any],
        *,
        attempt_no: int = 1,
        now: str | None = None,
    ) -> None:
        timestamp = now or datetime.now(timezone.utc).isoformat()
        storage_data = result.storage_data()
        connection.execute(
            """INSERT INTO planning_source_attempts(
                id,planning_run_id,provider,purpose,status,source_ref,captured_at,
                call_budget,calls_used,data_json,error_code,attempt_no,started_at,finished_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                str(uuid.uuid4()),
                run_id,
                result.provider,
                result.purpose,
                result.status.value,
                result.source_ref,
                result.captured_at,
                result.budget.limit,
                result.budget.used,
                json.dumps(storage_data, ensure_ascii=False, sort_keys=True)
                if storage_data is not None
                else None,
                result.error_code,
                max(1, int(attempt_no)),
                timestamp,
                timestamp,
            ),
        )

    def record_results(self, run_id: str, results: Iterable[PlanningProviderResult[Any]]) -> None:
        for index, result in enumerate(results, start=1):
            self.record_result(run_id, result, attempt_no=index)

    @staticmethod
    def record_results_in_connection(
        connection,
        run_id: str,
        results: Iterable[PlanningProviderResult[Any]],
        *,
        now: str | None = None,
    ) -> None:
        for index, result in enumerate(results, start=1):
            PlanningRunRepository.record_result_in_connection(
                connection, run_id, result, attempt_no=index, now=now
            )

    def finish(
        self,
        run_id: str,
        *,
        status: PlanningRunStatus | str,
        calls_used: int,
        error_code: str | None = None,
        summary: dict[str, Any] | None = None,
    ) -> PlanningRunSnapshot | None:
        now = datetime.now(timezone.utc).isoformat()
        normalized = status.value if isinstance(status, PlanningRunStatus) else str(status)
        if normalized not in {item.value for item in PlanningRunStatus if item != PlanningRunStatus.RUNNING}:
            raise ValueError("invalid planning run status")
        with self.database.transaction() as connection:
            existing = connection.execute(
                "SELECT call_budget FROM planning_runs WHERE id=?", (run_id,)
            ).fetchone()
            if existing is None:
                return None
            bounded_calls = min(max(0, int(calls_used)), int(existing["call_budget"]))
            connection.execute(
                """UPDATE planning_runs
                   SET status=?,calls_used=?,error_code=?,summary_json=?,finished_at=?
                   WHERE id=?""",
                (
                    normalized,
                    bounded_calls,
                    error_code,
                    json.dumps(summary, ensure_ascii=False, sort_keys=True) if summary is not None else None,
                    now,
                    run_id,
                ),
            )
            if normalized == PlanningRunStatus.FAILED.value:
                # A failed run must never expose a used knowledge claim.  The
                # normal TripRepository binding writes refs in this same
                # transaction, but this guard also protects direct callers.
                connection.execute(
                    "DELETE FROM planning_knowledge_refs WHERE planning_run_id=?",
                    (run_id,),
                )
            row = connection.execute("SELECT * FROM planning_runs WHERE id=?", (run_id,)).fetchone()
        return self._snapshot(row) if row else None

    def record_knowledge_snapshot(
        self,
        run_id: str,
        snapshot: PlanningKnowledgeSnapshot | Any,
    ) -> None:
        """Persist the bounded considered-claims snapshot before generation."""

        with self.database.transaction() as connection:
            self.record_knowledge_snapshot_in_connection(
                connection, run_id, snapshot
            )

    @staticmethod
    def record_knowledge_snapshot_in_connection(
        connection,
        run_id: str,
        snapshot: PlanningKnowledgeSnapshot | Any,
        *,
        now: str | None = None,
    ) -> None:
        normalized = PlanningRunRepository._normalize_knowledge_snapshot(snapshot)
        run = connection.execute(
            "SELECT id,status FROM planning_runs WHERE id=?", (run_id,)
        ).fetchone()
        if run is None:
            raise KeyError("planning run not found")
        if run["status"] != PlanningRunStatus.RUNNING.value:
            raise ValueError("planning run is no longer writable")
        connection.execute(
            """INSERT INTO planning_knowledge_snapshots(
                planning_run_id,city,context_json,considered_claim_ids_json,
                claim_count,created_at
            ) VALUES(?,?,?,?,?,?)
            ON CONFLICT(planning_run_id) DO UPDATE SET
                city=excluded.city,
                context_json=excluded.context_json,
                considered_claim_ids_json=excluded.considered_claim_ids_json,
                claim_count=excluded.claim_count""",
            (
                run_id,
                normalized.city,
                json.dumps(normalized.context, ensure_ascii=False, sort_keys=True),
                json.dumps(list(normalized.considered_claim_ids), ensure_ascii=False),
                len(normalized.considered_claim_ids),
                now or datetime.now(timezone.utc).isoformat(),
            ),
        )

    def record_used_refs(
        self,
        run_id: str,
        refs: Iterable[PlanningKnowledgeRef | dict[str, Any]],
    ) -> None:
        """Compatibility writer for an already-successful planning run.

        New generation requests should pass refs to ``TripRepository.save`` so
        this insert and the TripVersion/run binding share one transaction.
        """

        refs = tuple(self._coerce_ref(item) for item in refs)
        if not refs:
            return
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT status FROM planning_runs WHERE id=?", (run_id,)
            ).fetchone()
            if row is None:
                raise KeyError("planning run not found")
            if row["status"] not in {
                PlanningRunStatus.SUCCESS.value,
                PlanningRunStatus.PARTIAL.value,
            }:
                raise ValueError("used knowledge requires a completed planning run")
            self.insert_knowledge_refs_in_connection(connection, run_id, refs)

    @staticmethod
    def insert_knowledge_refs_in_connection(
        connection,
        run_id: str,
        refs: Iterable[PlanningKnowledgeRef | dict[str, Any]],
    ) -> None:
        """Insert used refs under a caller-owned transaction."""

        for item in refs:
            ref = PlanningRunRepository._coerce_ref(item)
            connection.execute(
                """INSERT INTO planning_knowledge_refs(
                    id,planning_run_id,claim_id,entity_type,entity_id,entity_name,
                    predicate,evidence_text,source_url,target_pointer,usage,usage_basis,created_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(planning_run_id,claim_id,target_pointer) DO UPDATE SET
                    entity_type=excluded.entity_type,
                    entity_id=excluded.entity_id,
                    entity_name=excluded.entity_name,
                    predicate=excluded.predicate,
                    evidence_text=excluded.evidence_text,
                    source_url=excluded.source_url,
                    usage=excluded.usage,
                    usage_basis=excluded.usage_basis""",
                (
                    str(uuid.uuid4()),
                    run_id,
                    ref.claim_id,
                    ref.entity_type,
                    ref.entity_id,
                    ref.entity_name,
                    ref.predicate,
                    ref.evidence_text,
                    ref.source_url,
                    ref.target_pointer,
                    ref.usage,
                    ref.usage_basis,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )

    def knowledge(self, run_id: str) -> PlanningKnowledgeSnapshot | None:
        """Read the persisted knowledge snapshot and used refs for one run."""

        with self.database.connect() as connection:
            snapshot = connection.execute(
                "SELECT city,context_json,considered_claim_ids_json FROM planning_knowledge_snapshots WHERE planning_run_id=?",
                (run_id,),
            ).fetchone()
            refs = connection.execute(
                """SELECT claim_id,entity_type,entity_id,entity_name,predicate,
                          evidence_text,source_url,target_pointer,usage,usage_basis
                     FROM planning_knowledge_refs
                    WHERE planning_run_id=? ORDER BY target_pointer,claim_id""",
                (run_id,),
            ).fetchall()
        if snapshot is None:
            if not refs:
                return None
            return PlanningKnowledgeSnapshot(
                city="",
                context={},
                considered_claim_ids=(),
                used_refs=tuple(self._coerce_ref(dict(row)) for row in refs),
            )
        try:
            context = json.loads(snapshot["context_json"])
            considered = tuple(json.loads(snapshot["considered_claim_ids_json"]))
        except (TypeError, json.JSONDecodeError):
            context, considered = {}, ()
        return PlanningKnowledgeSnapshot(
            city=snapshot["city"],
            context=context if isinstance(context, dict) else {},
            considered_claim_ids=tuple(str(item) for item in considered),
            used_refs=tuple(self._coerce_ref(dict(row)) for row in refs),
        )

    def get(self, run_id: str) -> PlanningRunSnapshot | None:
        with self.database.connect() as connection:
            row = connection.execute("SELECT * FROM planning_runs WHERE id=?", (run_id,)).fetchone()
        return self._snapshot(row) if row else None

    def for_trip(self, trip_id: str, *, version_id: str | None = None) -> PlanningRunSnapshot | None:
        query = "SELECT * FROM planning_runs WHERE trip_id=?"
        params: list[Any] = [trip_id]
        if version_id:
            query += " AND trip_version_id=?"
            params.append(version_id)
        query += " ORDER BY created_at DESC LIMIT 1"
        with self.database.connect() as connection:
            row = connection.execute(query, params).fetchone()
        return self._snapshot(row) if row else None

    def _snapshot(self, row) -> PlanningRunSnapshot:
        with self.database.connect() as connection:
            sources = connection.execute(
                """SELECT provider,purpose,status,source_ref,captured_at,call_budget,calls_used,
                          error_code,data_json,attempt_no
                     FROM planning_source_attempts
                    WHERE planning_run_id=? ORDER BY attempt_no,id""",
                (row["id"],),
            ).fetchall()
        source_dicts = []
        for item in sources:
            source_dicts.append(
                {
                    "provider": item["provider"],
                    "purpose": item["purpose"],
                    "status": item["status"],
                    "source_ref": item["source_ref"],
                    "captured_at": item["captured_at"],
                    "call_budget": {
                        "limit": item["call_budget"],
                        "used": item["calls_used"],
                        "remaining": max(0, item["call_budget"] - item["calls_used"]),
                    },
                    "error_code": item["error_code"],
                    "data": json.loads(item["data_json"]) if item["data_json"] else None,
                }
            )
        return PlanningRunSnapshot(
            id=row["id"],
            city=row["city"],
            status=row["status"],
            call_budget=int(row["call_budget"]),
            calls_used=int(row["calls_used"]),
            request_hash=row["request_hash"],
            trip_id=row["trip_id"],
            trip_version_id=row["trip_version_id"],
            error_code=row["error_code"],
            summary=json.loads(row["summary_json"]) if row["summary_json"] else None,
            created_at=row["created_at"],
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            sources=tuple(source_dicts),
            knowledge=self.knowledge(row["id"]),
        )

    @staticmethod
    def _normalize_knowledge_snapshot(value: PlanningKnowledgeSnapshot | Any) -> PlanningKnowledgeSnapshot:
        if isinstance(value, PlanningKnowledgeSnapshot):
            return value
        city = str(getattr(value, "city", "") or "")
        considered = getattr(value, "considered_claim_ids", None)
        context = getattr(value, "context", None)
        if isinstance(value, dict):
            city = str(value.get("city") or city)
            considered = value.get("considered_claim_ids", considered)
            context = value.get("context", context)
        considered_ids = tuple(dict.fromkeys(str(item) for item in (considered or ())))
        if not isinstance(context, dict):
            context = {}
        return PlanningKnowledgeSnapshot(
            city=city,
            context=context,
            considered_claim_ids=considered_ids,
        )

    @staticmethod
    def _coerce_ref(value: PlanningKnowledgeRef | dict[str, Any]) -> PlanningKnowledgeRef:
        if isinstance(value, PlanningKnowledgeRef):
            return value
        if not isinstance(value, dict):
            raise TypeError("invalid planning knowledge ref")
        return PlanningKnowledgeRef(
            claim_id=str(value["claim_id"]),
            entity_type=str(value["entity_type"]),
            entity_id=str(value["entity_id"]),
            entity_name=str(value["entity_name"]),
            predicate=str(value["predicate"]),
            evidence_text=str(value.get("evidence_text") or value.get("evidence_excerpt") or ""),
            source_url=value.get("source_url"),
            target_pointer=str(value["target_pointer"]),
            usage=str(value.get("usage", "used")),
            usage_basis=str(value.get("usage_basis", "used_fact")),
        )
