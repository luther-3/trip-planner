"""Confirmation, replacement, adoption, and active-batch version protection."""

from datetime import datetime, timezone
from hashlib import sha256
import json
import uuid

from ..models.hotel_lists import HotelShortlistKind, HotelShortlistReason, HotelShortlistSlot
from ..repositories.hotel_shortlist_repository import HotelShortlistRepository
from .hotel_list_shortlist import ShortlistEntry


class HotelShortlistConflict(ValueError):
    def __init__(self, code: str, message: str) -> None: super().__init__(message); self.code=code


class HotelShortlistService:
    def __init__(self, repository: HotelShortlistRepository) -> None: self.repository=repository; self.database=repository.database

    def confirm(self, shortlist_id: str, *, expected_digest: str, idempotency_key: str) -> str:
        detail=self.repository.version_detail(shortlist_id)
        if detail["candidate_digest"] != expected_digest:
            raise HotelShortlistConflict("hotel_shortlist_conflict","短名单已变化")
        request_hash=sha256(f"{shortlist_id}:{expected_digest}".encode()).hexdigest(); key_hash=sha256(idempotency_key.encode()).hexdigest(); now=datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            existing=connection.execute("SELECT id,request_hash,idempotency_key_hash,selected_candidate_id FROM hotel_shortlist_confirmations WHERE shortlist_version_id=?",(shortlist_id,)).fetchone()
            if existing:
                # A thin final-selection confirmation is also a durable
                # shortlist confirmation.  Preserve the old endpoint's
                # idempotent no-op behavior without overwriting final fields.
                if existing["selected_candidate_id"] is not None:
                    return existing["id"]
                if existing["request_hash"] != request_hash or existing["idempotency_key_hash"] != key_hash:
                    raise HotelShortlistConflict("hotel_shortlist_conflict","短名单已用不同请求确认")
                return existing["id"]
            for entry in detail["entries"]:
                if connection.execute("SELECT 1 FROM hotel_properties WHERE id=? AND resolution_status='resolved'",(entry["property_id"],)).fetchone() is None:
                    raise HotelShortlistConflict("hotel_list_candidate_not_resolved","短名单物业未确认")
            confirmation_id=str(uuid.uuid4())
            connection.execute("INSERT INTO hotel_shortlist_confirmations(id,shortlist_version_id,idempotency_key_hash,request_hash,actor,created_at) VALUES(?,?,?,?, 'local_user',?)",(confirmation_id,shortlist_id,key_hash,request_hash,now))
            connection.execute("UPDATE hotel_list_batches SET status='confirmed',updated_at=? WHERE id=?",(now,detail["batch_id"]))
        return confirmation_id

    def replace(self, shortlist_id: str, *, replaced_entry_id: str, candidate_id: str, expected_digest: str, allow_protected: bool=False) -> str:
        detail=self.repository.version_detail(shortlist_id)
        if detail["candidate_digest"] != expected_digest: raise HotelShortlistConflict("hotel_shortlist_conflict","短名单已变化")
        old=next((row for row in detail["entries"] if row["id"]==replaced_entry_id),None)
        if old is None: raise HotelShortlistConflict("hotel_shortlist_conflict","被替换项不存在")
        with self.database.connect() as connection:
            candidate=connection.execute("SELECT * FROM hotel_list_candidates WHERE id=? AND batch_id=? AND resolution_status='resolved' AND status='usable'",(candidate_id,detail["batch_id"])).fetchone()
            protected=connection.execute("SELECT 1 FROM hotel_detail_links WHERE shortlist_version_id=? AND candidate_id=?",(shortlist_id,old["candidate_id"])).fetchone() is not None
        if candidate is None: raise HotelShortlistConflict("hotel_list_candidate_not_resolved","替换候选物业未确认")
        if protected and not allow_protected: raise HotelShortlistConflict("hotel_shortlist_protected_detail","该候选已有详情，需二次确认")
        entries=[]
        for row in detail["entries"]:
            if row["id"]==replaced_entry_id:
                entries.append(ShortlistEntry(candidate_id,candidate["property_id"],HotelShortlistSlot(row["slot"]),HotelShortlistReason.USER_OVERRIDE,json.loads(row["metrics_json"])))
            else:
                entries.append(ShortlistEntry(row["candidate_id"],row["property_id"],HotelShortlistSlot(row["slot"]),HotelShortlistReason(json.loads(row["reason_codes_json"])[0]),json.loads(row["metrics_json"])))
        return self.repository.create_version(detail["batch_id"],tuple(entries),kind=HotelShortlistKind.USER_OVERRIDE.value,partial_acknowledged=bool(detail["partial_acknowledged"]),config={"user_override":True},supersedes_id=shortlist_id,replaced_entry_ids={candidate_id:replaced_entry_id})

    def adopt(self, shortlist_id: str, *, expected_digest: str, idempotency_key: str) -> str:
        detail=self.repository.version_detail(shortlist_id)
        if detail["kind"] != HotelShortlistKind.PROPOSAL.value:
            raise HotelShortlistConflict("hotel_shortlist_conflict","只有建议版本可以采纳")
        return self.confirm(shortlist_id,expected_digest=expected_digest,idempotency_key=idempotency_key)

    def activate_batch(self, batch_id: str, *, expected_version: int) -> None:
        now=datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            batch=connection.execute("SELECT session_id FROM hotel_list_batches WHERE id=?",(batch_id,)).fetchone()
            if batch is None: raise KeyError("hotel list batch not found")
            active=connection.execute("SELECT batch_id,expected_version FROM hotel_active_list_batches WHERE session_id=?",(batch["session_id"],)).fetchone()
            if active and active["expected_version"] != expected_version:
                raise HotelShortlistConflict("hotel_shortlist_conflict","活动批次版本冲突")
            if active and active["batch_id"] != batch_id:
                connection.execute("UPDATE hotel_list_batches SET status='archived',updated_at=? WHERE id=?",(now,active["batch_id"]))
            connection.execute("INSERT INTO hotel_active_list_batches(session_id,batch_id,expected_version,updated_at) VALUES(?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET batch_id=excluded.batch_id,expected_version=hotel_active_list_batches.expected_version+1,updated_at=excluded.updated_at",(batch["session_id"],batch_id,1,now))
