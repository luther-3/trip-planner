"""Offline readiness smoke test.

By default this command is read-only: it selects a compatible AuditRun from the
source database, copies only a redacted minimum projection to a temporary
database, and runs the real repository/pipeline there. ``--apply`` is required
before a run may be written to the source database.
"""

import argparse
import asyncio
import hashlib
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.adapters.readiness.audit import AuditReadinessProducer
from app.db import Database
from app.repositories.readiness_repository import ReadinessRepository
from app.services.readiness_pipeline import ReadinessPipeline
from app.repositories.audit_repository import AuditRepository
from app.repositories.trip_repository import TripRepository
from app.repositories.effective_knowledge_repository import EffectiveKnowledgeRepository
from app.services.trip_audit_pipeline import TripAuditPipeline
from app.adapters.audit.amap import AmapAuditProvider
from app.adapters.audit.public_search import DisabledPublicSearchProvider
from app.services.amap_service import AmapService
from app.config import get_settings


def _source_connection(data_dir: Path) -> sqlite3.Connection:
    path = data_dir / "trip_planner.sqlite3"
    if not path.exists():
        raise FileNotFoundError(path)
    connection = sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def _select_audit(connection: sqlite3.Connection, requested: str | None) -> tuple[sqlite3.Row | None, bool]:
    """Select current-compatible Audit first, then latest real historical Audit."""
    requested_clause = " AND a.id=?" if requested else ""
    args: tuple[object, ...] = (requested,) if requested else ()
    current = connection.execute(
        f"""SELECT a.* FROM audit_runs a JOIN trips t ON t.id=a.trip_id
            WHERE a.status IN ('completed','partial')
              AND a.trip_version_id=t.current_version_id{requested_clause}
            ORDER BY a.created_at DESC LIMIT 1""", args
    ).fetchone()
    if current is not None:
        return current, True
    historical = connection.execute(
        f"""SELECT a.* FROM audit_runs a JOIN trips t ON t.id=a.trip_id
            WHERE a.status IN ('completed','partial'){requested_clause}
            ORDER BY a.created_at DESC LIMIT 1""", args
    ).fetchone()
    return historical, False


def _redacted_plan(raw: str, *, preserve_names: bool = False) -> str:
    source = json.loads(raw)
    if preserve_names:
        # Keep the complete TripPlan shape for the real parser. This JSON is
        # confined to the temporary database and is never printed.
        return raw
    days = []
    for day_index, day in enumerate(source.get("days", [])):
        attractions = []
        for index, item in enumerate(day.get("attractions", [])):
            attractions.append({"name": f"attraction-{day_index}-{index}",
                                "address": "", "location": item.get("location", {"longitude": 0, "latitude": 0}),
                                "visit_duration": item.get("visit_duration", 0), "description": "", "category": "attraction"})
        days.append({"date": day.get("date"), "day_index": day.get("day_index", day_index + 1),
                     "description": "", "transportation": day.get("transportation", "公共交通"),
                     "accommodation": day.get("accommodation", ""), "attractions": attractions, "meals": []})
    return json.dumps({"city": "smoke", "start_date": source.get("start_date"), "end_date": source.get("end_date"),
                       "days": days, "overall_suggestions": "", "weather_info": []}, ensure_ascii=False)


