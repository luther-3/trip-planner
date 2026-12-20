"""Deterministic hotel-property resolution and append-only evidence projection."""

from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
import re
import sqlite3
from urllib.parse import urlsplit, urlunsplit
import uuid

from ..db import Database
from ..models.hotels import EvidenceField, EvidenceSourceKind, OpeningPrecision


BRAND_ALIASES = {
    "汉庭": "hanting",
    "你好": "nihao",
    "星程": "starway",
    "桔子": "orange",
    "全季": "ji",
    "citigo欢阁": "citigo",
    "citigo": "citigo",
    "桔子水晶": "crystal-orange",
    "城际": "intercity",
    "漫心": "manxin",
}
BRAND_ALLOWLIST = frozenset(BRAND_ALIASES.values())


class HotelPropertyError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class EffectiveHotelEvidence:
    field: str
    status: str
    value: str | None
    precision: str | None
    evidence_ids: list[str]


def sanitize_public_url(url: str | None) -> str | None:
    if not url:
        return None
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
        raise HotelPropertyError("hotel_evidence_url_invalid", "证据 URL 非法")
    port = f":{parts.port}" if parts.port else ""
    return urlunsplit((parts.scheme.lower(), f"{parts.hostname.lower()}{port}", parts.path or "/", "", ""))


class HotelPropertyRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def create_candidate(
        self,
        *,
        city: str,
        name: str,
        address: str | None = None,
        longitude: float | None = None,
        latitude: float | None = None,
        amap_poi_id: str | None = None,
    ) -> str:
        with self.database.transaction() as connection:
            if amap_poi_id:
                row = connection.execute(
                    "SELECT id,city FROM hotel_properties WHERE amap_poi_id=?", (amap_poi_id,)
                ).fetchone()
                if row:
                    if row["city"] != city:
                        raise HotelPropertyError(
                            "hotel_property_city_conflict", "高德物业跨城市冲突"
                        )
                    return row["id"]
            property_id = str(uuid.uuid4())
            now = datetime.now(timezone.utc).isoformat()
            connection.execute(
                "INSERT INTO hotel_properties(id,city,canonical_name,canonical_address,longitude,latitude,amap_poi_id,resolution_status,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,'review_required',?,?)",
                (property_id, city, name.strip(), address, longitude, latitude, amap_poi_id, now, now),
            )
            self._create_issue(
                connection,
                "property_match",
                "hotel_property",
                property_id,
                {"candidate": {"city": city, "name": name, "address": address}},
            )
        return property_id

    def create_resolved_amap(self, *, city: str, name: str, address: str, longitude: float, latitude: float, amap_poi_id: str) -> str:
        with self.database.transaction() as connection:
            existing=connection.execute("SELECT id FROM hotel_properties WHERE amap_poi_id=?",(amap_poi_id,)).fetchone()
            if existing: return existing["id"]
            property_id=str(uuid.uuid4()); now=datetime.now(timezone.utc).isoformat()
            connection.execute("INSERT INTO hotel_properties(id,city,canonical_name,canonical_address,longitude,latitude,amap_poi_id,resolution_status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,'resolved',?,?)",(property_id,city,name,address,longitude,latitude,amap_poi_id,now,now))
            self._bind_source(connection,property_id,"amap",amap_poi_id)
        return property_id

    def resolve_property(
        self,
        property_id: str,
        *,
        expected_issue_id: str,
        expected_updated_at: str | None = None,
        provider: str | None = None,
        source_property_id: str | None = None,
        longitude: float | None = None,
        latitude: float | None = None,
        amap_poi_id: str | None = None,
        actor: str = "local_user",
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            issue = connection.execute(
                "SELECT * FROM hotel_review_issues WHERE id=? AND target_kind='hotel_property' AND target_id=? AND status='open'",
                (expected_issue_id, property_id),
            ).fetchone()
            if issue is None or (
                expected_updated_at is not None and issue["updated_at"] != expected_updated_at
            ):
                raise HotelPropertyError("hotel_review_conflict", "物业审核已变化")
            if (longitude is None) != (latitude is None):
                raise HotelPropertyError("hotel_property_invalid", "经纬度必须同时提供")
            if longitude is not None and not (-180 <= longitude <= 180 and -90 <= latitude <= 90):
                raise HotelPropertyError("hotel_property_invalid", "物业坐标非法")
            connection.execute(
                "UPDATE hotel_properties SET resolution_status='resolved',longitude=COALESCE(?,longitude),latitude=COALESCE(?,latitude),amap_poi_id=COALESCE(?,amap_poi_id),updated_at=? WHERE id=?",
                (longitude, latitude, amap_poi_id, now, property_id),
            )
            if provider and source_property_id:
                self._bind_source(connection, property_id, provider, source_property_id)
            resolution = json.dumps(
                {"decision": "resolve", "actor": actor}, ensure_ascii=False
            )
            connection.execute(
                "UPDATE hotel_review_issues SET status='resolved',resolution_json=?,resolved_at=?,updated_at=? WHERE id=?",
                (resolution, now, now, expected_issue_id),
            )

    def bind_source(self, property_id: str, provider: str, source_property_id: str) -> None:
        with self.database.transaction() as connection:
            self._bind_source(connection, property_id, provider, source_property_id)

    @staticmethod
    def _bind_source(
        connection: sqlite3.Connection,
        property_id: str,
        provider: str,
        source_property_id: str,
    ) -> None:
        target = connection.execute(
            "SELECT city,resolution_status FROM hotel_properties WHERE id=?", (property_id,)
        ).fetchone()
        if target is None or target["resolution_status"] != "resolved":
            raise HotelPropertyError("hotel_property_ambiguous", "物业尚未唯一解析")
        existing = connection.execute(
            "SELECT p.id,p.city FROM hotel_property_source_ids s JOIN hotel_properties p ON p.id=s.property_id WHERE s.provider=? AND s.source_property_id=?",
            (provider.lower(), source_property_id),
        ).fetchone()
        if existing:
            if existing["id"] == property_id:
                return
            code = "hotel_property_city_conflict" if existing["city"] != target["city"] else "hotel_property_ambiguous"
            raise HotelPropertyError(code, "来源物业 ID 已绑定到其他物业")
        connection.execute(
            "INSERT INTO hotel_property_source_ids(id,provider,source_property_id,property_id,created_at) VALUES (?,?,?,?,?)",
            (
                str(uuid.uuid4()), provider.lower(), source_property_id, property_id,
                datetime.now(timezone.utc).isoformat(),
            ),
        )

    def add_evidence(
        self,
        property_id: str,
        *,
        field: EvidenceField,
        value: str,
        precision: OpeningPrecision | None,
        source_kind: EvidenceSourceKind,
        provider: str,
        source_platform: str | None,
        source_url: str | None,
        title: str | None,
        excerpt: str,
        captured_at: datetime | None = None,
        valid_until: datetime | None = None,
        entity_matched: bool = False,
        trusted_single_source: bool = False,
    ) -> str:
        normalized_value = self._normalize_value(field, value)
        if len(excerpt) > 2000:
            excerpt = excerpt[:2000]
        if field == EvidenceField.OPENING_DATE and precision is None:
            raise HotelPropertyError("hotel_evidence_invalid", "开业日期证据缺少精度")
        if field == EvidenceField.BRAND_ID and precision is not None:
            raise HotelPropertyError("hotel_evidence_invalid", "品牌证据不能包含日期精度")
        sanitized_url = sanitize_public_url(source_url)
        content_hash = sha256(excerpt.encode("utf-8")).hexdigest()
        now = captured_at or datetime.now(timezone.utc)
        status = (
            "confirmed"
            if (source_kind == EvidenceSourceKind.OFFICIAL_PAGE and entity_matched)
            or trusted_single_source
            else "candidate"
        )
        evidence_id = str(uuid.uuid4())
        value_json = json.dumps({"value": normalized_value}, ensure_ascii=False, sort_keys=True)
        with self.database.transaction() as connection:
            if connection.execute(
                "SELECT 1 FROM hotel_properties WHERE id=?", (property_id,)
            ).fetchone() is None:
                raise HotelPropertyError("hotel_property_not_found", "酒店物业不存在")
            existing = connection.execute(
                "SELECT id FROM hotel_property_evidence WHERE property_id=? AND field=? AND content_hash=?",
                (property_id, field.value, content_hash),
            ).fetchone()
            if existing:
                return existing["id"]
            connection.execute(
                "INSERT INTO hotel_property_evidence(id,property_id,field,value_json,precision,source_kind,provider,source_platform,source_url,title,excerpt,content_hash,captured_at,valid_until,status) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    evidence_id, property_id, field.value, value_json,
                    precision.value if precision else None, source_kind.value,
                    provider.strip().lower(), source_platform, sanitized_url, title,
                    excerpt, content_hash, now.isoformat(),
                    valid_until.isoformat() if valid_until else None, status,
                ),
            )
            projection = self._effective_in_connection(connection, property_id, field)
            if projection.status == "conflict":
                self._create_issue(
                    connection,
                    "evidence_conflict",
                    "hotel_property",
                    property_id,
                    {"field": field.value, "evidence_ids": projection.evidence_ids},
                )
        return evidence_id

    def effective_evidence(
        self, property_id: str, field: EvidenceField
    ) -> EffectiveHotelEvidence:
        with self.database.connect() as connection:
            return self._effective_in_connection(connection, property_id, field)

    def resolve_evidence_conflict(
        self,
        issue_id: str,
        *,
        selected_evidence_id: str,
        expected_updated_at: str,
        actor: str = "local_user",
    ) -> str:
        now = datetime.now(timezone.utc).isoformat()
        resolution_id = str(uuid.uuid4())
        with self.database.transaction() as connection:
            issue = connection.execute(
                "SELECT * FROM hotel_review_issues WHERE id=? AND issue_kind='evidence_conflict' AND status='open'",
                (issue_id,),
            ).fetchone()
            if issue is None or issue["updated_at"] != expected_updated_at:
                raise HotelPropertyError("hotel_review_conflict", "证据审核已变化")
            selected = connection.execute(
                "SELECT * FROM hotel_property_evidence WHERE id=? AND property_id=?",
                (selected_evidence_id, issue["target_id"]),
            ).fetchone()
            if selected is None:
                raise HotelPropertyError("hotel_evidence_invalid", "所选证据不存在")
            resolution_hash = sha256(
                f"{issue_id}:{selected_evidence_id}:{now}".encode("utf-8")
            ).hexdigest()
            connection.execute(
                "INSERT INTO hotel_property_evidence(id,property_id,field,value_json,precision,source_kind,provider,source_platform,source_url,title,excerpt,content_hash,captured_at,valid_until,status) "
                "VALUES (?,?,?,?,?,'user_paste','local_resolution',NULL,NULL,'人工冲突决议',?,?,?,NULL,'confirmed')",
                (
                    resolution_id, selected["property_id"], selected["field"],
                    selected["value_json"], selected["precision"],
                    f"selected evidence {selected_evidence_id}", resolution_hash, now,
                ),
            )
            connection.execute(
                "UPDATE hotel_review_issues SET status='resolved',resolution_json=?,resolved_at=?,updated_at=? WHERE id=?",
                (
                    json.dumps(
                        {
                            "decision": "select_evidence",
                            "selected_evidence_id": selected_evidence_id,
                            "resolution_evidence_id": resolution_id,
                            "actor": actor,
                        },
                        ensure_ascii=False,
                    ),
                    now,
                    now,
                    issue_id,
                ),
            )
        return resolution_id

    @staticmethod
    def _effective_in_connection(
        connection: sqlite3.Connection, property_id: str, field: EvidenceField
    ) -> EffectiveHotelEvidence:
        rows = connection.execute(
            "SELECT * FROM hotel_property_evidence WHERE property_id=? AND field=? AND status!='rejected' ORDER BY captured_at,id",
            (property_id, field.value),
        ).fetchall()
        if not rows:
            return EffectiveHotelEvidence(field.value, "unknown", None, None, [])
        resolutions = [row for row in rows if row["provider"] == "local_resolution"]
        if resolutions:
            selected = resolutions[-1]
            return EffectiveHotelEvidence(
                field.value,
                "confirmed",
                json.loads(selected["value_json"])["value"],
                selected["precision"],
                [selected["id"]],
            )
        grouped: dict[str, list[sqlite3.Row]] = {}
        for row in rows:
            value = json.loads(row["value_json"])["value"]
            grouped.setdefault(value, []).append(row)
        credible_values: dict[str, list[sqlite3.Row]] = {}
        for value, evidence in grouped.items():
            official = [row for row in evidence if row["status"] == "confirmed"]
            accommodation_providers = {
                row["provider"]
                for row in evidence
                if row["source_kind"] == "accommodation_source"
            }
            if official or len(accommodation_providers) >= 2:
                credible_values[value] = evidence
        all_ids = [row["id"] for row in rows]
        independent_providers = {
            row["provider"]
            for row in rows
            if row["source_kind"] == "accommodation_source"
        }
        has_confirmed_source = any(row["status"] == "confirmed" for row in rows)
        if len(grouped) > 1 and (has_confirmed_source or len(independent_providers) >= 2):
            return EffectiveHotelEvidence(field.value, "conflict", None, None, all_ids)
        if len(credible_values) == 1:
            value, evidence = next(iter(credible_values.items()))
            precisions = {row["precision"] for row in evidence if row["precision"]}
            if field == EvidenceField.OPENING_DATE and len(precisions) != 1:
                return EffectiveHotelEvidence(field.value, "conflict", None, None, all_ids)
            precision = next(iter(precisions)) if precisions else None
            return EffectiveHotelEvidence(
                field.value, "confirmed", value, precision, [row["id"] for row in evidence]
            )
        return EffectiveHotelEvidence(field.value, "candidate", None, None, all_ids)

    @staticmethod
    def _normalize_value(field: EvidenceField, value: str) -> str:
        normalized = value.strip()
        if field == EvidenceField.BRAND_ID:
            key = re.sub(r"[\s·・_-]+", "", normalized).lower()
            normalized = BRAND_ALIASES.get(key, normalized.lower())
            if normalized not in BRAND_ALLOWLIST:
                raise HotelPropertyError("hotel_brand_not_allowed", "品牌不在确认白名单中")
        return normalized

    @staticmethod
    def _create_issue(
        connection: sqlite3.Connection,
        issue_kind: str,
        target_kind: str,
        target_id: str,
        details: dict,
    ) -> str:
        details_json = json.dumps(details, ensure_ascii=False, sort_keys=True)
        existing = connection.execute(
            "SELECT id FROM hotel_review_issues WHERE issue_kind=? AND target_kind=? AND target_id=? AND status='open' AND details_json=?",
            (issue_kind, target_kind, target_id, details_json),
        ).fetchone()
        if existing:
            return existing["id"]
        issue_id = str(uuid.uuid4())
        now = datetime.now(timezone.utc).isoformat()
        connection.execute(
            "INSERT INTO hotel_review_issues(id,issue_kind,target_kind,target_id,details_json,status,created_at,updated_at) VALUES (?,?,?,?,?,'open',?,?)",
            (issue_id, issue_kind, target_kind, target_id, details_json, now, now),
        )
        return issue_id
