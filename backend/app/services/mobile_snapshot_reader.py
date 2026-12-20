"""Consistent, read-only mobile exports of immutable trip versions."""

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import sqlite3
from uuid import UUID

from pydantic import ValidationError

from ..db import Database
from ..models.mobile_snapshot import (
    MobileHotelSelection,
    MobileReadinessEvidence,
    MobileReadinessItem,
    MobileReadinessSection,
    MobileSnapshotPayload,
    MobileSnapshotWire,
    MobileTicketEvidence,
    MobileTicketItem,
    MobileTicketSection,
    MobileTripItem,
    MobileTripList,
)
from .hotel_selection_projection import selected_hotel_metadata_in_connection
from ..repositories.ticket_evidence_repository import TicketEvidenceError, sanitize_ticket_url
from ..repositories.trip_repository import SCHEMA_VERSION, TripRepository
from ..services.readiness_policy import sanitize_url
from ..services.readiness_projection import expired_ticket_action_ids, project_run
from ..services.ticket_policy import ticket_expiry_state
from ..services.trip_public_projection import public_trip_plan


MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024


class MobileSnapshotReadError(RuntimeError):
    pass


class MobileSnapshotNotFound(MobileSnapshotReadError):
    pass


class MobileSnapshotInvalid(MobileSnapshotReadError):
    pass


class MobileSnapshotTooLarge(MobileSnapshotReadError):
    pass


def _uuid_text(value: str) -> str | None:
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError):
        return None


