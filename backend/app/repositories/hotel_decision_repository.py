"""Immutable hotel decision inputs and reproducible result persistence."""

from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
import uuid

from ..db import Database
from ..models.jobs import JobTargetKind, JobType
from ..repositories.job_repository import JobRepository


class HotelDecisionError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class CreatedHotelDecision:
    decision_id: str
    trip_id: str
    trip_version_id: str
    status: str
    reused: bool


class HotelDecisionRepository:
    def __init__(self, database: Database, *, job_max_attempts: int = 2) -> None:
        self.database = database
        self.jobs = JobRepository(database)
        self.job_max_attempts = job_max_attempts

    def create(
        self,
        session_id: str,
        *,
        confirmed_import_ids: list[str],
        accepted_area_ids: list[str],
        include_departure_calculation: bool,
        idempotency_key: str,
        config_snapshot: dict,
    ) -> CreatedHotelDecision:
        now = datetime.now(timezone.utc)
        key_hash = sha256(idempotency_key.encode("utf-8")).hexdigest()
        normalized_request = json.dumps(
            {
                "confirmed_import_ids": sorted(set(confirmed_import_ids)),
                "accepted_area_ids": sorted(set(accepted_area_ids)),
                "include_departure_calculation": include_departure_calculation,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        request_hash = sha256(normalized_request.encode("utf-8")).hexdigest()
        with self.database.transaction() as connection:
            session = connection.execute(
                "SELECT * FROM hotel_search_sessions WHERE id=?", (session_id,)
            ).fetchone()
            if session is None:
                raise HotelDecisionError("hotel_session_not_found", "酒店搜索会话不存在")
            prior = connection.execute(
                "SELECT * FROM hotel_decision_runs WHERE session_id=? AND idempotency_key_hash=?",
                (session_id, key_hash),
            ).fetchone()
            if prior:
                if prior["request_hash"] != request_hash:
                    raise HotelDecisionError(
                        "hotel_confirmation_conflict", "幂等键已用于不同的决策输入"
                    )
                return CreatedHotelDecision(
                    prior["id"], prior["trip_id"], prior["trip_version_id"], prior["status"], True
                )
            if not confirmed_import_ids:
                raise HotelDecisionError("hotel_import_not_ready", "至少需要一个已确认酒店导入")
            placeholders = ",".join("?" for _ in confirmed_import_ids)
            imports = connection.execute(
                f"SELECT id FROM hotel_imports WHERE session_id=? AND status='confirmed' AND deleted_at IS NULL AND id IN ({placeholders})",
                (session_id, *confirmed_import_ids),
            ).fetchall()
            if {row["id"] for row in imports} != set(confirmed_import_ids):
                raise HotelDecisionError("hotel_import_not_ready", "酒店导入未确认或已回收")
            area_ids = set(accepted_area_ids)
            if area_ids:
                area_placeholders = ",".join("?" for _ in area_ids)
                known_areas = {
                    row["id"]
                    for row in connection.execute(
                        f"SELECT id FROM hotel_recommended_areas WHERE session_id=? AND id IN ({area_placeholders})",
                        (session_id, *sorted(area_ids)),
                    )
                }
                if known_areas != area_ids:
                    raise HotelDecisionError("hotel_context_mismatch", "接受区域不属于当前会话")
            snapshots = connection.execute(
                f"SELECT s.* FROM hotel_offer_snapshots s JOIN hotel_imports i ON i.id=s.import_id "
                f"WHERE i.session_id=? AND i.id IN ({placeholders}) AND i.deleted_at IS NULL "
                "ORDER BY s.property_id,s.captured_at DESC,s.id",
                (session_id, *confirmed_import_ids),
            ).fetchall()
            selected = []
            seen_properties: set[str] = set()
            for snapshot in snapshots:
                if snapshot["property_id"] in seen_properties:
                    continue
                if snapshot["context_hash"] != session["context_hash"]:
                    continue
                if datetime.fromisoformat(snapshot["expires_at"]) <= now:
                    continue
                if snapshot["availability"] != "available":
                    continue
                seen_properties.add(snapshot["property_id"])
                selected.append(snapshot)
            if not selected:
                raise HotelDecisionError(
                    "hotel_snapshot_incompatible", "没有未过期且条件兼容的酒店快照"
                )
            input_hashes = [self._snapshot_hash(dict(snapshot)) for snapshot in selected]
            input_hash = sha256("".join(sorted(input_hashes)).encode("ascii")).hexdigest()
            context = json.loads(session["context_json"])
            decision_id = str(uuid.uuid4())
            run_config = dict(config_snapshot)
            run_config["include_departure_calculation"] = include_departure_calculation
            connection.execute(
                "INSERT INTO hotel_decision_runs(id,trip_id,trip_version_id,trip_version_no,plan_hash,session_id,input_hash,accepted_area_ids_json,transportation,max_total_price_minor,departure_json,brand_allowlist_json,config_snapshot,provider_budget_json,status,idempotency_key_hash,request_hash,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,'queued',?,?,?,?)",
                (
                    decision_id, session["trip_id"], session["trip_version_id"],
                    session["trip_version_no"], session["plan_hash"], session_id,
                    input_hash, json.dumps(sorted(area_ids)), session["transportation"],
                    context["max_total_price_minor"],
                    json.dumps(context.get("departure"), ensure_ascii=False) if context.get("departure") else None,
                    json.dumps(config_snapshot.get("brand_allowlist", [])),
                    json.dumps(run_config, ensure_ascii=False, sort_keys=True),
                    json.dumps({"max_external_calls": config_snapshot.get("max_external_calls", 300)}),
                    key_hash, request_hash, now.isoformat(), now.isoformat(),
                ),
            )
            for snapshot, snapshot_hash in zip(selected, input_hashes):
                fixed = {
                    key: snapshot[key]
                    for key in (
                        "hotel_name", "address", "context_hash", "check_in_date",
                        "check_out_date", "adults", "children", "rooms", "currency",
                        "displayed_price_minor", "price_scope", "tax_status",
                        "normalized_total_price_minor", "availability", "captured_at", "expires_at",
                    )
                }
                connection.execute(
                    "INSERT INTO hotel_decision_inputs(id,run_id,snapshot_id,snapshot_hash,property_id,source_platform,source_deleted,fixed_facts_json,created_at) VALUES (?,?,?,?,?,?,0,?,?)",
                    (
                        str(uuid.uuid4()), decision_id, snapshot["id"], snapshot_hash,
                        snapshot["property_id"], snapshot["source_platform"],
                        json.dumps(fixed, ensure_ascii=False, sort_keys=True), now.isoformat(),
                    ),
                )
            self.jobs.enqueue_in_connection(
                connection,
                JobTargetKind.HOTEL_DECISION_RUN,
                decision_id,
                JobType.HOTEL_DECIDE,
                max_attempts=self.job_max_attempts,
            )
        return CreatedHotelDecision(
            decision_id, session["trip_id"], session["trip_version_id"], "queued", False
        )

    def load_pipeline_input(self, run_id: str) -> dict:
        with self.database.connect() as connection:
            run = connection.execute(
                "SELECT r.*,v.plan_json,v.city,s.context_json,s.context_hash AS session_context_hash FROM hotel_decision_runs r "
                "JOIN trip_versions v ON v.id=r.trip_version_id JOIN hotel_search_sessions s ON s.id=r.session_id WHERE r.id=?",
                (run_id,),
            ).fetchone()
            if run is None:
                raise HotelDecisionError("hotel_decision_not_found", "酒店决策不存在")
            inputs = connection.execute(
                "SELECT i.*,p.city,p.canonical_name,p.canonical_address,p.longitude,p.latitude,p.resolution_status,"
                "(SELECT d.area_id FROM hotel_discovered_properties d WHERE d.session_id=(SELECT session_id FROM hotel_decision_runs WHERE id=i.run_id) AND d.property_id=i.property_id ORDER BY d.created_at DESC LIMIT 1) AS area_id "
                "FROM hotel_decision_inputs i JOIN hotel_properties p ON p.id=i.property_id WHERE i.run_id=? ORDER BY i.property_id",
                (run_id,),
            ).fetchall()
            open_issues = {
                (row["target_kind"], row["target_id"])
                for row in connection.execute(
                    "SELECT target_kind,target_id FROM hotel_review_issues WHERE status='open'"
                )
            }
        return {
            "run": dict(run),
            "plan": json.loads(run["plan_json"]),
            "context": json.loads(run["context_json"]),
            "session_context_hash": run["session_context_hash"],
            "inputs": [dict(row) for row in inputs],
            "open_issues": open_issues,
        }

    def mark_running(self, run_id: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            result = connection.execute(
                "UPDATE hotel_decision_runs SET status='running',started_at=COALESCE(started_at,?),updated_at=? WHERE id=? AND status='queued'",
                (now, now, run_id),
            )
        if result.rowcount != 1:
            raise HotelDecisionError("hotel_decision_terminal", "酒店决策不可执行")

    def request_cancel(self, run_id: str) -> bool:
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            run = connection.execute(
                "SELECT status FROM hotel_decision_runs WHERE id=?", (run_id,)
            ).fetchone()
            if run is None:
                return False
            if run["status"] in {"completed", "partial", "failed", "cancelled"}:
                raise HotelDecisionError("hotel_decision_terminal", "酒店决策已经终止")
            queued = run["status"] == "queued"
            connection.execute(
                "UPDATE hotel_decision_runs SET cancel_requested=1,status=CASE WHEN status='queued' THEN 'cancelled' ELSE status END,finished_at=CASE WHEN status='queued' THEN ? ELSE finished_at END,updated_at=? WHERE id=?",
                (now, now, run_id),
            )
            connection.execute(
                "UPDATE jobs SET cancel_requested=1,status=CASE WHEN status IN ('queued','retry_wait') THEN 'cancelled' ELSE status END,updated_at=? WHERE target_kind='hotel_decision_run' AND target_id=? AND status IN ('queued','retry_wait','leased')",
                (now, run_id),
            )
        return queued

    def is_cancel_requested(self, run_id: str) -> bool:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT cancel_requested FROM hotel_decision_runs WHERE id=?", (run_id,)
            ).fetchone()
        return bool(row and row[0])

    def save_result(
        self,
        run_id: str,
        *,
        status: str,
        routes: list[dict],
        candidates: list[dict],
        summary: dict,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            connection.execute("DELETE FROM hotel_route_metrics WHERE run_id=?", (run_id,))
            connection.execute("DELETE FROM hotel_decision_candidates WHERE run_id=?", (run_id,))
            route_ids: dict[tuple[str, str], str] = {}
            for route in routes:
                route_id = str(uuid.uuid4())
                route_ids[(route["property_id"], route["leg_key"])] = route_id
                connection.execute(
                    "INSERT INTO hotel_route_metrics(id,run_id,property_id,leg_key,direction,trip_date,origin_name,destination_name,route_mode,distance_meters,duration_seconds,walking_distance_meters,transfer_count,source_ref,captured_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        route_id, run_id, route["property_id"], route["leg_key"],
                        route["direction"], route.get("trip_date"), route["origin_name"],
                        route["destination_name"], route["route_mode"], route["distance_meters"],
                        route["duration_seconds"], route.get("walking_distance_meters"),
                        route.get("transfer_count"), route["source_ref"], route["captured_at"],
                    ),
                )
            for candidate in candidates:
                related_routes = [
                    route_id for (property_id, _), route_id in route_ids.items()
                    if property_id == candidate["property_id"]
                ]
                connection.execute(
                    "INSERT INTO hotel_decision_candidates(id,run_id,property_id,snapshot_id,eligibility,eligibility_reasons_json,newness_tier,opening_status,maturity_risk,total_commute_seconds,worst_day_commute_seconds,total_transfer_count,metro_entrance_walk_meters,normalized_total_price_minor,comparable_group,strict_rank,candidate_slot,alternative_dimensions_json,alternative_score,explanation,evidence_ids_json,route_metric_ids_json,fixed_facts_json,created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        str(uuid.uuid4()), run_id, candidate["property_id"], candidate.get("snapshot_id"),
                        candidate["eligibility"], json.dumps(candidate["reasons"]),
                        candidate["newness_tier"], candidate["opening_status"],
                        int(candidate["maturity_risk"]), candidate.get("total_commute_seconds"),
                        candidate.get("worst_day_commute_seconds"), candidate.get("total_transfer_count"),
                        candidate.get("metro_entrance_walk_meters"), candidate.get("normalized_total_price_minor"),
                        candidate.get("comparable_group"), candidate.get("strict_rank"), candidate["slot"],
                        json.dumps(candidate.get("alternative_dimensions", [])),
                        candidate.get("alternative_score"), candidate["explanation"],
                        json.dumps(candidate.get("evidence_ids", [])), json.dumps(related_routes),
                        json.dumps(candidate["fixed_facts"], ensure_ascii=False, sort_keys=True), now,
                    ),
                )
            connection.execute(
                "UPDATE hotel_decision_runs SET status=?,summary_json=?,error_code=NULL,error_message=NULL,finished_at=?,updated_at=? WHERE id=?",
                (status, json.dumps(summary, ensure_ascii=False, sort_keys=True), now, now, run_id),
            )

    def mark_failed(self, run_id: str, code: str, message: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            connection.execute(
                "UPDATE hotel_decision_runs SET status='failed',error_code=?,error_message=?,finished_at=?,updated_at=? WHERE id=?",
                (code, message[:500], now, now, run_id),
            )

    def get_detail(self, run_id: str) -> dict | None:
        with self.database.connect() as connection:
            run = connection.execute("SELECT * FROM hotel_decision_runs WHERE id=?", (run_id,)).fetchone()
            if run is None:
                return None
            inputs = [dict(row) for row in connection.execute(
                "SELECT id,snapshot_id,snapshot_hash,property_id,source_platform,source_deleted,fixed_facts_json FROM hotel_decision_inputs WHERE run_id=? ORDER BY property_id",
                (run_id,),
            )]
            candidates = [dict(row) for row in connection.execute(
                "SELECT * FROM hotel_decision_candidates WHERE run_id=? ORDER BY CASE candidate_slot WHEN 'strict_1' THEN 1 WHEN 'strict_2' THEN 2 WHEN 'alternative' THEN 3 ELSE 4 END,strict_rank,property_id",
                (run_id,),
            )]
            routes = [dict(row) for row in connection.execute(
                "SELECT * FROM hotel_route_metrics WHERE run_id=? ORDER BY property_id,leg_key",
                (run_id,),
            )]
            pending = [dict(row) for row in connection.execute(
                "SELECT * FROM hotel_discovered_properties WHERE session_id=? AND status='pending_price' ORDER BY name,amap_poi_id",
                (run["session_id"],),
            )]
        result = dict(run)
        for key in ("accepted_area_ids_json", "brand_allowlist_json", "config_snapshot", "provider_budget_json", "summary_json"):
            result[key.removesuffix("_json")] = json.loads(result.pop(key) or "null")
        for item in inputs:
            item["fixed_facts"] = json.loads(item.pop("fixed_facts_json"))
        for item in candidates:
            for key in ("eligibility_reasons_json", "alternative_dimensions_json", "evidence_ids_json", "route_metric_ids_json", "fixed_facts_json"):
                item[key.removesuffix("_json")] = json.loads(item.pop(key))
        result.update(inputs=inputs, candidates=candidates, routes=routes, pending_price_hotels=pending)
        return result

    @staticmethod
    def _snapshot_hash(snapshot: dict) -> str:
        fixed = {
            key: snapshot[key]
            for key in sorted(snapshot)
            if key not in {"created_at"}
        }
        return sha256(
            json.dumps(fixed, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