def _copy_minimum(source: sqlite3.Connection, destination: Database, audit: sqlite3.Row | None, *, preserve_names: bool = False) -> tuple[str, str]:
    destination.initialize()
    trip_id, version_id, audit_id = "00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002", "00000000-0000-4000-8000-000000000003"
    finding_map: dict[str, str] = {}
    with destination.transaction() as target:
        version_id_source = audit["trip_version_id"] if audit is not None else source.execute("SELECT current_version_id FROM trips ORDER BY updated_at DESC LIMIT 1").fetchone()[0]
        source_version = source.execute("SELECT * FROM trip_versions WHERE id=?", (version_id_source,)).fetchone()
        if source_version is None:
            raise RuntimeError("selected_audit_version_missing")
        now = datetime.now(timezone.utc).isoformat()
        plan_json = _redacted_plan(source_version["plan_json"], preserve_names=preserve_names)
        plan_hash = hashlib.sha256(plan_json.encode("utf-8")).hexdigest()
        target.execute("INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) VALUES(?,?,?,?,?,?,?,?,?)", (trip_id, version_id, now, now, 1, "smoke", source_version["start_date"], source_version["end_date"], plan_json))
        target.execute("INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)", (version_id, trip_id, source_version["version_no"], source_version["plan_schema_version"], plan_hash, "smoke", source_version["start_date"], source_version["end_date"], plan_json, now))
        seed_existing = audit is not None and not preserve_names
        if seed_existing:
            target.execute("INSERT INTO audit_runs(id,trip_id,trip_version_id,trip_version_no,plan_hash,status,idempotency_key_hash,request_hash,config_snapshot,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)", (audit_id, trip_id, version_id, source_version["version_no"], plan_hash, audit["status"], "smoke-audit-key", "smoke-audit-request", "{}", now, now))
        findings = source.execute("SELECT * FROM audit_findings WHERE audit_run_id=?", (audit["id"],)).fetchall() if seed_existing else []
        for index, finding in enumerate(findings):
            new_id = f"smoke-finding-{index}"
            finding_map[finding["id"]] = new_id
            target.execute("INSERT INTO audit_findings(id,audit_run_id,rule_code,target_kind,target_pointer,target_label,target_hash,status,severity,message,details_json,checked_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (new_id, audit_id, "smoke", "attraction", finding["target_pointer"], "redacted", "smoke-target", finding["status"], finding["severity"], "redacted", "{}", now))
        bookings = source.execute("SELECT * FROM audit_booking_readiness WHERE audit_run_id=?", (audit["id"],)).fetchall() if seed_existing else []
        for index, booking in enumerate(bookings):
            target.execute("INSERT INTO audit_booking_readiness(id,audit_run_id,finding_id,target_pointer,requirement_status,reservation_type,official_url,checked_at) VALUES(?,?,?,?,?,?,?,?)", (f"smoke-booking-{index}", audit_id, finding_map.get(booking["finding_id"]), booking["target_pointer"], booking["requirement_status"], booking["reservation_type"], "https://example.invalid/smoke", now))
        evidence = source.execute("SELECT e.* FROM audit_evidence e JOIN audit_findings f ON f.id=e.finding_id WHERE f.audit_run_id=?", (audit["id"],)).fetchall() if seed_existing else []
        for index, item in enumerate(evidence):
            fact = json.loads(item["fact_json"] or "{}")
            safe_fact = {key: value for key, value in fact.items() if key in {"official_open_at", "official_deadline"} and isinstance(value, str)}
            target.execute("INSERT INTO audit_evidence(id,finding_id,source_kind,authority_level,source_ref,title,excerpt,fact_json,captured_at,valid_until,content_hash,is_stale) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (f"smoke-evidence-{index}", finding_map.get(item["finding_id"]), "official_page", item["authority_level"], f"smoke-source-{index}", "redacted", "redacted", json.dumps(safe_fact), now, item["valid_until"], "smoke-content-hash", item["is_stale"]))
    return trip_id, version_id


def _run(database: Database, trip_id: str, version_id: str, audit_id: str) -> dict:
    repository = ReadinessRepository(database)
    run, _ = repository.create_run(trip_id, expected_trip_version_id=version_id, audit_run_id=audit_id, idempotency_key=f"smoke-{uuid.uuid4()}", config={"timezone": "Asia/Shanghai"}, producer_versions={"audit_readiness": "1"})
    asyncio.run(ReadinessPipeline(repository, producers=[AuditReadinessProducer()], timezone_name="Asia/Shanghai").process(type("Job", (), {"target_id": run["id"]})()))
    return repository.get_detail(run["id"])


def _run_isolated_audit(database: Database, trip_id: str, version_id: str) -> tuple[dict, int]:
    """Create and execute an audit only in the temporary database."""
    settings = get_settings()
    if not settings.amap_api_key:
        raise RuntimeError("amap_not_configured")
    audits = AuditRepository(database)
    run, _ = audits.create_run(
        trip_id, idempotency_key="smoke-isolated-audit", request={},
        config={"smoke": True}, max_attempts=1,
    )
    pipeline = TripAuditPipeline(
        audits, TripRepository(database),
        knowledge_repository=EffectiveKnowledgeRepository(database),
        amap=AmapAuditProvider(AmapService(api_key=settings.amap_api_key)),
        public_search=DisabledPublicSearchProvider(),
        # Public search is deliberately disabled; no official page fetcher is
        # supplied, so this mode cannot expand into unbounded web calls.
        max_external_calls=min(settings.audit_max_external_calls, 30),
    )
    started = time.monotonic()
    asyncio.run(pipeline.process(type("Job", (), {"target_id": run["id"]})()))
    audit_detail = audits.get_detail(run["id"]) or {}
    readiness = _run(database, trip_id, version_id, run["id"])
    readiness["source_audit_status"] = audit_detail.get("status")
    readiness["findings"] = audit_detail.get("findings", [])
    readiness["booking_readiness"] = audit_detail.get("booking_readiness", [])
    return readiness, int((time.monotonic() - started) * 1000)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", type=Path, default=Path(__file__).resolve().parents[1] / "data")
    parser.add_argument("--audit-run-id", default=None)
    parser.add_argument("--apply", action="store_true", help="write the smoke run to the source database")
    parser.add_argument("--create-isolated-audit", action="store_true", help="create and run a real audit in a temporary database")
    args = parser.parse_args()
    with _source_connection(args.data_dir) as source:
        audit, source_current_compatible = _select_audit(source, args.audit_run_id)
        if not audit and not args.create_isolated_audit:
            print('{"status":"no_compatible_audit","network_calls":0,"source_current_compatible":false,"mode":"isolated"}')
            return 2
        booking_count = source.execute("SELECT COUNT(*) FROM audit_booking_readiness WHERE audit_run_id=?", (audit["id"],)).fetchone()[0] if audit else 0
        elapsed_ms = 0
        if args.create_isolated_audit and audit is None and source.execute("SELECT 1 FROM trips WHERE current_version_id IS NOT NULL LIMIT 1").fetchone() is None:
            print(json.dumps({"mode": "isolated-audit", "network": "skipped", "audit_status": "error", "action": "no_current_trip", "severity": "error", "count": 0, "elapsed": 0}))
            return 2
        if args.apply:
            database = Database(args.data_dir)
            database.initialize()
            detail = _run(database, audit["trip_id"], audit["trip_version_id"], audit["id"])
            mode = "apply"
        else:
            with tempfile.TemporaryDirectory(prefix="readiness-smoke-", ignore_cleanup_errors=True) as temp_dir:
                database = Database(Path(temp_dir))
                trip_id, version_id = _copy_minimum(source, database, audit, preserve_names=args.create_isolated_audit)
                if args.create_isolated_audit:
                    try:
                        detail, elapsed_ms = _run_isolated_audit(database, trip_id, version_id)
                    except RuntimeError as exc:
                        print(json.dumps({"mode": "isolated-audit", "network": "skipped", "audit_status": "error", "action": str(exc), "severity": "error", "count": 0, "elapsed": 0}))
                        return 2
                    booking_count = len(detail.get("booking_readiness", []))
                else:
                    detail = _run(database, trip_id, version_id, "smoke-audit")
            mode = "isolated"
    actions = detail.get("actions", [])
    print(json.dumps({"mode": "isolated-audit" if args.create_isolated_audit else mode,
                      "network": "amap" if args.create_isolated_audit else "none",
                      "audit_status": detail.get("source_audit_status", audit["status"] if audit else "not_run"),
                      "finding_count": len(detail.get("findings", [])),
                      "booking_count": booking_count,
                      "readiness_status": detail.get("status"),
                      "action_count": len(actions),
                      "severity_counts": {level: sum(item.get("severity") == level for item in actions) for level in ("blocking", "important", "info")},
                      "elapsed": elapsed_ms}))
    return 0 if detail.get("status") in {"ready", "partial"} else 1


if __name__ == "__main__":
    sys.exit(main())