def _canonical_payload_json(payload: MobileSnapshotPayload) -> str:
    return json.dumps(
        payload.model_dump(mode="json"),
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _section_state(status: str, *, is_current: bool, review_required_is_partial: bool = False) -> str:
    if review_required_is_partial and status == "review_required":
        status = "partial"
    if status in {"failed", "cancelled"}:
        return "failed"
    if status in {"queued", "running"}:
        return "pending" if is_current else "stale"
    if status == "stale" or not is_current:
        return "stale"
    if status in {"ready", "partial"}:
        return status
    return "failed"


def _safe_readiness_url(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return sanitize_url(value)
    except (TypeError, ValueError):
        return None


def _safe_ticket_url(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return sanitize_ticket_url(value)
    except (TicketEvidenceError, TypeError, ValueError):
        return None


class MobileSnapshotReader:
    """Read listing and a full snapshot using one SQLite read snapshot each."""

    def __init__(self, database: Database) -> None:
        self.database = database

    def list_trips(self, *, server_id: str, offset: int, limit: int) -> MobileTripList:
        if offset < 0 or not 1 <= limit <= 100:
            raise ValueError("invalid mobile trip pagination")
        try:
            with closing(self.database.connect()) as connection:
                connection.execute("BEGIN DEFERRED")
                total = connection.execute(
                    """SELECT COUNT(*) FROM trips t
                       JOIN trip_versions v ON v.id=t.current_version_id AND v.trip_id=t.id"""
                ).fetchone()[0]
                rows = connection.execute(
                    """SELECT t.id AS trip_id,v.id AS trip_version_id,v.version_no,
                              v.plan_hash,v.city,v.start_date,v.end_date,t.updated_at
                         FROM trips t
                         JOIN trip_versions v ON v.id=t.current_version_id AND v.trip_id=t.id
                        ORDER BY t.updated_at DESC,t.id ASC
                        LIMIT ? OFFSET ?""",
                    (limit, offset),
                ).fetchall()
                items = [MobileTripItem.model_validate(dict(row)) for row in rows]
                result = MobileTripList(
                    server_id=server_id,
                    items=items,
                    total=total,
                    offset=offset,
                    limit=limit,
                )
                connection.rollback()
                return result
        except (ValueError, ValidationError):
            raise MobileSnapshotInvalid("mobile trip list is invalid") from None
        except sqlite3.Error:
            raise MobileSnapshotInvalid("mobile trip list could not be read") from None
        except Exception:
            raise MobileSnapshotInvalid("mobile trip list is invalid") from None

    def snapshot(
        self,
        *,
        server_id: str,
        trip_id: str,
        version_id: str,
        readiness_enabled: bool,
        ticket_enabled: bool,
        exported_at: datetime | None = None,
    ) -> MobileSnapshotWire:
        normalized_trip_id = _uuid_text(trip_id)
        normalized_version_id = _uuid_text(version_id)
        if normalized_trip_id is None or normalized_version_id is None:
            raise MobileSnapshotNotFound("mobile snapshot not found")
        snapshot_captured_at = exported_at or datetime.now(timezone.utc)
        if snapshot_captured_at.tzinfo is None or snapshot_captured_at.utcoffset() is None:
            snapshot_captured_at = snapshot_captured_at.replace(tzinfo=timezone.utc)
        snapshot_captured_at = snapshot_captured_at.astimezone(timezone.utc)

        try:
            with closing(self.database.connect()) as connection:
                connection.execute("BEGIN DEFERRED")
                row = connection.execute(
                    """SELECT v.*,t.current_version_id
                         FROM trip_versions v
                         JOIN trips t ON t.id=v.trip_id
                        WHERE v.trip_id=? AND v.id=?""",
                    (normalized_trip_id, normalized_version_id),
                ).fetchone()
                if row is None:
                    raise MobileSnapshotNotFound("mobile snapshot not found")

                plan_json = row["plan_json"]
                if not isinstance(plan_json, str):
                    raise MobileSnapshotInvalid("mobile snapshot plan is invalid")
                actual_plan_hash = hashlib.sha256(plan_json.encode("utf-8")).hexdigest()
                if actual_plan_hash != row["plan_hash"]:
                    raise MobileSnapshotInvalid("mobile snapshot plan hash is invalid")
                if row["plan_schema_version"] != SCHEMA_VERSION:
                    raise MobileSnapshotInvalid("mobile snapshot plan schema is unsupported")

                snapshot = TripRepository._snapshot_from_row(normalized_trip_id, row)
                public_plan = public_trip_plan(snapshot.plan)
                hotel_selection_data = selected_hotel_metadata_in_connection(connection, snapshot)
                hotel_selection = (
                    MobileHotelSelection.model_validate(hotel_selection_data)
                    if hotel_selection_data is not None
                    else None
                )
                readiness = self._readiness_section(
                    connection,
                    trip_id=normalized_trip_id,
                    version_id=normalized_version_id,
                    plan_hash=snapshot.plan_hash,
                    current_version_id=row["current_version_id"],
                    enabled=readiness_enabled,
                    now=snapshot_captured_at,
                )
                tickets = self._ticket_section(
                    connection,
                    trip_id=normalized_trip_id,
                    version_id=normalized_version_id,
                    plan_hash=snapshot.plan_hash,
                    current_version_id=row["current_version_id"],
                    enabled=ticket_enabled,
                    now=snapshot_captured_at,
                )
                payload = MobileSnapshotPayload.model_validate(
                    {
                        "schema_version": 1,
                        "server_id": server_id,
                        "trip_id": normalized_trip_id,
                        "trip_version_id": snapshot.version_id,
                        "version_no": snapshot.version_no,
                        "plan_hash": snapshot.plan_hash,
                        "trip_created_at": snapshot.created_at,
                        "exported_at": snapshot_captured_at,
                        "plan": public_plan,
                        "hotel_selection": hotel_selection,
                        "readiness": readiness,
                        "tickets": tickets,
                    }
                )
                payload_json = _canonical_payload_json(payload)
                payload_bytes = payload_json.encode("utf-8")
                if len(payload_bytes) > MAX_SNAPSHOT_BYTES:
                    raise MobileSnapshotTooLarge("mobile snapshot exceeds the export limit")
                wire = MobileSnapshotWire(
                    schema_version=1,
                    payload_json=payload_json,
                    payload_sha256=hashlib.sha256(payload_bytes).hexdigest(),
                )
                connection.rollback()
                return wire
        except (MobileSnapshotNotFound, MobileSnapshotInvalid, MobileSnapshotTooLarge):
            raise
        except (ValidationError, json.JSONDecodeError, TypeError, ValueError, OverflowError):
            raise MobileSnapshotInvalid("mobile snapshot is invalid") from None
        except sqlite3.Error:
            raise MobileSnapshotInvalid("mobile snapshot could not be read") from None
        except Exception:
            raise MobileSnapshotInvalid("mobile snapshot is invalid") from None

    @staticmethod
    def _readiness_section(
        connection,
        *,
        trip_id: str,
        version_id: str,
        plan_hash: str,
        current_version_id: str,
        enabled: bool,
        now: datetime,
    ) -> MobileReadinessSection:
        if not enabled:
            return MobileReadinessSection(
                state="disabled", run_id=None, trip_version_id=None,
                plan_hash=None, captured_at=None, items=[],
            )
        run = connection.execute(
            """SELECT r.*
                 FROM readiness_runs r
                 JOIN trip_versions v
                   ON v.id=r.trip_version_id AND v.trip_id=r.trip_id AND v.plan_hash=r.plan_hash
                WHERE r.trip_id=? AND r.trip_version_id=? AND r.plan_hash=?
                ORDER BY r.created_at DESC,r.id DESC LIMIT 1""",
            (trip_id, version_id, plan_hash),
        ).fetchone()
        if run is None:
            return MobileReadinessSection(
                state="absent", run_id=None, trip_version_id=None,
                plan_hash=None, captured_at=None, items=[],
            )

        current = current_version_id == version_id
        state = _section_state(run["status"], is_current=current)
        items: list[MobileReadinessItem] = []
        if run["status"] in {"ready", "partial", "stale"}:
            raw_actions = [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM readiness_actions WHERE readiness_run_id=? ORDER BY created_at,id",
                    (run["id"],),
                )
            ]
            for action in raw_actions:
                action["materials"] = json.loads(action.pop("materials_json"))
            events = [
                dict(row)
                for row in connection.execute(
                    """SELECT action_id,event_type,created_at
                         FROM readiness_action_events
                        WHERE action_id IN (SELECT id FROM readiness_actions WHERE readiness_run_id=?)
                        ORDER BY created_at,id""",
                    (run["id"],),
                )
            ]
            overrides = [
                dict(row)
                for row in connection.execute(
                    """SELECT action_id,patch_json,created_at
                         FROM readiness_action_overrides
                        WHERE action_id IN (SELECT id FROM readiness_actions WHERE readiness_run_id=?)
                        ORDER BY created_at,id""",
                    (run["id"],),
                )
            ]
            evidence_by_action: dict[str, list[MobileReadinessEvidence]] = {}
            expiry_evidence_by_action: dict[str, list[dict]] = {}
            for evidence in connection.execute(
                """SELECT action_id,title,excerpt,authority,captured_at,valid_until
                     FROM readiness_action_evidence
                    WHERE action_id IN (SELECT id FROM readiness_actions WHERE readiness_run_id=?)
                    ORDER BY created_at,id""",
                (run["id"],),
            ):
                expiry_evidence_by_action.setdefault(evidence["action_id"], []).append(
                    {"authority": evidence["authority"], "valid_until": evidence["valid_until"]}
                )
                evidence_by_action.setdefault(evidence["action_id"], []).append(
                    MobileReadinessEvidence.model_validate(
                        {
                            "title": evidence["title"],
                            "excerpt": evidence["excerpt"],
                            "authority": evidence["authority"],
                            "captured_at": evidence["captured_at"],
                            "valid_until": evidence["valid_until"],
                        }
                    )
                )
            projected = project_run(
                dict(run),
                raw_actions,
                events,
                overrides,
                current_version_id=current_version_id,
                expired_action_ids=expired_ticket_action_ids(raw_actions, expiry_evidence_by_action, now=now),
                now=now,
            )
            for action in projected["actions"]:
                items.append(
                    MobileReadinessItem.model_validate(
                        {
                            "id": action["id"],
                            "title": action["title"],
                            "description": action["description"],
                            "target_label": action["target_label"],
                            "domain": action["domain"],
                            "action_type": action["action_type"],
                            "severity": action["severity"],
                            "progress": action["progress"],
                            "official_open_at": action["official_open_at"],
                            "official_deadline": action["official_deadline"],
                            "suggested_check_at": action["suggested_check_at"],
                            "deadline_kind": action["deadline_kind"],
                            "trusted_url": _safe_readiness_url(action.get("trusted_url")),
                            "materials": action["materials"],
                            "user_note": action["user_note"],
                            "user_due_at": action["user_due_at"],
                            "evidence": evidence_by_action.get(action["id"], []),
                        }
                    )
                )

        return MobileReadinessSection(
            state=state,
            run_id=run["id"],
            trip_version_id=run["trip_version_id"],
            plan_hash=run["plan_hash"],
            captured_at=run["finished_at"],
            items=items,
        )

    @staticmethod
    def _ticket_section(
        connection,
        *,
        trip_id: str,
        version_id: str,
        plan_hash: str,
        current_version_id: str,
        enabled: bool,
        now: datetime,
    ) -> MobileTicketSection:
        if not enabled:
            return MobileTicketSection(
                state="disabled", run_id=None, trip_version_id=None,
                plan_hash=None, captured_at=None, items=[],
            )
        run = connection.execute(
            """SELECT r.*
                 FROM ticket_runs r
                 JOIN trip_versions v
                   ON v.id=r.trip_version_id AND v.trip_id=r.trip_id AND v.plan_hash=r.plan_hash
                WHERE r.trip_id=? AND r.trip_version_id=? AND r.plan_hash=?
                ORDER BY r.created_at DESC,r.id DESC LIMIT 1""",
            (trip_id, version_id, plan_hash),
        ).fetchone()
        if run is None:
            return MobileTicketSection(
                state="absent", run_id=None, trip_version_id=None,
                plan_hash=None, captured_at=None, items=[],
            )

        current = current_version_id == version_id
        state = _section_state(
            run["status"], is_current=current, review_required_is_partial=True
        )
        items: list[MobileTicketItem] = []
        if run["status"] in {"ready", "partial", "review_required", "stale"}:
            item_rows = connection.execute(
                """SELECT i.*
                     FROM ticket_items i
                    WHERE i.run_id=?
                      AND i.item_version=(
                          SELECT MAX(latest.item_version) FROM ticket_items latest
                           WHERE latest.run_id=i.run_id AND latest.target_pointer=i.target_pointer
                      )
                    ORDER BY i.target_pointer,i.id""",
                (run["id"],),
            ).fetchall()
            item_ids = {row["id"] for row in item_rows}
            evidence_by_item: dict[str, list[MobileTicketEvidence]] = {}
            expiry_evidence_by_item: dict[str, list[dict]] = {}
            if item_ids:
                evidence_rows = connection.execute(
                    """SELECT e.item_id,e.title,e.excerpt,e.authority,e.source_url,
                              e.captured_at,e.valid_until,e.is_stale
                         FROM ticket_evidence e
                         JOIN ticket_items i ON i.id=e.item_id
                        WHERE i.run_id=?
                          AND i.item_version=(
                              SELECT MAX(latest.item_version) FROM ticket_items latest
                               WHERE latest.run_id=i.run_id AND latest.target_pointer=i.target_pointer
                          )
                        ORDER BY i.target_pointer,e.captured_at,e.id""",
                    (run["id"],),
                ).fetchall()
                for evidence in evidence_rows:
                    expiry_evidence_by_item.setdefault(evidence["item_id"], []).append(
                        {
                            "authority": evidence["authority"],
                            "valid_until": evidence["valid_until"],
                            "is_stale": bool(evidence["is_stale"]),
                        }
                    )
                    evidence_by_item.setdefault(evidence["item_id"], []).append(
                        MobileTicketEvidence.model_validate(
                            {
                                "title": evidence["title"],
                                "excerpt": evidence["excerpt"],
                                "authority": evidence["authority"],
                                "source_url": _safe_ticket_url(evidence["source_url"]),
                                "captured_at": evidence["captured_at"],
                                "valid_until": evidence["valid_until"],
                                "is_stale": bool(evidence["is_stale"]),
                            }
                        )
                    )
            for item_row in item_rows:
                item = dict(item_row)
                expired = ticket_expiry_state(
                    item.get("valid_until"),
                    expiry_evidence_by_item.get(item["id"], []),
                    now=now,
                ) == "expired"
                release_rule = json.loads(item["release_rule_json"])
                requirement = item["requirement"]
                real_name_status = item["real_name_status"]
                official_open_at = item["official_open_at"]
                official_deadline = item["official_deadline"]
                suggested_check_at = item["suggested_check_at"]
                official_url = _safe_ticket_url(item["official_url"])
                materials = json.loads(item["materials_json"])
                ticket_price_text = item["ticket_price_text"]
                rule_text = item["rule_text"]
                status = item["status"]
                if expired:
                    requirement = "unknown"
                    real_name_status = "unknown"
                    release_rule = {"kind": "unknown", "timezone": "Asia/Shanghai"}
                    official_open_at = None
                    official_deadline = None
                    suggested_check_at = now.astimezone(timezone.utc).isoformat()
                    official_url = None
                    materials = []
                    ticket_price_text = None
                    rule_text = None
                    status = "unknown"
                items.append(
                    MobileTicketItem.model_validate(
                        {
                            "id": item["id"],
                            "target_label": item["target_label"],
                            "visit_date": item["visit_date"],
                            "requirement": requirement,
                            "real_name_status": real_name_status,
                            "release_rule": release_rule,
                            "official_open_at": official_open_at,
                            "official_deadline": official_deadline,
                            "suggested_check_at": suggested_check_at,
                            "official_url": official_url,
                            "materials": materials,
                            "ticket_price_text": ticket_price_text,
                            "rule_text": rule_text,
                            "status": status,
                            "checked_at": item["checked_at"],
                            "valid_until": item["valid_until"],
                            "evidence": evidence_by_item.get(item["id"], []),
                        }
                    )
                )

        return MobileTicketSection(
            state=state,
            run_id=run["id"],
            trip_version_id=run["trip_version_id"],
            plan_hash=run["plan_hash"],
            captured_at=run["finished_at"],
            items=items,
        )
