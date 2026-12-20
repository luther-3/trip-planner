"""Transactional hotel import, artifact, and confirmation persistence."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import uuid

from ..db import Database
from ..models.hotels import HotelArtifactKind, HotelSearchContext, PriceScope
from ..models.jobs import JobTargetKind, JobType
from ..repositories.job_repository import JobRepository
from ..storage.hotel_storage import HotelStorage
from ..storage.image_storage import ImageUpload


class HotelImportError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class CreatedHotelImport:
    import_id: str
    status: str
    reused: bool


@dataclass(frozen=True)
class HotelConfirmationResult:
    snapshot_ids: list[str]
    review_required: list[int]
    excluded: list[int]
    budget_exceeded: list[int]
    confirmation_hash: str
    reused: bool = False


class HotelImportRepository:
    def __init__(
        self,
        database: Database,
        storage: HotelStorage,
        *,
        job_max_attempts: int = 2,
        snapshot_ttl_hours: int = 24,
        max_offers: int = 40,
    ) -> None:
        self.database = database
        self.storage = storage
        self.jobs = JobRepository(database)
        self.job_max_attempts = job_max_attempts
        self.snapshot_ttl_hours = snapshot_ttl_hours
        self.max_offers = max_offers

    def create_text(
        self,
        session_id: str,
        text: str,
        *,
        purpose: str,
        source_platform: str,
        captured_at: datetime,
        source_url: str | None = None,
    ) -> CreatedHotelImport:
        if not text.strip():
            raise HotelImportError("hotel_import_empty", "酒店导入文字不能为空")
        content_hash = sha256(text.encode("utf-8")).hexdigest()
        return self._create_import(
            session_id,
            purpose=purpose,
            input_type="text",
            source_platform=source_platform,
            source_url=source_url,
            captured_at=captured_at,
            content_hash=content_hash,
            original_text=text,
            images=None,
        )

    def create_images(
        self,
        session_id: str,
        uploads: list[ImageUpload],
        *,
        purpose: str,
        source_platform: str,
        captured_at: datetime,
        source_url: str | None = None,
    ) -> CreatedHotelImport:
        images = self.storage.validate_uploads(uploads)
        content_hash = sha256(
            "".join(image.sha256 for image in images).encode("ascii")
        ).hexdigest()
        return self._create_import(
            session_id,
            purpose=purpose,
            input_type="images",
            source_platform=source_platform,
            source_url=source_url,
            captured_at=captured_at,
            content_hash=content_hash,
            original_text=None,
            images=images,
        )

    def _create_import(
        self,
        session_id: str,
        *,
        purpose: str,
        input_type: str,
        source_platform: str,
        source_url: str | None,
        captured_at: datetime,
        content_hash: str,
        original_text: str | None,
        images,
    ) -> CreatedHotelImport:
        if purpose not in {"main", "departure"} or not source_platform.strip():
            raise HotelImportError("hotel_import_invalid", "酒店导入元数据非法")
        if captured_at.tzinfo is None or captured_at.utcoffset() is None:
            raise HotelImportError("hotel_import_invalid", "采集时间必须包含时区")
        import_id = str(uuid.uuid4())
        now = datetime.now(timezone.utc).isoformat()
        staged: list[tuple[Path, Path, str]] = []
        try:
            with self.database.transaction() as connection:
                session = connection.execute(
                    "SELECT 1 FROM hotel_search_sessions WHERE id=?", (session_id,)
                ).fetchone()
                if session is None:
                    raise HotelImportError("hotel_session_not_found", "酒店搜索会话不存在")
                existing = connection.execute(
                    "SELECT id,status FROM hotel_imports WHERE session_id=? AND source_platform=? "
                    "AND content_hash=? AND deleted_at IS NULL",
                    (session_id, source_platform, content_hash),
                ).fetchone()
                if existing:
                    return CreatedHotelImport(existing["id"], existing["status"], True)
                if images is not None:
                    current_bytes = connection.execute(
                        "SELECT COALESCE(SUM(byte_size),0) FROM hotel_import_assets"
                    ).fetchone()[0]
                    self.storage.ensure_quota(
                        current_bytes, sum(image.byte_size for image in images)
                    )
                    staged = self.storage.stage(import_id, images)
                connection.execute(
                    "INSERT INTO hotel_imports(id,session_id,purpose,input_type,source_platform,source_url,status,original_text,content_hash,captured_at,created_at,updated_at) "
                    "VALUES (?,?,?,?,?,?,'received',?,?,?,?,?)",
                    (
                        import_id,
                        session_id,
                        purpose,
                        input_type,
                        source_platform,
                        source_url,
                        original_text,
                        content_hash,
                        captured_at.astimezone(timezone.utc).isoformat(),
                        now,
                        now,
                    ),
                )
                if images is not None:
                    for sequence_no, (image, (_, _, relative_path)) in enumerate(
                        zip(images, staged)
                    ):
                        connection.execute(
                            "INSERT INTO hotel_import_assets(id,import_id,sequence_no,kind,relative_path,sha256,mime_type,byte_size,pixel_width,pixel_height,created_at) "
                            "VALUES (?,?,?,'image',?,?,?,?,?,?,?)",
                            (
                                str(uuid.uuid4()), import_id, sequence_no, relative_path,
                                image.sha256, image.mime_type, image.byte_size,
                                image.pixel_width, image.pixel_height, now,
                            ),
                        )
                job_type = JobType.HOTEL_OCR if images is not None else JobType.HOTEL_EXTRACT
                self.jobs.enqueue_in_connection(
                    connection,
                    JobTargetKind.HOTEL_IMPORT,
                    import_id,
                    job_type,
                    max_attempts=self.job_max_attempts,
                )
                if staged:
                    self.storage.finalize(staged)
            return CreatedHotelImport(import_id, "received", False)
        except Exception:
            self.storage.cleanup(staged)
            raise

    def source_text(self, import_id: str) -> str:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT input_type,original_text FROM hotel_imports WHERE id=? AND deleted_at IS NULL",
                (import_id,),
            ).fetchone()
            if row is None:
                raise HotelImportError("hotel_import_not_found", "酒店导入不存在")
            if row["input_type"] == "text":
                return row["original_text"]
            artifact = connection.execute(
                "SELECT content_text FROM hotel_import_artifacts WHERE import_id=? AND kind='ocr_text' ORDER BY version DESC LIMIT 1",
                (import_id,),
            ).fetchone()
            if artifact is None:
                raise HotelImportError("hotel_import_not_ready", "酒店截图尚未完成 OCR")
            return artifact["content_text"]

    def append_artifact(
        self,
        import_id: str,
        *,
        kind: HotelArtifactKind,
        content_text: str,
        provider: str,
        model_id: str,
        prompt_version: str,
        source_hash: str,
    ) -> str:
        artifact_id = str(uuid.uuid4())
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT COALESCE(MAX(version),0) FROM hotel_import_artifacts WHERE import_id=? AND kind=?",
                (import_id, kind.value),
            ).fetchone()
            version = row[0] + 1
            connection.execute(
                "INSERT INTO hotel_import_artifacts(id,import_id,kind,version,content_text,provider,model_id,prompt_version,source_hash,created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    artifact_id, import_id, kind.value, version, content_text, provider,
                    model_id, prompt_version, source_hash, now,
                ),
            )
            if kind == HotelArtifactKind.EXTRACTION_JSON:
                connection.execute(
                    "UPDATE hotel_imports SET status='review_required',failure_code=NULL,failure_message=NULL,updated_at=? WHERE id=? AND status!='recycled'",
                    (now, import_id),
                )
        return artifact_id

    def mark_processing(self, import_id: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            result = connection.execute(
                "UPDATE hotel_imports SET status='processing',failure_code=NULL,failure_message=NULL,updated_at=? "
                "WHERE id=? AND status NOT IN ('confirmed','recycled')",
                (now, import_id),
            )
        if result.rowcount != 1:
            raise HotelImportError("hotel_import_not_ready", "酒店导入无法进入处理状态")

    def mark_failed(self, import_id: str, code: str, message: str) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                "UPDATE hotel_imports SET status='failed',failure_code=?,failure_message=?,updated_at=? WHERE id=? AND status!='recycled'",
                (code, message[:500], datetime.now(timezone.utc).isoformat(), import_id),
            )

    def load_assets(self, import_id: str) -> list[tuple[str, int, bytes, str, str]]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT id,sequence_no,relative_path,mime_type,sha256 FROM hotel_import_assets WHERE import_id=? ORDER BY sequence_no",
                (import_id,),
            ).fetchall()
        result = []
        for row in rows:
            path = (self.storage.root / row["relative_path"]).resolve()
            if not path.is_relative_to(self.storage.root) or not path.is_file():
                raise HotelImportError("hotel_asset_missing", "酒店导入图片缺失或路径非法")
            result.append(
                (row["id"], row["sequence_no"], path.read_bytes(), row["mime_type"], row["sha256"])
            )
        return result

    def get_detail(self, import_id: str) -> dict | None:
        with self.database.connect() as connection:
            imported = connection.execute(
                "SELECT i.*,s.context_json FROM hotel_imports i JOIN hotel_search_sessions s ON s.id=i.session_id WHERE i.id=?",
                (import_id,),
            ).fetchone()
            if imported is None:
                return None
            assets = [dict(row) for row in connection.execute(
                "SELECT id,sequence_no,mime_type,byte_size,pixel_width,pixel_height,created_at FROM hotel_import_assets WHERE import_id=? ORDER BY sequence_no",
                (import_id,),
            )]
            artifact = connection.execute(
                "SELECT id,kind,version,content_text,provider,model_id,prompt_version,created_at FROM hotel_import_artifacts WHERE import_id=? AND kind='extraction_json' ORDER BY version DESC LIMIT 1",
                (import_id,),
            ).fetchone()
        result = dict(imported)
        result["context"] = json.loads(result.pop("context_json"))
        result["assets"] = assets
        result["extraction_artifact_id"] = artifact["id"] if artifact else None
        result["draft_rows"] = json.loads(artifact["content_text"])["offers"] if artifact else []
        return result

    def asset_path(self, import_id: str, asset_id: str) -> tuple[Path, str] | None:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT relative_path,mime_type FROM hotel_import_assets WHERE id=? AND import_id=?",
                (asset_id, import_id),
            ).fetchone()
        if row is None:
            return None
        path = (self.storage.root / row["relative_path"]).resolve()
        if not path.is_relative_to(self.storage.root) or not path.is_file():
            return None
        return path, row["mime_type"]

    def recycle(self, import_id: str, *, recycle_days: int) -> str | None:
        now = datetime.now(timezone.utc)
        purge_after = now + timedelta(days=recycle_days)
        with self.database.transaction() as connection:
            result = connection.execute(
                "UPDATE hotel_imports SET status='recycled',deleted_at=?,purge_after=?,updated_at=? WHERE id=? AND status!='recycled'",
                (now.isoformat(), purge_after.isoformat(), now.isoformat(), import_id),
            )
        return purge_after.isoformat() if result.rowcount == 1 else None

    def restore(self, import_id: str) -> bool:
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            has_confirmation = connection.execute(
                "SELECT 1 FROM hotel_import_confirmations WHERE import_id=?", (import_id,)
            ).fetchone()
            has_artifact = connection.execute(
                "SELECT 1 FROM hotel_import_artifacts WHERE import_id=? AND kind='extraction_json'",
                (import_id,),
            ).fetchone()
            status = "confirmed" if has_confirmation else ("review_required" if has_artifact else "received")
            result = connection.execute(
                "UPDATE hotel_imports SET status=?,deleted_at=NULL,purge_after=NULL,updated_at=? WHERE id=? AND status='recycled'",
                (status, now, import_id),
            )
        return result.rowcount == 1

    def purge_expired(self, *, now: datetime | None = None) -> list[str]:
        current = now or datetime.now(timezone.utc)
        with self.database.transaction() as connection:
            rows = connection.execute(
                "SELECT id FROM hotel_imports WHERE status='recycled' AND purge_after<=?",
                (current.isoformat(),),
            ).fetchall()
            import_ids = [row["id"] for row in rows]
            connection.executemany(
                "DELETE FROM hotel_imports WHERE id=?", [(item_id,) for item_id in import_ids]
            )
        for item_id in import_ids:
            self.storage.cleanup_item(item_id)
        return import_ids

    def confirm(
        self,
        import_id: str,
        *,
        expected_artifact_id: str,
        offers: list[dict],
        idempotency_key_hash: str,
        property_override_id: str | None = None,
        expected_property_id: str | None = None,
    ) -> HotelConfirmationResult:
        if len(offers) > self.max_offers:
            raise HotelImportError("hotel_offer_limit_exceeded", "单批酒店数量超过限制")
        request_payload = {
            "expected_artifact_id": expected_artifact_id,
            "offers": offers,
        }
        request_hash = self._json_hash(request_payload)
        confirmation_hash = request_hash
        snapshot_ids: list[str] = []
        review_required: list[int] = []
        excluded: list[int] = []
        budget_exceeded: list[int] = []
        with self.database.transaction() as connection:
            imported = connection.execute(
                "SELECT i.*,s.context_json,s.context_hash FROM hotel_imports i JOIN hotel_search_sessions s ON s.id=i.session_id WHERE i.id=?",
                (import_id,),
            ).fetchone()
            if imported is None:
                raise HotelImportError("hotel_import_not_found", "酒店导入不存在")
            context = HotelSearchContext.model_validate_json(imported["context_json"])
            previous = connection.execute(
                "SELECT request_hash,snapshot_ids_json FROM hotel_import_confirmations WHERE import_id=? AND idempotency_key_hash=?",
                (import_id, idempotency_key_hash),
            ).fetchone()
            if previous:
                if previous["request_hash"] != request_hash:
                    raise HotelImportError(
                        "hotel_confirmation_conflict", "幂等键已用于不同的确认内容"
                    )
                return HotelConfirmationResult(
                    json.loads(previous["snapshot_ids_json"]),
                    self._review_indices(connection, import_id),
                    self._excluded_indices(offers),
                    self._budget_indices(offers, context),
                    confirmation_hash,
                    True,
                )
            if imported["status"] != "review_required":
                raise HotelImportError("hotel_import_not_ready", "酒店导入尚不可确认")
            latest = connection.execute(
                "SELECT * FROM hotel_import_artifacts WHERE import_id=? AND kind='extraction_json' ORDER BY version DESC LIMIT 1",
                (import_id,),
            ).fetchone()
            if latest is None or latest["id"] != expected_artifact_id:
                raise HotelImportError("hotel_artifact_conflict", "抽取草稿已变化，请刷新后确认")
            draft = json.loads(latest["content_text"])["offers"]
            seen_indices: set[int] = set()
            for offer in offers:
                draft_index = offer.get("draft_index")
                if not isinstance(draft_index, int) or draft_index in seen_indices or not 0 <= draft_index < len(draft):
                    raise HotelImportError("hotel_confirmation_invalid", "确认行索引非法或重复")
                seen_indices.add(draft_index)
                if not offer.get("include", False) or offer.get("availability") != "available":
                    excluded.append(draft_index)
                    continue
                mapped_property_id = self._resolved_property_id(
                    connection, imported["source_platform"], offer.get("source_offer_ref")
                )
                if property_override_id is not None:
                    if connection.execute("SELECT 1 FROM hotel_properties WHERE id=? AND resolution_status='resolved'",(property_override_id,)).fetchone() is None:
                        raise HotelImportError("hotel_detail_candidate_mismatch","短名单物业未确认")
                    if mapped_property_id is not None and mapped_property_id != property_override_id:
                        raise HotelImportError("hotel_detail_candidate_mismatch","详情来源映射与短名单物业冲突")
                    property_id = property_override_id
                else:
                    property_id = mapped_property_id
                if property_id is None:
                    self._create_property_review(
                        connection, import_id, draft_index, offer,
                        provider=imported["source_platform"],
                    )
                    review_required.append(draft_index)
                    continue
                if expected_property_id is not None and property_id != expected_property_id:
                    raise HotelImportError("hotel_detail_candidate_mismatch","详情物业与短名单候选不一致")
                normalized = self._normalized_total(offer, context)
                if normalized > context.max_total_price_minor:
                    budget_exceeded.append(draft_index)
                snapshot_id = str(uuid.uuid4())
                captured_at = datetime.fromisoformat(imported["captured_at"])
                expires_at = captured_at + timedelta(hours=self.snapshot_ttl_hours)
                connection.execute(
                    "INSERT INTO hotel_offer_snapshots(id,import_id,property_id,artifact_id,source_platform,source_offer_ref,context_hash,check_in_date,check_out_date,adults,children,rooms,currency,hotel_name,address,displayed_price_minor,price_scope,tax_status,normalized_total_price_minor,availability,room_name,rating_text,review_count,opening_text,brand_text,captured_at,expires_at,confirmed_by,confirmation_hash,created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        snapshot_id, import_id, property_id, expected_artifact_id,
                        imported["source_platform"], offer.get("source_offer_ref"),
                        imported["context_hash"], context.check_in_date.isoformat(),
                        context.check_out_date.isoformat(), context.adults, context.children,
                        context.rooms, context.currency, offer["hotel_name"], offer.get("address"),
                        offer["displayed_price_minor"], offer["price_scope"], offer["tax_status"],
                        normalized, "available", offer.get("room_name"),
                        draft[draft_index].get("rating_text"), draft[draft_index].get("review_count"),
                        draft[draft_index].get("opening_text"), draft[draft_index].get("brand_text"),
                        captured_at.isoformat(), expires_at.isoformat(), "local_user",
                        confirmation_hash, datetime.now(timezone.utc).isoformat(),
                    ),
                )
                snapshot_ids.append(snapshot_id)
            connection.execute(
                "INSERT INTO hotel_import_confirmations(id,import_id,artifact_id,idempotency_key_hash,request_hash,snapshot_ids_json,created_at) VALUES (?,?,?,?,?,?,?)",
                (
                    str(uuid.uuid4()), import_id, expected_artifact_id, idempotency_key_hash,
                    request_hash, json.dumps(snapshot_ids), datetime.now(timezone.utc).isoformat(),
                ),
            )
            connection.execute(
                "UPDATE hotel_imports SET status=?,updated_at=? WHERE id=?",
                (
                    "review_required" if review_required else "confirmed",
                    datetime.now(timezone.utc).isoformat(), import_id,
                ),
            )
        return HotelConfirmationResult(
            snapshot_ids, review_required, excluded, budget_exceeded, confirmation_hash
        )

    @staticmethod
    def _resolved_property_id(
        connection: sqlite3.Connection, provider: str, source_offer_ref: str | None
    ) -> str | None:
        if not source_offer_ref:
            return None
        row = connection.execute(
            "SELECT p.id FROM hotel_property_source_ids s JOIN hotel_properties p ON p.id=s.property_id "
            "WHERE s.provider=? AND s.source_property_id=? AND p.resolution_status='resolved'",
            (provider, source_offer_ref),
        ).fetchone()
        return row["id"] if row else None

    @staticmethod
    def _create_property_review(
        connection: sqlite3.Connection, import_id: str, draft_index: int, offer: dict,
        *, provider: str,
    ) -> None:
        existing = connection.execute(
            "SELECT 1 FROM hotel_review_issues WHERE issue_kind='property_match' AND status='open' AND json_extract(details_json,'$.import_id')=? AND json_extract(details_json,'$.draft_index')=?",
            (import_id, draft_index),
        ).fetchone()
        if existing:
            return
        now = datetime.now(timezone.utc).isoformat()
        city_row = connection.execute(
            "SELECT v.city FROM hotel_imports i JOIN hotel_search_sessions s ON s.id=i.session_id JOIN trip_versions v ON v.id=s.trip_version_id WHERE i.id=?",
            (import_id,),
        ).fetchone()
        property_id = str(uuid.uuid4())
        connection.execute(
            "INSERT INTO hotel_properties(id,city,canonical_name,canonical_address,resolution_status,created_at,updated_at) VALUES (?,?,?,?,'review_required',?,?)",
            (
                property_id, city_row["city"], offer.get("hotel_name", "未知酒店"),
                offer.get("address"), now, now,
            ),
        )
        details = {
            "import_id": import_id,
            "draft_index": draft_index,
            "hotel_name": offer.get("hotel_name"),
            "address": offer.get("address"),
            "source_offer_ref": offer.get("source_offer_ref"),
            "provider": provider,
        }
        connection.execute(
            "INSERT INTO hotel_review_issues(id,issue_kind,target_kind,target_id,details_json,status,created_at,updated_at) "
            "VALUES (?,'property_match','hotel_property',?,?,'open',?,?)",
            (str(uuid.uuid4()), property_id, json.dumps(details, ensure_ascii=False), now, now),
        )

    @staticmethod
    def _normalized_total(offer: dict, context: HotelSearchContext) -> int:
        displayed = int(offer["displayed_price_minor"])
        if displayed <= 0:
            raise HotelImportError("hotel_confirmation_invalid", "酒店价格必须大于零")
        try:
            scope = PriceScope(offer["price_scope"])
        except (ValueError, KeyError) as exc:
            raise HotelImportError("hotel_confirmation_invalid", "酒店价格口径非法") from exc
        if scope == PriceScope.PER_ROOM_PER_NIGHT:
            return displayed * context.nights * context.rooms
        if scope == PriceScope.ALL_ROOMS_PER_NIGHT:
            return displayed * context.nights
        return displayed

    @staticmethod
    def _json_hash(value) -> str:
        normalized = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return sha256(normalized.encode("utf-8")).hexdigest()

    @staticmethod
    def _review_indices(connection: sqlite3.Connection, import_id: str) -> list[int]:
        return sorted(
            json.loads(row[0])["draft_index"]
            for row in connection.execute(
                "SELECT details_json FROM hotel_review_issues WHERE issue_kind='property_match' AND status='open' AND json_extract(details_json,'$.import_id')=?",
                (import_id,),
            )
        )

    @staticmethod
    def _excluded_indices(offers: list[dict]) -> list[int]:
        return sorted(
            offer["draft_index"]
            for offer in offers
            if not offer.get("include", False) or offer.get("availability") != "available"
        )

    @classmethod
    def _budget_indices(
        cls, offers: list[dict], context: HotelSearchContext
    ) -> list[int]:
        return sorted(
            offer["draft_index"]
            for offer in offers
            if offer.get("include", False)
            and offer.get("availability") == "available"
            and cls._normalized_total(offer, context) > context.max_total_price_minor
        )
