"""Link confirmed shortlist candidates to the existing hotel import/snapshot flow."""

from datetime import datetime
import json
import re
import uuid

from ..repositories.hotel_import_repository import HotelImportRepository
from ..repositories.hotel_shortlist_repository import HotelShortlistRepository
from ..storage.image_storage import ImageUpload


class HotelDetailError(ValueError):
    def __init__(self, code: str, message: str) -> None: super().__init__(message); self.code=code


class HotelDetailService:
    def __init__(self, imports: HotelImportRepository, shortlists: HotelShortlistRepository) -> None:
        self.imports=imports; self.shortlists=shortlists; self.database=imports.database

    def create_images(self, shortlist_id: str, candidate_id: str, uploads: list[ImageUpload], *, source_platform: str, captured_at: datetime):
        if len(uploads)>3: raise HotelDetailError("hotel_detail_image_count_exceeded","详情最多上传三张图片")
        return self._create(shortlist_id,candidate_id,source_platform,captured_at,uploads=uploads,text=None)

    def create_text(self, shortlist_id: str, candidate_id: str, text: str, *, source_platform: str, captured_at: datetime):
        return self._create(shortlist_id,candidate_id,source_platform,captured_at,uploads=None,text=text)

    def _create(self, shortlist_id, candidate_id, source_platform, captured_at, *, uploads, text):
        detail=self.shortlists.version_detail(shortlist_id)
        if not detail["confirmed"]: raise HotelDetailError("hotel_shortlist_conflict","短名单尚未确认")
        entry=next((row for row in detail["entries"] if row["candidate_id"]==candidate_id),None)
        if entry is None: raise HotelDetailError("hotel_detail_candidate_mismatch","候选不属于当前短名单")
        with self.database.connect() as connection:
            batch=connection.execute("SELECT session_id,query_context_hash,source_platform FROM hotel_list_batches WHERE id=?",(detail["batch_id"],)).fetchone()
        if source_platform != batch["source_platform"]:
            raise HotelDetailError("hotel_detail_context_mismatch","详情平台与列表批次不一致")
        created=(self.imports.create_images(batch["session_id"],uploads,purpose="main",source_platform=source_platform,captured_at=captured_at) if uploads is not None else self.imports.create_text(batch["session_id"],text,purpose="main",source_platform=source_platform,captured_at=captured_at))
        with self.database.transaction() as connection:
            existing=connection.execute("SELECT candidate_id FROM hotel_detail_links WHERE import_id=?",(created.import_id,)).fetchone()
            if existing and existing["candidate_id"] != candidate_id: raise HotelDetailError("hotel_detail_candidate_mismatch","导入已关联其他候选")
            connection.execute("INSERT OR IGNORE INTO hotel_detail_links(id,import_id,batch_id,shortlist_version_id,candidate_id,query_context_hash,created_at) VALUES(?,?,?,?,?,?,datetime('now'))",(str(uuid.uuid4()),created.import_id,detail["batch_id"],shortlist_id,candidate_id,batch["query_context_hash"]))
        return created

    def confirm(self, import_id: str, *, expected_artifact_id: str, offers: list[dict], idempotency_key_hash: str):
        with self.database.connect() as connection:
            link=connection.execute("""SELECT l.*,c.property_id,c.data_json FROM hotel_detail_links l JOIN hotel_list_candidates c ON c.id=l.candidate_id WHERE l.import_id=?""",(import_id,)).fetchone()
            artifact=connection.execute("SELECT content_text FROM hotel_import_artifacts WHERE id=? AND import_id=? AND kind='extraction_json'",(expected_artifact_id,import_id)).fetchone()
        if link is None: raise HotelDetailError("hotel_detail_context_mismatch","导入未关联短名单")
        if artifact is None: raise HotelDetailError("hotel_detail_incomplete","详情抽取结果不存在")
        drafts=json.loads(artifact["content_text"])["offers"]
        candidate_name=json.loads(link["data_json"])["hotel_name"]
        included=0
        for offer in offers:
            if not offer.get("include") or offer.get("availability") != "available": continue
            included += 1; index=offer.get("draft_index")
            if not isinstance(index,int) or not 0<=index<len(drafts): raise HotelDetailError("hotel_detail_incomplete","详情行非法")
            draft=drafts[index]; room=offer.get("room_name")
            if not room or draft.get("room_name") != room or "room_name" not in draft.get("evidence_spans",{}):
                raise HotelDetailError("hotel_detail_incomplete","详情缺少具体房型及证据")
            if re.sub(r"\W","",offer.get("hotel_name","")).casefold()!=re.sub(r"\W","",candidate_name).casefold():
                raise HotelDetailError("hotel_detail_candidate_mismatch","详情酒店与短名单候选不一致")
            if not offer.get("displayed_price_minor") or not offer.get("price_scope") or "tax_status" not in offer:
                raise HotelDetailError("hotel_detail_incomplete","详情报价字段不完整")
        if included==0: raise HotelDetailError("hotel_detail_incomplete","没有可订详情报价")
        result=self.imports.confirm(import_id,expected_artifact_id=expected_artifact_id,offers=offers,idempotency_key_hash=idempotency_key_hash,property_override_id=link["property_id"],expected_property_id=link["property_id"])
        return result
