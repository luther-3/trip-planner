"""Append-only persistence for hotel-list prescreen facts and shortlist versions."""

from datetime import datetime, timezone
from hashlib import sha256
import json
import uuid

from ..db import Database
from ..models.hotel_lists import effective_hotel_ranking_preference
from ..services.hotel_list_shortlist import PrescreenCandidate, ShortlistEntry


class ThinShortlistConflictError(ValueError):
    code = "thin_enrichment_stale"


class HotelShortlistRepository:
    def __init__(self, database: Database) -> None: self.database = database

    def latest_candidates(self, batch_id: str) -> list[dict]:
        with self.database.connect() as connection:
            rows = connection.execute(
                """SELECT c.* FROM hotel_list_candidates c WHERE c.batch_id=?
                   AND c.version=(SELECT MAX(x.version) FROM hotel_list_candidates x WHERE x.batch_id=c.batch_id AND x.logical_key=c.logical_key)
                   ORDER BY json_extract(c.data_json,'$.first_seen_order'),c.id""", (batch_id,)
            ).fetchall()
        return [dict(row) | {"data": json.loads(row["data_json"])} for row in rows]

    def append_resolution(self, candidate_id: str, property_id: str, *, status: str = "resolved") -> str:
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            row = connection.execute("SELECT * FROM hotel_list_candidates WHERE id=?", (candidate_id,)).fetchone()
            if row is None: raise KeyError("hotel list candidate not found")
            if connection.execute("SELECT 1 FROM hotel_properties WHERE id=? AND resolution_status='resolved'", (property_id,)).fetchone() is None:
                raise ValueError("hotel list property is not resolved")
            version = connection.execute("SELECT MAX(version)+1 FROM hotel_list_candidates WHERE batch_id=? AND logical_key=?", (row["batch_id"], row["logical_key"])).fetchone()[0]
            new_id = str(uuid.uuid4())
            connection.execute(
                "INSERT INTO hotel_list_candidates(id,batch_id,logical_key,version,data_json,source_observation_ids_json,merge_reason_codes_json,property_id,resolution_status,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (new_id,row["batch_id"],row["logical_key"],version,row["data_json"],row["source_observation_ids_json"],row["merge_reason_codes_json"],property_id,status,row["status"],now),
            )
        return new_id

    def save_route_metric(self, batch_id: str, candidate_id: str, property_id: str, context_hash: str, metrics: dict, refs: list[str]) -> str:
        metric_id=str(uuid.uuid4()); now=datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            connection.execute("INSERT INTO hotel_list_route_metrics(id,batch_id,candidate_id,property_id,context_hash,metric_kind,metrics_json,source_refs_json,captured_at) VALUES(?,?,?,?,?,'prescreen',?,?,?)", (metric_id,batch_id,candidate_id,property_id,context_hash,json.dumps(metrics,sort_keys=True),json.dumps(refs,sort_keys=True),now))
        return metric_id

    def create_version(self, batch_id: str, entries: tuple[ShortlistEntry, ...], *, kind: str, partial_acknowledged: bool, config: dict, supersedes_id: str | None = None, replaced_entry_ids: dict[str, str] | None = None) -> str:
        if not entries:
            raise ValueError("hotel shortlist cannot be empty")
        if len(entries)>5: raise ValueError("hotel shortlist candidate limit")
        digest=sha256(json.dumps([(e.candidate_id,e.property_id,e.slot.value,e.reason.value) for e in entries],sort_keys=True).encode()).hexdigest()
        now=datetime.now(timezone.utc).isoformat(); shortlist_id=str(uuid.uuid4())
        config = dict(config)
        with self.database.transaction() as connection:
            batch = connection.execute(
                "SELECT strategy_kind,strategy_area_id FROM hotel_list_batches WHERE id=? AND deleted_at IS NULL",
                (batch_id,),
            ).fetchone()
            if batch is None:
                raise KeyError("hotel list batch not found")
            strategy_kind = batch["strategy_kind"]
            if config.get("strategy_kind") is not None and config.get("strategy_kind") != strategy_kind:
                raise ThinShortlistConflictError("酒店策略已变化，本次短名单已过期")
            config["strategy_kind"] = strategy_kind
            config["strategy_area_id"] = batch["strategy_area_id"]
            version=connection.execute("SELECT COALESCE(MAX(version),0)+1 FROM hotel_shortlist_versions WHERE batch_id=?",(batch_id,)).fetchone()[0]
            connection.execute("INSERT INTO hotel_shortlist_versions(id,batch_id,version,kind,supersedes_id,candidate_digest,config_snapshot,partial_acknowledged,strategy_kind,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",(shortlist_id,batch_id,version,kind,supersedes_id,digest,json.dumps(config,sort_keys=True),int(partial_acknowledged),strategy_kind,now))
            for position,entry in enumerate(entries,1):
                connection.execute("INSERT INTO hotel_shortlist_entries(id,shortlist_version_id,candidate_id,property_id,slot,position,reason_codes_json,metrics_json,replaced_entry_id,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",(str(uuid.uuid4()),shortlist_id,entry.candidate_id,entry.property_id,entry.slot.value,position,json.dumps([entry.reason.value]),json.dumps(entry.metrics,sort_keys=True),(replaced_entry_ids or {}).get(entry.candidate_id),now))
            connection.execute("UPDATE hotel_list_batches SET status='shortlist_ready',failure_code=NULL,failure_message=NULL,updated_at=? WHERE id=?",(now,batch_id))
        return shortlist_id

    def create_thin_version(
        self, batch_id: str, entries: tuple[ShortlistEntry, ...], *,
        expected_digest: str, expected_job_id: str | None,
        expected_trip_version_id: str, config: dict,
        expected_strategy_kind: str | None = None,
        expected_ranking_preference: str | None = None,
    ) -> str:
        """Atomically validate the thin run and publish its shortlist.

        The provider work happens before this transaction.  Rechecking every
        mutable pointer here prevents an old worker from publishing after a
        name edit, retry, or trip-version change.
        """
        if not entries or len(entries) > 5:
            raise ValueError("hotel shortlist candidate limit")
        digest = sha256(json.dumps(
            [(e.candidate_id, e.property_id, e.slot.value, e.reason.value) for e in entries],
            sort_keys=True,
        ).encode()).hexdigest()
        now = datetime.now(timezone.utc).isoformat()
        # Bind the immutable shortlist to the exact confirmed name digest.
        # This is server-owned provenance; callers cannot claim an arbitrary
        # input digest through config.
        config = dict(config)
        config["input_names_digest"] = expected_digest
        if expected_strategy_kind is None:
            expected_strategy_kind = config.get("strategy_kind")
        with self.database.transaction() as connection:
            row = connection.execute(
                """SELECT b.name_confirmation_hash,b.enrichment_digest,b.enrichment_job_id,
                          b.strategy_kind,b.strategy_area_id,b.query_context_json,
                          s.trip_version_id,t.current_version_id
                     FROM hotel_list_batches b
                     JOIN hotel_search_sessions s ON s.id=b.session_id
                     JOIN trips t ON t.id=s.trip_id
                    WHERE b.id=? AND b.deleted_at IS NULL""", (batch_id,)
            ).fetchone()
            if row is None:
                raise KeyError("hotel list batch not found")
            if (
                row["name_confirmation_hash"] != expected_digest
                or row["enrichment_digest"] != expected_digest
                or row["enrichment_job_id"] != expected_job_id
                or row["trip_version_id"] != expected_trip_version_id
                or row["current_version_id"] != expected_trip_version_id
            ):
                raise ThinShortlistConflictError("酒店候选或行程版本已变化，本次结果已过期")
            if expected_strategy_kind != row["strategy_kind"]:
                raise ThinShortlistConflictError("酒店策略已变化，本次结果已过期")
            try:
                query_context = json.loads(row["query_context_json"] or "{}")
                current_ranking_preference = effective_hotel_ranking_preference(
                    query_context, row["strategy_kind"],
                )
            except (TypeError, ValueError) as exc:
                raise ThinShortlistConflictError("酒店排序偏好已变化，本次结果已过期") from exc
            if (
                current_ranking_preference != expected_ranking_preference
                or config.get("ranking_preference") != current_ranking_preference
            ):
                raise ThinShortlistConflictError("酒店排序偏好已变化，本次结果已过期")
            if config.get("strategy_kind") is not None and config.get("strategy_kind") != row["strategy_kind"]:
                raise ThinShortlistConflictError("酒店策略已变化，本次结果已过期")
            if config.get("strategy_area_id") is not None and config.get("strategy_area_id") != row["strategy_area_id"]:
                raise ThinShortlistConflictError("酒店策略区域已变化，本次结果已过期")
            config["strategy_kind"] = row["strategy_kind"]
            config["strategy_area_id"] = row["strategy_area_id"]
            config["ranking_preference"] = current_ranking_preference
            prior = connection.execute(
                "SELECT id FROM hotel_shortlist_versions WHERE batch_id=? ORDER BY version DESC LIMIT 1",
                (batch_id,),
            ).fetchone()
            version = connection.execute(
                "SELECT COALESCE(MAX(version),0)+1 FROM hotel_shortlist_versions WHERE batch_id=?", (batch_id,)
            ).fetchone()[0]
            shortlist_id = str(uuid.uuid4())
            connection.execute(
                "INSERT INTO hotel_shortlist_versions(id,batch_id,version,kind,supersedes_id,candidate_digest,config_snapshot,partial_acknowledged,strategy_kind,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (shortlist_id, batch_id, version, "auto_draft", prior["id"] if prior else None, digest,
                 json.dumps(config, ensure_ascii=False, sort_keys=True), 0, row["strategy_kind"], now),
            )
            for position, entry in enumerate(entries, 1):
                connection.execute(
                    "INSERT INTO hotel_shortlist_entries(id,shortlist_version_id,candidate_id,property_id,slot,position,reason_codes_json,metrics_json,replaced_entry_id,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (str(uuid.uuid4()), shortlist_id, entry.candidate_id, entry.property_id,
                     entry.slot.value, position, json.dumps([entry.reason.value]),
                     json.dumps(entry.metrics, sort_keys=True), None, now),
                )
            connection.execute(
                "UPDATE hotel_list_batches SET status='shortlist_ready',failure_code=NULL,failure_message=NULL,updated_at=? WHERE id=?",
                (now, batch_id),
            )
        return shortlist_id

    def version_detail(self, shortlist_id: str) -> dict:
        with self.database.connect() as connection:
            version=connection.execute("SELECT * FROM hotel_shortlist_versions WHERE id=?",(shortlist_id,)).fetchone()
            if version is None: raise KeyError("hotel shortlist not found")
            entries=connection.execute("""SELECT e.*,c.data_json FROM hotel_shortlist_entries e JOIN hotel_list_candidates c ON c.id=e.candidate_id WHERE e.shortlist_version_id=? ORDER BY e.position""",(shortlist_id,)).fetchall()
            confirmation=connection.execute("SELECT * FROM hotel_shortlist_confirmations WHERE shortlist_version_id=?",(shortlist_id,)).fetchone()
        try:
            config_snapshot = json.loads(version["config_snapshot"] or "{}")
        except (TypeError, ValueError):
            config_snapshot = {}
        if "ranking_preference" in config_snapshot:
            ranking_preference = config_snapshot["ranking_preference"]
        elif config_snapshot.get("thin_flow") is True:
            # Old thin snapshots used their area strategy as the ranking
            # strategy. Non-thin legacy versions have no such preference.
            ranking_preference = config_snapshot.get("strategy_kind")
        else:
            ranking_preference = None
        strategy_area_id = config_snapshot.get("strategy_area_id")
        safe_entries=[]
        for row in entries:
            item=dict(row); data=json.loads(item.pop("data_json")); item["candidate_summary"]={"hotel_name":data.get("hotel_name"),"visible_start_price_minor":data.get("visible_start_price_minor"),"rating_text":data.get("rating_text")}; safe_entries.append(item)
        return dict(version)|{
            "strategy_area_id": strategy_area_id,
            "ranking_preference": ranking_preference,
            "entries":safe_entries,
            "confirmed":confirmation is not None,
        }

    def latest(self, batch_id: str) -> dict | None:
        with self.database.connect() as connection:
            row=connection.execute("SELECT id FROM hotel_shortlist_versions WHERE batch_id=? ORDER BY version DESC LIMIT 1",(batch_id,)).fetchone()
        return self.version_detail(row[0]) if row else None

    def confirmed(self, batch_id: str) -> dict | None:
        with self.database.connect() as connection:
            row=connection.execute("""SELECT v.id FROM hotel_shortlist_versions v JOIN hotel_shortlist_confirmations c ON c.shortlist_version_id=v.id WHERE v.batch_id=? ORDER BY v.version DESC LIMIT 1""",(batch_id,)).fetchone()
        return self.version_detail(row[0]) if row else None
