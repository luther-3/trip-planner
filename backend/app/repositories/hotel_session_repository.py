"""Pinned trip-version hotel search sessions and discovery persistence."""

from dataclasses import dataclass
from datetime import date, datetime, timezone
from hashlib import sha256
import json
import uuid

from ..db import Database
from ..models.hotels import HotelSearchContext
from ..models.jobs import JobTargetKind, JobType
from ..repositories.job_repository import JobRepository
from ..repositories.trip_repository import TripRepository


class HotelSessionError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class CreatedHotelSession:
    session_id: str
    trip_id: str
    trip_version_id: str
    status: str
    reused: bool


class HotelSessionRepository:
    def __init__(
        self, database: Database, trip_repository: TripRepository, *, job_max_attempts: int = 2
    ) -> None:
        self.database = database
        self.trips = trip_repository
        self.jobs = JobRepository(database)
        self.job_max_attempts = job_max_attempts

    def create(
        self,
        trip_id: str,
        context: HotelSearchContext,
        *,
        idempotency_key: str,
        trip_version_id: str | None = None,
        config_snapshot: dict | None = None,
    ) -> CreatedHotelSession:
        snapshot = (
            self.trips.get_version(trip_id, trip_version_id)
            if trip_version_id
            else self.trips.get_current_snapshot(trip_id)
        )
        if snapshot is None:
            raise HotelSessionError("trip_not_found", "行程不存在")
        self._validate_dates(context, snapshot.plan.start_date, snapshot.plan.end_date)
        context_json = json.dumps(
            context.model_dump(mode="json"),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        context_hash = sha256(context_json.encode("utf-8")).hexdigest()
        key_hash = sha256(idempotency_key.encode("utf-8")).hexdigest()
        request_hash = sha256(
            f"{snapshot.version_id}:{context_hash}".encode("utf-8")
        ).hexdigest()
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            prior = connection.execute(
                "SELECT id,trip_version_id,status,request_hash FROM hotel_search_sessions WHERE trip_id=? AND idempotency_key_hash=?",
                (trip_id, key_hash),
            ).fetchone()
            if prior:
                if prior["request_hash"] != request_hash:
                    raise HotelSessionError(
                        "hotel_session_conflict", "幂等键已用于不同的酒店搜索条件"
                    )
                return CreatedHotelSession(
                    prior["id"], trip_id, prior["trip_version_id"], prior["status"], True
                )
            session_id = str(uuid.uuid4())
            connection.execute(
                "INSERT INTO hotel_search_sessions(id,trip_id,trip_version_id,trip_version_no,plan_hash,status,transportation,context_json,context_hash,config_snapshot,idempotency_key_hash,request_hash,created_at,updated_at) "
                "VALUES (?,?,?,?,?,'queued',?,?,?,?,?,?,?,?)",
                (
                    session_id, trip_id, snapshot.version_id, snapshot.version_no,
                    snapshot.plan_hash, context.transportation.value, context_json,
                    context_hash,
                    json.dumps(config_snapshot or {}, ensure_ascii=False, sort_keys=True),
                    key_hash, request_hash, now, now,
                ),
            )
            self.jobs.enqueue_in_connection(
                connection,
                JobTargetKind.HOTEL_SEARCH_SESSION,
                session_id,
                JobType.HOTEL_DISCOVER,
                max_attempts=self.job_max_attempts,
            )
        return CreatedHotelSession(
            session_id, trip_id, snapshot.version_id, "queued", False
        )

    def load_discovery_input(self, session_id: str) -> dict:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT s.*,v.plan_json,v.city FROM hotel_search_sessions s JOIN trip_versions v ON v.id=s.trip_version_id WHERE s.id=?",
                (session_id,),
            ).fetchone()
        if row is None:
            raise HotelSessionError("hotel_session_not_found", "酒店搜索会话不存在")
        return {
            "session": dict(row),
            "context": HotelSearchContext.model_validate_json(row["context_json"]),
            "plan": json.loads(row["plan_json"]),
            "city": row["city"],
        }

    def mark_discovering(self, session_id: str) -> None:
        with self.database.transaction() as connection:
            result = connection.execute(
                "UPDATE hotel_search_sessions SET status='discovering',started_at=COALESCE(started_at,?),updated_at=? WHERE id=? AND status IN ('queued','partial','failed')",
                (
                    datetime.now(timezone.utc).isoformat(),
                    datetime.now(timezone.utc).isoformat(),
                    session_id,
                ),
            )
        if result.rowcount != 1:
            raise HotelSessionError("hotel_session_terminal", "酒店搜索会话不可执行")

    def save_discovery(
        self,
        session_id: str,
        *,
        areas: list[dict],
        hotels: list[dict],
        status: str,
        summary: dict,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            connection.execute("DELETE FROM hotel_discovered_properties WHERE session_id=?", (session_id,))
            connection.execute("DELETE FROM hotel_recommended_areas WHERE session_id=?", (session_id,))
            area_ids: dict[str, str] = {}
            for area in areas:
                area_id = area.get("id") or str(uuid.uuid4())
                area_ids[area["key"]] = area_id
                connection.execute(
                    "INSERT INTO hotel_recommended_areas(id,session_id,purpose,name,center_longitude,center_latitude,radius_meters,source_kind,selection_status,metrics_json,created_at,updated_at) "
                    "VALUES (?,?, 'main',?,?,?,?,?,'suggested',?,?,?)",
                    (
                        area_id, session_id, area["name"], area["longitude"],
                        area["latitude"], area.get("radius_meters", 1500),
                        area.get("source_kind", "derived"),
                        json.dumps(area.get("metrics", {}), ensure_ascii=False, sort_keys=True),
                        now, now,
                    ),
                )
            for hotel in hotels:
                connection.execute(
                    "INSERT INTO hotel_discovered_properties(id,session_id,area_id,property_id,amap_poi_id,name,address,longitude,latitude,status,source_ref,created_at,updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,'pending_price',?,?,?)",
                    (
                        str(uuid.uuid4()), session_id, area_ids.get(hotel["area_key"]),
                        hotel.get("property_id"), hotel["poi_id"], hotel["name"],
                        hotel.get("address"), hotel["longitude"], hotel["latitude"],
                        f"amap:poi:{hotel['poi_id']}", now, now,
                    ),
                )
            connection.execute(
                "UPDATE hotel_search_sessions SET status=?,summary_json=?,error_code=NULL,error_message=NULL,finished_at=?,updated_at=? WHERE id=?",
                (status, json.dumps(summary, ensure_ascii=False), now, now, session_id),
            )

    def record_attempt(
        self,
        session_id: str,
        *,
        provider: str,
        purpose: str,
        target_ref: str,
        status: str,
        attempt_no: int,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO hotel_source_attempts(id,session_id,provider,purpose,target_ref,status,attempt_no,error_code,error_message,started_at,finished_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    str(uuid.uuid4()), session_id, provider, purpose, target_ref, status,
                    attempt_no, error_code, error_message[:500] if error_message else None,
                    now, now,
                ),
            )

    def mark_failed(self, session_id: str, code: str, message: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            connection.execute(
                "UPDATE hotel_search_sessions SET status='failed',error_code=?,error_message=?,finished_at=?,updated_at=? WHERE id=?",
                (code, message[:500], now, now, session_id),
            )

    def get_detail(self, session_id: str) -> dict | None:
        with self.database.connect() as connection:
            session = connection.execute(
                "SELECT * FROM hotel_search_sessions WHERE id=?", (session_id,)
            ).fetchone()
            if session is None:
                return None
            areas = [dict(row) for row in connection.execute(
                "SELECT * FROM hotel_recommended_areas WHERE session_id=? ORDER BY created_at,id",
                (session_id,),
            )]
            hotels = [dict(row) for row in connection.execute(
                "SELECT * FROM hotel_discovered_properties WHERE session_id=? ORDER BY name,amap_poi_id",
                (session_id,),
            )]
            attempts = [dict(row) for row in connection.execute(
                "SELECT provider,purpose,status,attempt_no,error_code,started_at,finished_at FROM hotel_source_attempts WHERE session_id=? ORDER BY started_at",
                (session_id,),
            )]
        result = dict(session)
        for key in ("context_json", "config_snapshot", "summary_json"):
            result[key.removesuffix("_json")] = json.loads(result.pop(key) or "null")
        for area in areas:
            area["metrics"] = json.loads(area.pop("metrics_json"))
        result.update(recommended_areas=areas, discovered_hotels=hotels, attempts=attempts)
        return result

    def request_cancel(self, session_id: str) -> bool:
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT status FROM hotel_search_sessions WHERE id=?", (session_id,)
            ).fetchone()
            if row is None:
                return False
            if row["status"] in {"ready", "partial", "failed", "cancelled"}:
                raise HotelSessionError("hotel_session_terminal", "酒店搜索会话已经终止")
            connection.execute(
                "UPDATE hotel_search_sessions SET cancel_requested=1,status=CASE WHEN status='queued' THEN 'cancelled' ELSE status END,updated_at=? WHERE id=?",
                (now, session_id),
            )
            connection.execute(
                "UPDATE jobs SET cancel_requested=1,status=CASE WHEN status IN ('queued','retry_wait') THEN 'cancelled' ELSE status END,updated_at=? WHERE target_kind='hotel_search_session' AND target_id=? AND status IN ('queued','retry_wait','leased')",
                (now, session_id),
            )
        return True

    def add_custom_areas(self, session_id: str, overrides: list[dict]) -> list[str]:
        now = datetime.now(timezone.utc).isoformat()
        created: list[str] = []
        with self.database.transaction() as connection:
            if connection.execute(
                "SELECT 1 FROM hotel_search_sessions WHERE id=?", (session_id,)
            ).fetchone() is None:
                raise HotelSessionError("hotel_session_not_found", "酒店搜索会话不存在")
            for area in overrides:
                canonical = json.dumps(
                    {
                        "session_id": session_id,
                        "name": area["name"].strip(),
                        "longitude": area["longitude"],
                        "latitude": area["latitude"],
                        "radius_meters": area["radius_meters"],
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
                area_id = str(uuid.uuid5(uuid.NAMESPACE_URL, canonical))
                connection.execute(
                    "INSERT OR IGNORE INTO hotel_recommended_areas(id,session_id,purpose,name,center_longitude,center_latitude,radius_meters,source_kind,selection_status,metrics_json,created_at,updated_at) "
                    "VALUES (?,?,'main',?,?,?,?,'custom','accepted','{}',?,?)",
                    (
                        area_id, session_id, area["name"].strip(), area["longitude"],
                        area["latitude"], area["radius_meters"], now, now,
                    ),
                )
                created.append(area_id)
        return created

    @staticmethod
    def _validate_dates(context: HotelSearchContext, start: str, end: str) -> None:
        trip_start = date.fromisoformat(start)
        trip_end = date.fromisoformat(end)
        if context.check_in_date > trip_start or context.check_out_date < trip_end:
            raise HotelSessionError(
                "hotel_context_mismatch", "酒店入住日期未覆盖行程住宿范围"
            )
