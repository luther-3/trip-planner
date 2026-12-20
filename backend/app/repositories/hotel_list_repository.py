"""Persistence for immutable hotel-list batches, assets, and reconstructable slices."""

from datetime import datetime, timezone
from dataclasses import dataclass, field
from hashlib import sha256
import json
from pathlib import Path
import uuid

from ..db import Database, DatabaseError
from ..adapters.extraction.hotel_list_extractor import HotelListCardExtractor
from ..models.hotel_lists import HotelListQueryContext
from ..models.hotels import HotelSearchContext
from ..models.jobs import JobTargetKind, JobType
from ..services.hotel_image_tiler import HotelImageTile, HotelImageTiler
from ..storage.hotel_storage import HotelStorage
from ..storage.image_storage import ImageUpload
from ..storage.image_storage import ValidatedImage
from .job_repository import JobRepository
from ..services.hotel_list_merge import merge_observations, merge_thin_observations, normalize_hotel_name


class HotelListError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class HotelListCreateResult:
    batch_id: str
    reused: bool
    initial_job_id: str | None = None


@dataclass
class PreparedHotelListImages:
    """Normalized OTA list images and deterministic tiles, not yet persisted."""

    batch_id: str
    images: list[ValidatedImage]
    all_tiles: list[list[HotelImageTile]]
    content_hash: str
    staged: list[tuple[Path, Path, str]] = field(default_factory=list)


class HotelListRepository:
    def __init__(self, database: Database, storage: HotelStorage, tiler: HotelImageTiler, *, job_max_attempts: int = 2) -> None:
        self.database = database
        self.storage = storage
        self.tiler = tiler
        self.jobs = JobRepository(database)
        self.job_max_attempts = job_max_attempts

    def create_images(
        self,
        session_id: str,
        uploads: list[ImageUpload],
        *,
        context: HotelListQueryContext,
        source_platform: str,
        captured_at: datetime,
        idempotency_key: str | None = None,
    ) -> str:
        return self._create_images(
            session_id, uploads, context=context, source_platform=source_platform,
            captured_at=captured_at, idempotency_key=idempotency_key,
            return_reused=False,
        )

    def create_thin_images(
        self,
        session_id: str,
        uploads: list[ImageUpload],
        *,
        context: HotelListQueryContext,
        source_platform: str,
        captured_at: datetime,
        idempotency_key: str | None = None,
        allow_legacy_replay: bool = False,
    ) -> HotelListCreateResult:
        result = self._create_images(
            session_id, uploads, context=context, source_platform=source_platform,
            captured_at=captured_at, idempotency_key=idempotency_key,
            return_reused=True, allow_legacy_replay=allow_legacy_replay,
        )
        batch_id, reused = result
        return HotelListCreateResult(batch_id, reused)

    def prepare_thin_images(self, uploads: list[ImageUpload]) -> PreparedHotelListImages:
        """Validate/normalize originals and tile them before an intake transaction."""
        images = self.storage.validate_list_uploads(uploads)
        all_tiles = [self.tiler.tile(image.content) for image in images]
        if sum(len(tiles) for tiles in all_tiles) > self.tiler.max_tiles:
            raise HotelListError("hotel_list_tile_limit_exceeded", "列表截图切片数量超过配置上限")
        content_hash = sha256("".join(image.sha256 for image in images).encode("ascii")).hexdigest()
        return PreparedHotelListImages(str(uuid.uuid4()), images, all_tiles, content_hash)

    def create_thin_images_in_connection(
        self,
        connection,
        session_id: str,
        prepared: PreparedHotelListImages,
        *,
        context: HotelListQueryContext,
        source_platform: str,
        captured_at: datetime,
    ) -> HotelListCreateResult:
        """Insert one existing thin-list target and its first shared job.

        The caller owns the write transaction and its durable M3 receipt. This
        method deliberately returns only after all existing domain rows, the
        initial job, and the normalized private files have been prepared on
        that same transaction path.
        """
        self._validate_upload_context_in_connection(connection, session_id, context)
        current_bytes = self._current_asset_bytes_in_connection(connection)
        self.storage.ensure_quota(
            current_bytes, sum(image.byte_size for image in prepared.images)
        )
        job_id = self._insert_prepared_batch_in_connection(
            connection, session_id, prepared, context=context,
            source_platform=source_platform, captured_at=captured_at,
            upload_key_hash=None, upload_request_hash=None,
        )
        return HotelListCreateResult(prepared.batch_id, False, job_id)

    def _current_asset_bytes_in_connection(self, connection) -> int:
        return connection.execute(
            "SELECT COALESCE(SUM(byte_size),0) FROM hotel_import_assets"
        ).fetchone()[0] + connection.execute(
            "SELECT COALESCE(SUM(byte_size),0) FROM hotel_list_assets"
        ).fetchone()[0]

    @staticmethod
    def _validate_upload_context_in_connection(
        connection, session_id: str, context: HotelListQueryContext
    ) -> str:
        session = connection.execute(
            "SELECT context_json FROM hotel_search_sessions WHERE id=?", (session_id,)
        ).fetchone()
        if session is None:
            raise HotelListError("hotel_list_session_not_found", "酒店搜索会话不存在")
        session_context = HotelSearchContext.model_validate_json(session["context_json"])
        if any((
            context.check_in_date != session_context.check_in_date,
            context.check_out_date != session_context.check_out_date,
            context.adults != session_context.adults,
            context.children != session_context.children,
            context.rooms != session_context.rooms,
            context.currency != session_context.currency,
            context.max_total_price_minor != session_context.max_total_price_minor,
            context.transportation != session_context.transportation,
        )):
            raise HotelListError("hotel_list_context_mismatch", "列表查询条件与酒店会话不一致")
        if context.strategy_area_id is not None and context.strategy_kind is None:
            raise HotelListError("hotel_strategy_context_invalid", "住宿策略与区域绑定不完整")
        if context.strategy_kind is not None and context.strategy_area_id not in context.accepted_area_ids:
            raise HotelListError("hotel_strategy_context_invalid", "住宿策略区域不在已接受区域内")
        if context.strategy_area_id is not None:
            area = connection.execute(
                "SELECT id,selection_status,metrics_json FROM hotel_recommended_areas WHERE id=? AND session_id=?",
                (context.strategy_area_id, session_id),
            ).fetchone()
            try:
                area_metrics = json.loads(area["metrics_json"] or "{}") if area else {}
            except (TypeError, ValueError):
                area_metrics = {}
            if (
                area is None
                or area["selection_status"] != "accepted"
                or area_metrics.get("strategy_kind") != context.strategy_kind
            ):
                raise HotelListError("hotel_strategy_context_invalid", "住宿策略与已接受区域不一致")

    def _insert_prepared_batch_in_connection(
        self,
        connection,
        session_id: str,
        prepared: PreparedHotelListImages,
        *,
        context: HotelListQueryContext,
        source_platform: str,
        captured_at: datetime,
        upload_key_hash: str | None,
        upload_request_hash: str | None,
    ) -> None:
        prepared.staged = self.storage.stage(prepared.batch_id, prepared.images)
        now = datetime.now(timezone.utc).isoformat()
        context_json = self._serialize_query_context(context)
        context_hash = sha256(context_json.encode("utf-8")).hexdigest()
        connection.execute(
            """INSERT INTO hotel_list_batches(
                       id,session_id,purpose,source_platform,status,
                       query_context_json,query_context_hash,
                       filter_claims_json,sort_label,content_hash,
                       captured_at,created_at,updated_at,
                       strategy_kind,strategy_area_id,
                       upload_idempotency_key_hash,upload_request_hash)
                VALUES(?,?,?,?, 'received',?,?,?,?,?,?,?,?,?,?,?,?)""",
            (prepared.batch_id, session_id, "main", source_platform, context_json, context_hash,
             json.dumps(context.filter_claims.model_dump(mode="json"), ensure_ascii=False),
             context.sort_label, prepared.content_hash, captured_at.isoformat(), now, now,
             context.strategy_kind, context.strategy_area_id, upload_key_hash, upload_request_hash),
        )
        for asset_index, (image, staged_row, tiles) in enumerate(
            zip(prepared.images, prepared.staged,
                prepared.all_tiles, strict=True)
        ):
            asset_id = str(uuid.uuid4())
            connection.execute(
                "INSERT INTO hotel_list_assets(id,batch_id,sequence_no,role,relative_path,sha256,mime_type,byte_size,pixel_width,pixel_height,created_at) VALUES(?,?,?,'original',?,?,?,?,?,?,?)",
                (asset_id, prepared.batch_id, asset_index, staged_row[2], image.sha256,
                 image.mime_type, image.byte_size, image.pixel_width, image.pixel_height, now),
            )
            for tile in tiles:
                connection.execute(
                    "INSERT INTO hotel_list_slices(id,batch_id,asset_id,processing_version,sequence_no,y_start,y_end,pixel_width,pixel_height,overlap_top,overlap_bottom,source_hash,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?, 'pending',?,?)",
                    (str(uuid.uuid4()), prepared.batch_id, asset_id, self.tiler.processing_version,
                     tile.sequence_no, tile.y_start, tile.y_end, tile.pixel_width,
                     tile.pixel_height, tile.overlap_top, tile.overlap_bottom,
                     tile.source_hash, now, now),
                )
        job_id, _created = self.jobs.enqueue_in_connection(
            connection, JobTargetKind.HOTEL_LIST_BATCH, prepared.batch_id,
            JobType.HOTEL_LIST_PROCESS, max_attempts=self.job_max_attempts,
        )
        self.storage.finalize(prepared.staged)
        return job_id

    @staticmethod
    def _serialize_query_context(
        context: HotelListQueryContext, *, exclude_ranking_preference: bool = False
    ) -> str:
        # Excluding only this new nullable field preserves the exact serialized
        # shape/hash of requests created by older clients and releases.
        excluded = {"ranking_preference"} if exclude_ranking_preference else set()
        if context.ranking_preference is None:
            excluded.add("ranking_preference")
        return context.model_dump_json(exclude=excluded)

    def _create_images(
        self,
        session_id: str,
        uploads: list[ImageUpload],
        *,
        context: HotelListQueryContext,
        source_platform: str,
        captured_at: datetime,
        idempotency_key: str | None = None,
        return_reused: bool = False,
        allow_legacy_replay: bool = False,
    ) -> str | tuple[str, bool]:
        prepared = self.prepare_thin_images(uploads)
        with self.database.connect() as connection:
            self._validate_upload_context_in_connection(connection, session_id, context)
        context_json = self._serialize_query_context(context)
        context_hash = sha256(context_json.encode("utf-8")).hexdigest()
        content_hash = prepared.content_hash
        upload_key_hash = sha256(idempotency_key.encode("utf-8")).hexdigest() if idempotency_key else None
        upload_request_hash = sha256(json.dumps({"context": context_hash, "source_platform": source_platform, "captured_at": captured_at.isoformat(), "content_hash": content_hash}, sort_keys=True).encode("utf-8")).hexdigest() if upload_key_hash else None
        if upload_key_hash:
            with self.database.connect() as connection:
                prior = connection.execute("SELECT id,upload_request_hash,query_context_json FROM hotel_list_batches WHERE session_id=? AND upload_idempotency_key_hash=? AND deleted_at IS NULL", (session_id, upload_key_hash)).fetchone()
            if prior is not None:
                if prior["upload_request_hash"] != upload_request_hash:
                    # A pre-ranking client may retry an upload after upgrade
                    # without sending the new field. Reuse is allowed only
                    # when the stored row is actually legacy and its original
                    # upload hash matches with that field omitted.
                    try:
                        prior_context = json.loads(prior["query_context_json"] or "{}")
                    except (TypeError, ValueError):
                        prior_context = {}
                    if (
                        allow_legacy_replay
                        and context.ranking_preference == "balanced"
                        and isinstance(prior_context, dict)
                        and "ranking_preference" not in prior_context
                    ):
                        legacy_context_json = self._serialize_query_context(
                            context, exclude_ranking_preference=True,
                        )
                        legacy_context_hash = sha256(legacy_context_json.encode("utf-8")).hexdigest()
                        legacy_request_hash = sha256(json.dumps({
                            "context": legacy_context_hash,
                            "source_platform": source_platform,
                            "captured_at": captured_at.isoformat(),
                            "content_hash": content_hash,
                        }, sort_keys=True).encode("utf-8")).hexdigest()
                        if prior["upload_request_hash"] == legacy_request_hash:
                            return (prior["id"], True) if return_reused else prior["id"]
                    raise HotelListError("hotel_list_upload_conflict", "幂等键已用于不同的截图上传")
                return (prior["id"], True) if return_reused else prior["id"]
        try:
            with self.database.transaction() as connection:
                self._validate_upload_context_in_connection(connection, session_id, context)
                current_bytes = self._current_asset_bytes_in_connection(connection)
                self.storage.ensure_quota(
                    current_bytes, sum(image.byte_size for image in prepared.images)
                )
                self._insert_prepared_batch_in_connection(
                    connection, session_id, prepared, context=context,
                    source_platform=source_platform, captured_at=captured_at,
                    upload_key_hash=upload_key_hash,
                    upload_request_hash=upload_request_hash,
                )
        except Exception as exc:
            self.storage.cleanup(prepared.staged)
            if upload_key_hash and isinstance(exc, DatabaseError):
                with self.database.connect() as connection:
                    winner = connection.execute(
                        "SELECT id,upload_request_hash FROM hotel_list_batches WHERE session_id=? AND upload_idempotency_key_hash=? AND deleted_at IS NULL",
                        (session_id, upload_key_hash),
                    ).fetchone()
                if winner is not None:
                    if winner["upload_request_hash"] != upload_request_hash:
                        raise HotelListError("hotel_list_upload_conflict", "幂等键已用于不同的截图上传") from exc
                    return (winner["id"], True) if return_reused else winner["id"]
            raise
        return (prepared.batch_id, False) if return_reused else prepared.batch_id

    def rebuild_slice(self, slice_id: str) -> bytes:
        with self.database.connect() as connection:
            row = connection.execute(
                """SELECT s.y_start,s.y_end,s.pixel_width,s.source_hash,a.relative_path
                   FROM hotel_list_slices s JOIN hotel_list_assets a ON a.id=s.asset_id
                   WHERE s.id=?""", (slice_id,)
            ).fetchone()
        if row is None:
            raise KeyError("hotel list slice not found")
        path = (self.storage.root / row["relative_path"]).resolve()
        if not path.is_relative_to(self.storage.root) or not path.is_file():
            raise HotelListError("hotel_list_asset_missing", "列表原图缺失")
        for tile in self.tiler.tile(path.read_bytes()):
            if tile.y_start == row["y_start"] and tile.y_end == row["y_end"]:
                if tile.source_hash != row["source_hash"]:
                    raise HotelListError("hotel_list_slice_hash_mismatch", "列表切片重建哈希不一致")
                return tile.content
        raise HotelListError("hotel_list_slice_rebuild_failed", "无法重建列表切片")

    def processing_inputs(self, batch_id: str) -> list[dict]:
        with self.database.connect() as connection:
            rows = connection.execute(
                """SELECT s.id AS slice_id,s.asset_id,s.sequence_no,a.sequence_no AS asset_sequence
                   FROM hotel_list_slices s JOIN hotel_list_assets a ON a.id=s.asset_id
                   WHERE s.batch_id=? AND s.status IN ('pending','processing') ORDER BY a.sequence_no,s.sequence_no""", (batch_id,)
            ).fetchall()
        result = []
        for row in rows:
            content = self.rebuild_slice(row["slice_id"])
            source_hash = sha256(content).hexdigest()
            with self.database.connect() as connection:
                artifact = connection.execute(
                    "SELECT content_text,provider,model_id,prompt_version,source_hash FROM hotel_list_artifacts WHERE slice_id=? AND kind='ocr_text' AND source_hash=? AND prompt_version LIKE 'hotel-list-ocr-v2%' ORDER BY version DESC LIMIT 1",
                    (row["slice_id"], source_hash),
                ).fetchone()
            result.append(dict(row) | {"content": content, "ocr_artifact": dict(artifact) if artifact else None})
        return result

    def matching_extraction_artifact(self, slice_id: str, *, source_hash: str, prompt_version: str) -> dict | None:
        with self.database.connect() as connection:
            row = connection.execute(
                """SELECT id,content_text,provider,model_id,prompt_version,source_hash
                     FROM hotel_list_artifacts
                    WHERE slice_id=? AND kind='card_extraction_json'
                      AND source_hash=? AND prompt_version=?
                    ORDER BY version DESC LIMIT 1""",
                (slice_id, source_hash, prompt_version),
            ).fetchone()
        return dict(row) if row is not None else None

    def mark_slice_processing(self, slice_id: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            connection.execute(
                """UPDATE hotel_list_slices
                      SET status='processing',failure_code=NULL,updated_at=?
                    WHERE id=? AND status IN ('pending','processing')""",
                (now, slice_id),
            )

    def mark_reused_extraction_success(self, batch_id: str, slice_id: str, *, artifact_id: str, extraction) -> None:
        """Restore slice completion from an already-persisted extraction artifact."""

        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            artifact = connection.execute(
                """SELECT id FROM hotel_list_artifacts
                    WHERE id=? AND batch_id=? AND slice_id=? AND kind='card_extraction_json'""",
                (artifact_id, batch_id, slice_id),
            ).fetchone()
            if artifact is None:
                raise HotelListError("hotel_list_extraction_artifact_missing", "已保存抽取产物不存在")
            self._insert_extracted_observations(
                connection, batch_id, slice_id, artifact_id, extraction, now
            )
            connection.execute(
                "UPDATE hotel_list_slices SET status='succeeded',failure_code=NULL,updated_at=? WHERE id=?",
                (now, slice_id),
            )

    @staticmethod
    def _insert_extracted_observations(connection, batch_id: str, slice_id: str, artifact_id: str, extraction, now: str) -> None:
        for card in extraction.cards:
            payload = card.model_dump(mode="json", exclude={"evidence_spans"})
            observation_hash = sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
            connection.execute(
                "INSERT OR IGNORE INTO hotel_list_card_observations(id,batch_id,slice_id,artifact_id,card_order,data_json,evidence_json,completeness,observation_hash,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (str(uuid.uuid4()), batch_id, slice_id, artifact_id, card.card_order,
                 json.dumps(payload, ensure_ascii=False, sort_keys=True),
                 json.dumps({k:v.model_dump(mode='json') for k,v in card.evidence_spans.items()}, ensure_ascii=False, sort_keys=True),
                 card.completeness.value, observation_hash, now),
            )
            if card.completeness.value != "complete":
                HotelListRepository._insert_issue(connection, batch_id, "truncated_card", "slice", slice_id, {"completeness": card.completeness.value}, now)

    def append_ocr_artifact(self, batch_id: str, slice_id: str, *, ocr_result, source_hash: str, prompt_version: str) -> str:
        now = datetime.now(timezone.utc).isoformat()
        artifact_id = str(uuid.uuid4())
        with self.database.transaction() as connection:
            version = connection.execute(
                "SELECT COALESCE(MAX(version),0)+1 FROM hotel_list_artifacts WHERE slice_id=? AND kind='ocr_text'",
                (slice_id,),
            ).fetchone()[0]
            connection.execute(
                "INSERT INTO hotel_list_artifacts(id,batch_id,slice_id,kind,version,content_text,provider,model_id,prompt_version,source_hash,created_at) VALUES(?,?,?,'ocr_text',?,?,?,?,?,?,?)",
                (artifact_id, batch_id, slice_id, version, ocr_result.text, ocr_result.provider,
                 ocr_result.model_id, prompt_version, source_hash, now),
            )
        return artifact_id

    def append_extraction_success(self, batch_id: str, slice_id: str, *, extraction, raw_output: str, source_hash: str, extraction_provider: str, extraction_model_id: str, extraction_prompt_version: str) -> str:
        now = datetime.now(timezone.utc).isoformat()
        extraction_id = str(uuid.uuid4())
        with self.database.transaction() as connection:
            version = connection.execute(
                "SELECT COALESCE(MAX(version),0)+1 FROM hotel_list_artifacts WHERE slice_id=? AND kind='card_extraction_json'",
                (slice_id,),
            ).fetchone()[0]
            connection.execute(
                "INSERT INTO hotel_list_artifacts(id,batch_id,slice_id,kind,version,content_text,provider,model_id,prompt_version,source_hash,created_at) VALUES(?,?,?,'card_extraction_json',?,?,?,?,?,?,?)",
                (extraction_id, batch_id, slice_id, version, raw_output, extraction_provider,
                 extraction_model_id, extraction_prompt_version, source_hash, now),
            )
            self._insert_extracted_observations(connection, batch_id, slice_id, extraction_id, extraction, now)
            connection.execute("UPDATE hotel_list_slices SET status='succeeded',failure_code=NULL,updated_at=? WHERE id=?", (now, slice_id))
        return extraction_id

    def save_slice_success(self, batch_id: str, slice_id: str, *, ocr_result, extraction, raw_output: str, source_hash: str, ocr_prompt_version: str, extraction_provider: str, extraction_model_id: str, extraction_prompt_version: str) -> None:
        self.append_ocr_artifact(batch_id, slice_id, ocr_result=ocr_result, source_hash=source_hash, prompt_version=ocr_prompt_version)
        self.append_extraction_success(
            batch_id, slice_id, extraction=extraction, raw_output=raw_output, source_hash=source_hash,
            extraction_provider=extraction_provider, extraction_model_id=extraction_model_id,
            extraction_prompt_version=extraction_prompt_version,
        )

    def save_processing_failure(self, batch_id: str, target_kind: str, target_id: str, code: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            if target_kind == "slice":
                connection.execute("UPDATE hotel_list_slices SET status='failed',failure_code=?,updated_at=? WHERE id=?", (code, now, target_id))
            self._insert_issue(connection, batch_id, "tile_failed", target_kind, target_id, {"error_code": code}, now)

    def retry_failed(self, batch_id: str, *, idempotency_key_hash: str) -> tuple[str, bool]:
        """Reset only failed parent slices and enqueue one replay job.

        Retry identity is kept in the immutable history of the corresponding
        tile-failed issue.  This avoids adding a schema column while retaining
        same-key replay and different-key conflict semantics for the same
        failure set.
        """
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            batch = connection.execute(
                "SELECT status FROM hotel_list_batches WHERE id=? AND deleted_at IS NULL", (batch_id,)
            ).fetchone()
            if batch is None:
                raise KeyError("hotel list batch not found")
            failed = [
                row["id"] for row in connection.execute(
                    "SELECT id FROM hotel_list_slices WHERE batch_id=? AND status='failed' ORDER BY id", (batch_id,)
                ).fetchall()
            ]
            if not failed:
                for row in connection.execute(
                    "SELECT resolution_json FROM hotel_list_issues WHERE batch_id=? AND issue_kind='tile_failed' AND resolution_json IS NOT NULL",
                    (batch_id,),
                ).fetchall():
                    try:
                        marker = json.loads(row["resolution_json"])
                    except (TypeError, json.JSONDecodeError):
                        continue
                    if marker.get("idempotency_key_hash") == idempotency_key_hash:
                        return marker["job_id"], True
                    job = connection.execute("SELECT status FROM jobs WHERE id=?", (marker.get("job_id"),)).fetchone()
                    if job is not None and job["status"] in {"queued", "leased", "retry_wait"}:
                        raise HotelListError("idempotency_conflict", "相同失败状态不能使用不同的重试请求")
            if batch["status"] not in {"partial", "failed"} or not failed:
                raise HotelListError("hotel_list_retry_not_allowed", "当前批次没有可重新处理的失败切片")
            open_issue_ids = [
                row["id"] for row in connection.execute(
                    "SELECT id FROM hotel_list_issues WHERE batch_id=? AND issue_kind='tile_failed' AND target_kind='slice' AND status='open' AND target_id IN ({}) ORDER BY id".format(",".join("?" for _ in failed)),
                    (batch_id, *failed),
                ).fetchall()
            ]
            fingerprint = sha256(json.dumps(open_issue_ids, separators=(",", ":")).encode()).hexdigest()
            for row in connection.execute(
                "SELECT resolution_json FROM hotel_list_issues WHERE batch_id=? AND issue_kind='tile_failed' AND resolution_json IS NOT NULL",
                (batch_id,),
            ).fetchall():
                try:
                    marker = json.loads(row["resolution_json"])
                except (TypeError, json.JSONDecodeError):
                    continue
                if marker.get("retry_fingerprint") != fingerprint:
                    continue
                if marker.get("idempotency_key_hash") != idempotency_key_hash:
                    raise HotelListError("idempotency_conflict", "相同失败状态不能使用不同的重试请求")
                return marker["job_id"], True
            job_id, _created = self.jobs.enqueue_in_connection(
                connection, JobTargetKind.HOTEL_LIST_BATCH, batch_id,
                JobType.HOTEL_LIST_PROCESS, max_attempts=self.job_max_attempts,
            )
            marker = json.dumps(
                {"retry_fingerprint": fingerprint, "idempotency_key_hash": idempotency_key_hash, "job_id": job_id},
                ensure_ascii=False, sort_keys=True,
            )
            connection.executemany(
                "UPDATE hotel_list_slices SET status='pending',failure_code=NULL,updated_at=? WHERE id=?",
                [(now, slice_id) for slice_id in failed],
            )
            connection.executemany(
                "UPDATE hotel_list_issues SET status='resolved',resolution_json=?,resolved_at=?,updated_at=? WHERE batch_id=? AND issue_kind='tile_failed' AND target_kind='slice' AND target_id=? AND status='open'",
                [(marker, now, now, batch_id, slice_id) for slice_id in failed],
            )
            connection.execute("UPDATE hotel_list_batches SET status='processing',updated_at=? WHERE id=?", (now, batch_id))
        return job_id, False

    def finish_processing(self, batch_id: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            failures = connection.execute("SELECT COUNT(*) FROM hotel_list_slices WHERE batch_id=? AND status='failed'", (batch_id,)).fetchone()[0]
            issues = connection.execute("SELECT COUNT(*) FROM hotel_list_issues WHERE batch_id=? AND status='open'", (batch_id,)).fetchone()[0]
            status = "partial" if failures else ("review_required" if issues else "processing")
            connection.execute("UPDATE hotel_list_batches SET status=?,updated_at=? WHERE id=?", (status, now, batch_id))

    def observations_for_merge(self, batch_id: str) -> list[dict]:
        with self.database.connect() as connection:
            return self._observations_for_merge_in_connection(connection, batch_id)

    @staticmethod
    def _observations_for_merge_in_connection(connection, batch_id: str) -> list[dict]:
        rows = connection.execute(
            """SELECT o.*,s.sequence_no AS slice_sequence,s.y_start,s.y_end,
                      s.overlap_top,s.overlap_bottom,a.sequence_no AS asset_sequence
               FROM hotel_list_card_observations o
               JOIN hotel_list_slices s ON s.id=o.slice_id
               JOIN hotel_list_assets a ON a.id=s.asset_id
               WHERE o.batch_id=? ORDER BY a.sequence_no,s.sequence_no,o.card_order,o.id""",
            (batch_id,),
        ).fetchall()
        result = []
        for index, row in enumerate(rows):
            result.append({
                "id": row["id"], "slice_id": row["slice_id"], "data": json.loads(row["data_json"]),
                "completeness": row["completeness"], "card_order": row["card_order"],
                "slice_sequence": row["slice_sequence"], "asset_sequence": row["asset_sequence"],
                "global_order": index, "overlap_related": bool(row["overlap_top"] or row["overlap_bottom"]),
                "y_start": row["y_start"], "y_end": row["y_end"],
            })
        return result

    @staticmethod
    def _thin_replay_name_projection(candidates) -> list[str]:
        ordered = sorted(
            candidates,
            key=lambda item: (item["first_seen_order"], item["logical_key"]),
        )
        return [item["data"].get("hotel_name", item["logical_key"]) for item in ordered]

    @staticmethod
    def _deduplicate_thin_replay_candidates(candidates) -> list[dict]:
        """Collapse only exact normalized names recovered from overlapping slices."""

        deduplicated: dict[str, dict] = {}
        for candidate in sorted(
            candidates,
            key=lambda item: (item["first_seen_order"], item["logical_key"]),
        ):
            name = candidate["data"].get("hotel_name", candidate["logical_key"])
            normalized = normalize_hotel_name(name)
            current = deduplicated.get(normalized)
            if current is None:
                deduplicated[normalized] = {
                    **candidate,
                    "data": dict(candidate["data"]),
                    "source_observation_ids": list(candidate["source_observation_ids"]),
                    "merge_reason_codes": list(candidate["merge_reason_codes"]),
                }
                continue
            for key, value in candidate["data"].items():
                if current["data"].get(key) in (None, [], "") and value not in (None, [], ""):
                    current["data"][key] = value
            current["source_observation_ids"] = list(dict.fromkeys(
                current["source_observation_ids"] + list(candidate["source_observation_ids"])
            ))
            current["merge_reason_codes"] = list(dict.fromkeys(
                current["merge_reason_codes"]
                + list(candidate["merge_reason_codes"])
                + ["thin_exact_name_deduplicated"]
            ))
            if candidate["status"] == "usable":
                current["status"] = "usable"
        return list(deduplicated.values())

    def replay_thin_saved_artifacts(self, batch_id: str) -> dict:
        """Reparse persisted OCR/raw extraction without invoking any model.

        The parser runs against the exact wrapped OCR source used by the
        original extraction call.  New observations and replacement merge
        candidates are appended in one SQLite transaction; historical
        artifacts, observations, and candidate versions are never mutated.
        This method intentionally only accepts the thin compatibility flow.
        """

        from json import JSONDecodeError

        with self.database.transaction() as connection:
            batch = connection.execute(
                """SELECT b.status,s.config_snapshot
                     FROM hotel_list_batches b
                     JOIN hotel_search_sessions s ON s.id=b.session_id
                    WHERE b.id=? AND b.deleted_at IS NULL""",
                (batch_id,),
            ).fetchone()
            if batch is None:
                raise KeyError("hotel list batch not found")
            try:
                config = json.loads(batch["config_snapshot"] or "{}")
            except (TypeError, ValueError):
                config = {}
            if not config.get("thin_flow_compat"):
                raise HotelListError("hotel_list_not_thin", "该酒店列表不属于薄流程")

            active_jobs = connection.execute(
                """SELECT id,job_type,status
                     FROM jobs
                    WHERE target_kind='hotel_list_batch' AND target_id=?
                      AND job_type IN ('hotel_list_process','hotel_list_shortlist','hotel_itinerary_finalize')
                      AND status IN ('queued','leased','retry_wait')""",
                (batch_id,),
            ).fetchall()
            if active_jobs:
                raise HotelListError(
                    "hotel_list_replay_active_job",
                    "酒店列表仍有活动任务，暂不能重放已保存抽取",
                )
            if connection.execute(
                "SELECT 1 FROM hotel_shortlist_versions WHERE batch_id=? LIMIT 1",
                (batch_id,),
            ).fetchone() is not None:
                raise HotelListError(
                    "hotel_list_replay_shortlist_exists",
                    "酒店列表已有短名单，不能重放名称投影",
                )
            if connection.execute(
                """SELECT 1
                     FROM hotel_shortlist_confirmations c
                     JOIN hotel_shortlist_versions v ON v.id=c.shortlist_version_id
                    WHERE v.batch_id=? AND c.result_trip_version_id IS NOT NULL
                    LIMIT 1""",
                (batch_id,),
            ).fetchone() is not None:
                raise HotelListError(
                    "hotel_list_replay_result_exists",
                    "酒店列表已有最终行程结果，不能重放名称投影",
                )
            latest_candidates = connection.execute(
                """SELECT logical_key,merge_reason_codes_json,status
                     FROM hotel_list_candidates c
                    WHERE c.batch_id=?
                      AND c.version=(SELECT MAX(x.version)
                                       FROM hotel_list_candidates x
                                      WHERE x.batch_id=c.batch_id
                                        AND x.logical_key=c.logical_key)""",
                (batch_id,),
            ).fetchall()
            for candidate in latest_candidates:
                try:
                    reasons = json.loads(candidate["merge_reason_codes_json"] or "[]")
                except (TypeError, ValueError):
                    reasons = []
                if not isinstance(reasons, list):
                    reasons = []
                if {"thin_user_name_edit", "thin_user_name_delete"}.intersection(reasons):
                    raise HotelListError(
                        "hotel_list_replay_user_edit",
                        "酒店名称已经人工编辑，不能用原始抽取覆盖",
                    )

            before_observation_count = connection.execute(
                "SELECT COUNT(*) FROM hotel_list_card_observations WHERE batch_id=?",
                (batch_id,),
            ).fetchone()[0]
            before_names, _ = self._thin_names_in_connection(connection, batch_id)
            before_name_projection = [item["name"] for item in before_names]

            # Parse each latest OCR/extraction pair in a deterministic order.
            # Missing or malformed historical pairs are simply not candidates
            # for this replay; they remain available as immutable evidence.
            parsed_cards: list[dict] = []
            slices = connection.execute(
                """SELECT s.id AS slice_id,s.sequence_no AS slice_sequence,
                          a.sequence_no AS asset_sequence,
                          s.overlap_top,s.overlap_bottom,
                          o.id AS ocr_id,o.content_text AS ocr_text,
                          e.id AS extraction_id,e.content_text AS extraction_text
                     FROM hotel_list_slices s
                     JOIN hotel_list_assets a ON a.id=s.asset_id
                     LEFT JOIN hotel_list_artifacts o
                       ON o.id=(SELECT x.id FROM hotel_list_artifacts x
                                  WHERE x.slice_id=s.id AND x.kind='ocr_text'
                                  ORDER BY x.version DESC LIMIT 1)
                     LEFT JOIN hotel_list_artifacts e
                       ON e.id=(SELECT x.id FROM hotel_list_artifacts x
                                  WHERE x.slice_id=s.id AND x.kind='card_extraction_json'
                                  ORDER BY x.version DESC LIMIT 1)
                    WHERE s.batch_id=?
                    ORDER BY a.sequence_no,s.sequence_no""",
                (batch_id,),
            ).fetchall()
            for slice_row in slices:
                if not slice_row["ocr_id"] or not slice_row["extraction_id"]:
                    continue
                wrapped = (
                    f"[原图 {slice_row['asset_sequence'] + 1} / 切片 "
                    f"{slice_row['slice_sequence'] + 1}]\n{slice_row['ocr_text']}"
                )
                try:
                    extraction = HotelListCardExtractor._parse(
                        slice_row["extraction_text"], wrapped
                    )
                except (JSONDecodeError, ValueError):
                    continue
                for card in extraction.cards:
                    payload = card.model_dump(mode="json", exclude={"evidence_spans"})
                    observation_hash = sha256(
                        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
                    ).hexdigest()
                    parsed_cards.append({
                        "slice_id": slice_row["slice_id"],
                        "artifact_id": slice_row["extraction_id"],
                        "card_order": card.card_order,
                        "data_json": json.dumps(payload, ensure_ascii=False, sort_keys=True),
                        "evidence_json": json.dumps(
                            {key: value.model_dump(mode="json") for key, value in card.evidence_spans.items()},
                            ensure_ascii=False, sort_keys=True,
                        ),
                        "completeness": card.completeness.value,
                        "observation_hash": observation_hash,
                    })

            existing = connection.execute(
                """SELECT id,slice_id,observation_hash
                     FROM hotel_list_card_observations
                    WHERE batch_id=?""",
                (batch_id,),
            ).fetchall()
            existing_ids = {(row["slice_id"], row["observation_hash"]): row["id"] for row in existing}
            insert_rows: list[dict] = []
            for parsed in parsed_cards:
                key = (parsed["slice_id"], parsed["observation_hash"])
                observation_id = existing_ids.get(key)
                if observation_id is None:
                    observation_id = str(uuid.uuid4())
                    existing_ids[key] = observation_id
                    insert_rows.append(parsed | {"id": observation_id})

            existing_merge = self._observations_for_merge_in_connection(connection, batch_id)
            # Build the same merge input shape for cards that will be inserted;
            # their sequence metadata comes from the corresponding slice.
            slice_meta = {
                row["slice_id"]: row
                for row in slices
            }
            global_order = len(existing_merge)
            for row in insert_rows:
                meta = slice_meta[row["slice_id"]]
                payload = json.loads(row["data_json"])
                existing_merge.append({
                    "id": row["id"], "data": payload,
                    "completeness": row["completeness"], "card_order": row["card_order"],
                    "slice_sequence": meta["slice_sequence"], "asset_sequence": meta["asset_sequence"],
                    "global_order": global_order,
                    "overlap_related": bool(meta["overlap_top"] or meta["overlap_bottom"]),
                })
                global_order += 1
            # ``global_order`` is a merge adjacency signal, so it must follow
            # the same physical ordering that merge_observations uses after
            # combining old and newly parsed observations.
            ordered_merge = sorted(
                existing_merge,
                key=lambda item: (
                    item["asset_sequence"], item["slice_sequence"],
                    item["card_order"], item["id"],
                ),
            )
            existing_merge = [row | {"global_order": index} for index, row in enumerate(ordered_merge)]
            merged = merge_thin_observations(existing_merge)
            replay_candidates = list(merged.candidates)
            result_name_projection = self._thin_replay_name_projection(replay_candidates)
            if before_name_projection == result_name_projection:
                return {
                    "batch_id": batch_id,
                    "before_observation_count": before_observation_count,
                    "after_observation_count": before_observation_count,
                    "before_name_count": len(before_name_projection),
                    "after_name_count": len(before_name_projection),
                    "before_observations": before_observation_count,
                    "after_observations": before_observation_count,
                    "before_names": len(before_name_projection),
                    "after_names": len(before_name_projection),
                    "reused": True,
                }

            now = datetime.now(timezone.utc).isoformat()
            for row in insert_rows:
                connection.execute(
                    """INSERT OR IGNORE INTO hotel_list_card_observations(
                              id,batch_id,slice_id,artifact_id,card_order,data_json,
                              evidence_json,completeness,observation_hash,created_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (
                        row["id"], batch_id, row["slice_id"], row["artifact_id"],
                        row["card_order"], row["data_json"], row["evidence_json"],
                        row["completeness"], row["observation_hash"], now,
                    ),
                )

            current_rows = connection.execute(
                """SELECT logical_key,version,data_json,source_observation_ids_json,
                          merge_reason_codes_json,property_id,resolution_status,status
                     FROM hotel_list_candidates c
                    WHERE c.batch_id=? AND c.status<>'excluded'
                      AND c.version=(SELECT MAX(x.version)
                                       FROM hotel_list_candidates x
                                      WHERE x.batch_id=c.batch_id
                                        AND x.logical_key=c.logical_key)""",
                (batch_id,),
            ).fetchall()
            for candidate in current_rows:
                try:
                    reasons = json.loads(candidate["merge_reason_codes_json"] or "[]")
                except (TypeError, ValueError):
                    reasons = []
                if not isinstance(reasons, list):
                    reasons = []
                if "thin_replay_excluded" not in reasons:
                    reasons.append("thin_replay_excluded")
                next_version = connection.execute(
                    """SELECT COALESCE(MAX(version),0)+1
                         FROM hotel_list_candidates
                        WHERE batch_id=? AND logical_key=?""",
                    (batch_id, candidate["logical_key"]),
                ).fetchone()[0]
                connection.execute(
                    """INSERT INTO hotel_list_candidates(
                              id,batch_id,logical_key,version,data_json,
                              source_observation_ids_json,merge_reason_codes_json,
                              property_id,resolution_status,status,created_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        str(uuid.uuid4()), batch_id, candidate["logical_key"], next_version,
                        candidate["data_json"], candidate["source_observation_ids_json"],
                        json.dumps(reasons, ensure_ascii=False, sort_keys=True),
                        candidate["property_id"], candidate["resolution_status"],
                        "excluded", now,
                    ),
                )

            for candidate in replay_candidates:
                next_version = connection.execute(
                    """SELECT COALESCE(MAX(version),0)+1
                         FROM hotel_list_candidates
                        WHERE batch_id=? AND logical_key=?""",
                    (batch_id, candidate["logical_key"]),
                ).fetchone()[0]
                payload = dict(candidate["data"])
                payload["first_seen_order"] = candidate["first_seen_order"]
                connection.execute(
                        """INSERT INTO hotel_list_candidates(
                              id,batch_id,logical_key,version,data_json,
                              source_observation_ids_json,merge_reason_codes_json,
                              property_id,resolution_status,status,created_at)
                       VALUES(?,?,?,?,?,?,?,NULL,?,?,?)""",
                    (
                        str(uuid.uuid4()), batch_id, candidate["logical_key"], next_version,
                        json.dumps(payload, ensure_ascii=False, sort_keys=True),
                        json.dumps(candidate["source_observation_ids"], sort_keys=True),
                        json.dumps(candidate["merge_reason_codes"], sort_keys=True),
                        "unresolved", candidate["status"], now,
                    ),
                )
            after_observation_count = connection.execute(
                "SELECT COUNT(*) FROM hotel_list_card_observations WHERE batch_id=?",
                (batch_id,),
            ).fetchone()[0]
            # Replay only repairs the name projection.  It must return the
            # thin flow to the explicit name-review gate; enrichment is only
            # started by a subsequent user confirmation.
            connection.execute(
                """UPDATE hotel_list_batches
                      SET status='review_required',name_confirmation_hash=NULL,
                          enrichment_digest=NULL,enrichment_job_id=NULL,
                          failure_code=NULL,failure_message=NULL,updated_at=?
                    WHERE id=?""",
                (now, batch_id),
            )
            return {
                "batch_id": batch_id,
                "before_observation_count": before_observation_count,
                "after_observation_count": after_observation_count,
                "before_name_count": len(before_name_projection),
                "after_name_count": len(result_name_projection),
                "before_observations": before_observation_count,
                "after_observations": after_observation_count,
                "before_names": len(before_name_projection),
                "after_names": len(result_name_projection),
                "reused": False,
            }

    def save_merge_result(self, batch_id: str, result) -> list[str]:
        now = datetime.now(timezone.utc).isoformat(); candidate_ids=[]
        with self.database.transaction() as connection:
            for candidate in result.candidates:
                latest = connection.execute(
                    "SELECT COALESCE(MAX(version),0) FROM hotel_list_candidates WHERE batch_id=? AND logical_key=?",
                    (batch_id, candidate["logical_key"]),
                ).fetchone()[0]
                candidate_id = str(uuid.uuid4()); candidate_ids.append(candidate_id)
                payload = dict(candidate["data"]); payload["first_seen_order"] = candidate["first_seen_order"]
                connection.execute(
                    "INSERT INTO hotel_list_candidates(id,batch_id,logical_key,version,data_json,source_observation_ids_json,merge_reason_codes_json,resolution_status,status,created_at) VALUES(?,?,?,?,?,?,?,'unresolved',?,?)",
                    (candidate_id, batch_id, candidate["logical_key"], latest + 1,
                     json.dumps(payload, ensure_ascii=False, sort_keys=True),
                     json.dumps(candidate["source_observation_ids"], sort_keys=True),
                     json.dumps(candidate["merge_reason_codes"], sort_keys=True), candidate["status"], now),
                )
            for issue in result.issues:
                self._insert_issue(connection, batch_id, issue["kind"], "observation", issue["target_id"], {}, now)
            open_issues = connection.execute("SELECT COUNT(*) FROM hotel_list_issues WHERE batch_id=? AND status='open'", (batch_id,)).fetchone()[0]
            usable = connection.execute("SELECT COUNT(*) FROM hotel_list_candidates WHERE batch_id=? AND status='usable' AND version=(SELECT MAX(c2.version) FROM hotel_list_candidates c2 WHERE c2.batch_id=hotel_list_candidates.batch_id AND c2.logical_key=hotel_list_candidates.logical_key)", (batch_id,)).fetchone()[0]
            current_status = connection.execute("SELECT status FROM hotel_list_batches WHERE id=?", (batch_id,)).fetchone()[0]
            status = "partial" if current_status == "partial" else ("review_required" if open_issues else ("shortlist_ready" if usable >= 1 else "failed"))
            connection.execute("UPDATE hotel_list_batches SET status=?,updated_at=? WHERE id=?", (status, now, batch_id))
        return candidate_ids

    def add_supplement(self, issue_id: str, upload: ImageUpload) -> str:
        with self.database.connect() as connection:
            issue = connection.execute("SELECT batch_id,status FROM hotel_list_issues WHERE id=?", (issue_id,)).fetchone()
            sequence = connection.execute("SELECT COALESCE(MAX(sequence_no),-1)+1 FROM hotel_list_assets WHERE batch_id=(SELECT batch_id FROM hotel_list_issues WHERE id=?)", (issue_id,)).fetchone()[0]
            current_bytes = connection.execute("SELECT COALESCE(SUM(byte_size),0) FROM hotel_import_assets").fetchone()[0] + connection.execute("SELECT COALESCE(SUM(byte_size),0) FROM hotel_list_assets").fetchone()[0]
        if issue is None:
            raise HotelListError("hotel_list_issue_not_found", "列表问题不存在")
        if issue["status"] != "open":
            raise HotelListError("hotel_list_issue_conflict", "列表问题已处理")
        image = self.storage.validate_list_uploads([upload])[0]
        self.storage.ensure_quota(current_bytes, image.byte_size)
        tiles = self.tiler.tile(image.content); asset_id = str(uuid.uuid4())
        staged = self.storage.stage(asset_id, [image]); now = datetime.now(timezone.utc).isoformat()
        try:
            self.storage.finalize(staged)
            with self.database.transaction() as connection:
                connection.execute(
                    "INSERT INTO hotel_list_assets(id,batch_id,sequence_no,role,relative_path,sha256,mime_type,byte_size,pixel_width,pixel_height,created_at) VALUES(?,?,?,'supplement',?,?,?,?,?,?,?)",
                    (asset_id, issue["batch_id"], sequence, staged[0][2], image.sha256, image.mime_type, image.byte_size, image.pixel_width, image.pixel_height, now),
                )
                for tile in tiles:
                    connection.execute(
                        "INSERT INTO hotel_list_slices(id,batch_id,asset_id,processing_version,sequence_no,y_start,y_end,pixel_width,pixel_height,overlap_top,overlap_bottom,source_hash,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?, 'pending',?,?)",
                        (str(uuid.uuid4()), issue["batch_id"], asset_id, self.tiler.processing_version,
                         tile.sequence_no,tile.y_start,tile.y_end,tile.pixel_width,tile.pixel_height,
                         tile.overlap_top,tile.overlap_bottom,tile.source_hash,now,now),
                    )
                connection.execute("INSERT INTO hotel_list_supplements(id,issue_id,asset_id,created_at) VALUES(?,?,?,?)", (str(uuid.uuid4()), issue_id, asset_id, now))
                self.jobs.enqueue_in_connection(connection, JobTargetKind.HOTEL_LIST_BATCH, issue["batch_id"], JobType.HOTEL_LIST_PROCESS, max_attempts=self.job_max_attempts)
        except Exception:
            self.storage.cleanup(staged); raise
        return asset_id

    def resolve_issue(
        self,
        issue_id: str,
        resolution: dict,
        *,
        dismissed: bool = False,
        property_id: str | None = None,
    ) -> dict:
        """Resolve one issue and advance its batch in the same SQLite transaction.

        Resolving the final issue is a state transition, not merely an update to
        the issue row.  Keeping the transition and shortlist enqueue in this
        transaction prevents concurrent reviewers from leaving a batch in
        ``review_required`` or creating duplicate active work.  Property
        matching is deliberately handled here as well so its candidate version
        cannot survive a failed issue resolution.
        """
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            issue = connection.execute(
                "SELECT * FROM hotel_list_issues WHERE id=?", (issue_id,)
            ).fetchone()
            if issue is None or issue["status"] != "open":
                raise HotelListError("hotel_list_issue_conflict", "列表问题不存在或已处理")
            batch = connection.execute(
                "SELECT id,status,deleted_at FROM hotel_list_batches WHERE id=?", (issue["batch_id"],)
            ).fetchone()
            if batch is None or batch["deleted_at"] is not None:
                raise HotelListError("hotel_list_issue_conflict", "列表批次不存在或已归档")

            candidate_version_id = None
            if dismissed and property_id is not None:
                raise HotelListError("hotel_list_issue_conflict", "排除候选时不能同时选择物业")
            if issue["issue_kind"] == "property_match" and dismissed:
                if issue["target_kind"] != "candidate":
                    raise HotelListError("hotel_list_issue_conflict", "该物业问题没有可排除的候选")
                candidate_version_id = self._append_rejection_in_connection(
                    connection, issue["target_id"], now=now,
                )
                resolution = dict(resolution)
                resolution.update({"candidate_version_id": candidate_version_id, "reason": "property_unconfirmed"})
            elif issue["issue_kind"] == "property_match" and property_id is None:
                raise HotelListError("hotel_list_issue_conflict", "物业问题需要选择物业或排除候选")
            elif property_id is not None:
                if issue["issue_kind"] != "property_match" or issue["target_kind"] != "candidate":
                    raise HotelListError("hotel_list_issue_conflict", "该问题不接受物业解析")
                candidate_version_id = self._append_resolution_in_connection(
                    connection, issue["target_id"], property_id, now=now,
                )
                resolution = dict(resolution)
                resolution.update({"property_id": property_id, "candidate_version_id": candidate_version_id})

            issue_status = "dismissed" if dismissed else "resolved"
            updated = connection.execute(
                "UPDATE hotel_list_issues SET status=?,resolution_json=?,resolved_at=?,updated_at=? WHERE id=? AND status='open'",
                (issue_status, json.dumps(resolution, ensure_ascii=False, sort_keys=True), now, now, issue_id),
            )
            if updated.rowcount != 1:
                raise HotelListError("hotel_list_issue_conflict", "列表问题不存在或已处理")

            open_issues = connection.execute(
                "SELECT COUNT(*) FROM hotel_list_issues WHERE batch_id=? AND status='open'",
                (issue["batch_id"],),
            ).fetchone()[0]
            failed_slices = connection.execute(
                "SELECT COUNT(*) FROM hotel_list_slices WHERE batch_id=? AND status='failed'",
                (issue["batch_id"],),
            ).fetchone()[0]
            usable_candidates = connection.execute(
                """SELECT COUNT(*) FROM hotel_list_candidates c
                   WHERE c.batch_id=? AND c.status='usable'
                     AND c.version=(SELECT MAX(x.version) FROM hotel_list_candidates x
                                    WHERE x.batch_id=c.batch_id AND x.logical_key=c.logical_key)""",
                (issue["batch_id"],),
            ).fetchone()[0]

            current_status = batch["status"]
            terminal_statuses = {"confirmed", "archived", "recycled"}
            shortlist_job_id = None
            shortlist_job_created = False
            if current_status in terminal_statuses:
                next_status = current_status
            elif current_status == "partial":
                # Partial coverage still requires the existing explicit ack.
                next_status = "partial"
            elif open_issues > 0:
                next_status = "review_required"
            elif failed_slices > 0:
                next_status = "partial"
            elif usable_candidates >= 1:
                # A shortlist job has only been queued at this point.  Keep the
                # batch in the existing processing state until the worker
                # persists a shortlist version; otherwise the web client stops
                # polling while the job is still pending.
                next_status = "processing"
                shortlist_job_id, shortlist_job_created = self.jobs.enqueue_in_connection(
                    connection,
                    JobTargetKind.HOTEL_LIST_BATCH,
                    issue["batch_id"],
                    JobType.HOTEL_LIST_SHORTLIST,
                    max_attempts=self.job_max_attempts,
                )
            else:
                next_status = "failed"

            if next_status != current_status:
                connection.execute(
                    "UPDATE hotel_list_batches SET status=?,updated_at=? WHERE id=?",
                    (next_status, now, issue["batch_id"]),
                )

        return {
            "issue_id": issue_id,
            "issue_status": issue_status,
            "batch_id": issue["batch_id"],
            "batch_status": next_status,
            "open_issue_count": open_issues,
            "failed_slice_count": failed_slices,
            "usable_candidate_count": usable_candidates,
            "shortlist_job_id": shortlist_job_id,
            "shortlist_job_created": shortlist_job_created,
            **({"candidate_version_id": candidate_version_id} if candidate_version_id else {}),
        }

    @staticmethod
    def _append_resolution_in_connection(
        connection, candidate_id: str, property_id: str, *, now: str,
    ) -> str:
        row = connection.execute(
            "SELECT * FROM hotel_list_candidates WHERE id=?", (candidate_id,)
        ).fetchone()
        if row is None:
            raise HotelListError("hotel_list_issue_conflict", "列表酒店候选不存在")
        if connection.execute(
            "SELECT 1 FROM hotel_properties WHERE id=? AND resolution_status='resolved'",
            (property_id,),
        ).fetchone() is None:
            raise HotelListError("hotel_list_issue_conflict", "列表物业尚未解析完成")
        version = connection.execute(
            "SELECT COALESCE(MAX(version),0)+1 FROM hotel_list_candidates WHERE batch_id=? AND logical_key=?",
            (row["batch_id"], row["logical_key"]),
        ).fetchone()[0]
        new_id = str(uuid.uuid4())
        connection.execute(
            """INSERT INTO hotel_list_candidates(
                id,batch_id,logical_key,version,data_json,source_observation_ids_json,
                merge_reason_codes_json,property_id,resolution_status,status,created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                new_id, row["batch_id"], row["logical_key"], version, row["data_json"],
                row["source_observation_ids_json"], row["merge_reason_codes_json"],
                property_id, "resolved", row["status"], now,
            ),
        )
        return new_id

    @staticmethod
    def _append_rejection_in_connection(connection, candidate_id: str, *, now: str) -> str:
        row = connection.execute(
            "SELECT * FROM hotel_list_candidates WHERE id=?", (candidate_id,)
        ).fetchone()
        if row is None:
            raise HotelListError("hotel_list_issue_conflict", "列表酒店候选不存在")
        version = connection.execute(
            "SELECT COALESCE(MAX(version),0)+1 FROM hotel_list_candidates WHERE batch_id=? AND logical_key=?",
            (row["batch_id"], row["logical_key"]),
        ).fetchone()[0]
        new_id = str(uuid.uuid4())
        connection.execute(
            """INSERT INTO hotel_list_candidates(
                id,batch_id,logical_key,version,data_json,source_observation_ids_json,
                merge_reason_codes_json,property_id,resolution_status,status,created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                new_id, row["batch_id"], row["logical_key"], version, row["data_json"],
                row["source_observation_ids_json"], row["merge_reason_codes_json"],
                None, "rejected", "excluded", now,
            ),
        )
        return new_id

    def create_issue(self, batch_id: str, kind: str, target_kind: str, target_id: str, details: dict) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            self._insert_issue(connection, batch_id, kind, target_kind, target_id, details, now)

    def mark_shortlist_failure(
        self,
        batch_id: str,
        code: str,
        message: str,
        *,
        funnel: dict | None = None,
        expected_job_id: str | None = None,
    ) -> bool:
        """Expose a terminal shortlist failure without ever claiming readiness.

        Thin enrichment failures carry their deterministic funnel in the
        existing ``failure_message`` column.  This keeps the recovery path
        append-only and avoids a migration just to persist a small diagnostic
        projection.  Legacy callers continue to receive the original plain
        message when no funnel is supplied.
        """
        now = datetime.now(timezone.utc).isoformat()
        stored_message = message[:500]
        if funnel is not None:
            stored_message = json.dumps(
                {
                    "message": message[:400],
                    "funnel": funnel,
                },
                ensure_ascii=False,
                sort_keys=True,
            )
        with self.database.transaction() as connection:
            updated = connection.execute(
                """UPDATE hotel_list_batches
                   SET status='failed',failure_code=?,failure_message=?,updated_at=?
                   WHERE id=? AND status='processing'
                     AND (
                       NOT EXISTS (SELECT 1 FROM hotel_shortlist_versions WHERE batch_id=?)
                       OR (
                         ? IS NOT NULL AND enrichment_job_id=?
                         AND EXISTS (
                           SELECT 1 FROM jobs j
                            WHERE j.id=? AND j.target_kind='hotel_list_batch'
                              AND j.target_id=? AND j.job_type='hotel_list_shortlist'
                              AND j.status IN ('queued','leased','retry_wait')
                              AND j.cancel_requested=0
                         )
                       )
                     )""",
                (code[:100], stored_message, now, batch_id, batch_id,
                 expected_job_id, expected_job_id, expected_job_id, batch_id),
            )
        return updated.rowcount == 1

    def mark_shortlist_review_required(
        self,
        batch_id: str,
        *,
        code: str,
        message: str,
        expected_job_id: str | None = None,
    ) -> bool:
        """Return a processing shortlist run to actionable human review.

        This is intentionally a narrow transition.  It does not inspect or
        delete historical shortlist versions, including legacy empty versions;
        a later user property resolution can therefore enqueue a fresh run.
        """
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            updated = connection.execute(
                """UPDATE hotel_list_batches
                   SET status='review_required',failure_code=?,failure_message=?,updated_at=?
                   WHERE id=? AND status='processing'
                     AND (
                       NOT EXISTS (SELECT 1 FROM hotel_shortlist_versions WHERE batch_id=?)
                       OR (
                         ? IS NOT NULL AND enrichment_job_id=?
                         AND EXISTS (
                           SELECT 1 FROM jobs j
                            WHERE j.id=? AND j.target_kind='hotel_list_batch'
                              AND j.target_id=? AND j.job_type='hotel_list_shortlist'
                              AND j.status IN ('queued','leased','retry_wait')
                              AND j.cancel_requested=0
                         )
                       )
                     )""",
                (code[:100], message[:500], now, batch_id, batch_id,
                 expected_job_id, expected_job_id, expected_job_id, batch_id),
            )
        return updated.rowcount == 1

    def detail(self, batch_id: str) -> dict:
        with self.database.connect() as connection:
            batch=connection.execute("SELECT * FROM hotel_list_batches WHERE id=? AND deleted_at IS NULL",(batch_id,)).fetchone()
            if batch is None: raise KeyError("hotel list batch not found")
            counts={
                "asset_count":connection.execute("SELECT COUNT(*) FROM hotel_list_assets WHERE batch_id=?",(batch_id,)).fetchone()[0],
                "slice_count":connection.execute("SELECT COUNT(*) FROM hotel_list_slices WHERE batch_id=?",(batch_id,)).fetchone()[0],
                "failed_slice_count":connection.execute("SELECT COUNT(*) FROM hotel_list_slices WHERE batch_id=? AND status='failed'",(batch_id,)).fetchone()[0],
                "observation_count":connection.execute("SELECT COUNT(*) FROM hotel_list_card_observations WHERE batch_id=?",(batch_id,)).fetchone()[0],
            }
            issue_rows=connection.execute("SELECT id,issue_kind,target_kind,target_id,status,details_json,updated_at FROM hotel_list_issues WHERE batch_id=? ORDER BY created_at",(batch_id,)).fetchall()
            issues=[]
            for row in issue_rows:
                issue=dict(row)
                if row["issue_kind"] in {"truncated_card", "tile_failed"} and row["target_kind"] == "slice":
                    source=connection.execute(
                        """SELECT s.id AS slice_id,s.sequence_no AS slice_sequence,
                                  a.sequence_no AS asset_sequence,s.y_start,s.y_end,
                                  s.pixel_width,s.pixel_height
                             FROM hotel_list_slices s
                             JOIN hotel_list_assets a ON a.id=s.asset_id
                            WHERE s.id=? AND s.batch_id=?""",
                        (row["target_id"], batch_id),
                    ).fetchone()
                    if source is not None:
                        names=[]
                        observations=connection.execute(
                            "SELECT data_json FROM hotel_list_card_observations WHERE batch_id=? AND slice_id=? ORDER BY card_order,id",
                            (batch_id, row["target_id"]),
                        ).fetchall()
                        for observation in observations:
                            try:
                                name=json.loads(observation["data_json"]).get("hotel_name")
                            except (TypeError, ValueError, AttributeError):
                                name=None
                            if isinstance(name, str) and name.strip() and name.strip() not in names:
                                names.append(name.strip())
                        issue["source_slice"] = dict(source) | {"candidate_names": names}
                issues.append(issue)
        return dict(batch)|counts|{"issues":issues,"coverage_digest":self.coverage_digest(batch_id)}

    def candidates(self, batch_id: str) -> list[dict]:
        from .hotel_shortlist_repository import HotelShortlistRepository
        return HotelShortlistRepository(self.database).latest_candidates(batch_id)

    def merge_for_batch(self, batch_id: str):
        """Select the legacy or thin projection at the processing boundary."""

        with self.database.connect() as connection:
            row = connection.execute(
                """SELECT s.config_snapshot
                     FROM hotel_list_batches b
                     JOIN hotel_search_sessions s ON s.id=b.session_id
                    WHERE b.id=? AND b.deleted_at IS NULL""",
                (batch_id,),
            ).fetchone()
            if row is None:
                raise KeyError("hotel list batch not found")
            try:
                config = json.loads(row["config_snapshot"] or "{}")
            except (TypeError, ValueError):
                config = {}
            observations = self._observations_for_merge_in_connection(connection, batch_id)
        if config.get("thin_flow_compat") is True:
            return merge_thin_observations(observations)
        return merge_observations(observations)

    @staticmethod
    def _name_digest(rows: list[dict]) -> str:
        payload = [{"logical_key": row["logical_key"], "name": row["name"], "position": row["position"]} for row in rows]
        return sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()

    def thin_names(self, batch_id: str) -> tuple[list[dict], str]:
        with self.database.connect() as connection:
            return self._thin_names_in_connection(connection, batch_id)

    def _thin_names_in_connection(self, connection, batch_id: str) -> tuple[list[dict], str]:
        rows = connection.execute(
                """SELECT logical_key,version,id,data_json,status,resolution_status,property_id
                   FROM hotel_list_candidates c
                   WHERE batch_id=? AND version=(SELECT MAX(x.version) FROM hotel_list_candidates x WHERE x.batch_id=c.batch_id AND x.logical_key=c.logical_key) AND status<>'excluded'
                   ORDER BY COALESCE(json_extract(data_json,'$.first_seen_order'),json_extract(data_json,'$.card_order'),2147483647),logical_key""",
                (batch_id,),
            ).fetchall()
        result = []
        for position, row in enumerate(rows):
            try:
                data = json.loads(row["data_json"])
            except (TypeError, ValueError):
                data = {}
            result.append({
                "id": row["id"], "logical_key": row["logical_key"],
                "name": data.get("hotel_name", row["logical_key"]), "position": position,
                "visible_start_price_minor": data.get("visible_start_price_minor"),
                "distance_text": data.get("distance_text"),
                "opening_signal_text": data.get("opening_signal_text"),
                "status": row["status"], "resolution_status": row["resolution_status"],
            })
        return result, self._name_digest(result)

    def edit_thin_names(self, batch_id: str, names: list[str], *, expected_digest: str) -> tuple[list[dict], str]:
        cleaned = [name.strip() for name in names]
        if not cleaned or len(cleaned) > 100 or any(not name or len(name) > 300 for name in cleaned):
            raise HotelListError("hotel_name_list_invalid", "酒店名称清单不能为空且最多包含 100 项")
        if len({normalize_hotel_name(name) for name in cleaned}) != len(cleaned):
            raise HotelListError("hotel_name_list_invalid", "酒店名称不能重复")
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            batch = connection.execute("SELECT id FROM hotel_list_batches WHERE id=? AND deleted_at IS NULL", (batch_id,)).fetchone()
            if batch is None:
                raise KeyError("hotel list batch not found")
            current_view, actual = self._thin_names_in_connection(connection, batch_id)
            current_rows = connection.execute(
                """SELECT * FROM hotel_list_candidates c WHERE batch_id=? AND status<>'excluded'
                   AND version=(SELECT MAX(x.version) FROM hotel_list_candidates x WHERE x.batch_id=c.batch_id AND x.logical_key=c.logical_key)
                   ORDER BY COALESCE(json_extract(data_json,'$.first_seen_order'),json_extract(data_json,'$.card_order'),2147483647),logical_key""", (batch_id,)
            ).fetchall()
            current = []
            for item, row in zip(current_view, current_rows, strict=True):
                data = json.loads(row["data_json"])
                current.append(item | {"row": row, "data": data})
            if actual != expected_digest:
                raise HotelListError("hotel_name_list_conflict", "名称清单已变化，请刷新后重试")
            if [item["name"] for item in current] == cleaned:
                return current_view, actual
            # Any edit invalidates the prior confirmation; enrichment may only
            # consume the next explicitly confirmed digest.
            connection.execute(
                "UPDATE hotel_list_batches SET name_confirmation_hash=NULL,enrichment_digest=NULL,enrichment_job_id=NULL,updated_at=? WHERE id=?",
                (now, batch_id),
            )
            # An old enrichment worker may already be leased.  Prevent queued
            # work from being picked up and request cooperative cancellation
            # from leased work; a leased job must remain leased until its
            # worker calls JobRepository.fail, just like request_cancel.
            connection.execute(
                """UPDATE jobs
                      SET cancel_requested=1,
                          status=CASE WHEN status IN ('queued','retry_wait') THEN 'cancelled' ELSE status END,
                          updated_at=?
                    WHERE target_kind='hotel_list_batch' AND target_id=?
                      AND job_type='hotel_list_shortlist'
                      AND status IN ('queued','retry_wait','leased')""",
                (now, batch_id),
            )
            existing_by_name = {normalize_hotel_name(item["name"]): item for item in current}
            for position, name in enumerate(cleaned):
                old = existing_by_name.get(normalize_hotel_name(name))
                logical_key = old["logical_key"] if old else f"user:{position}:{normalize_hotel_name(name)}"
                data = dict(old["data"]) if old else {"hotel_name": name}
                data["hotel_name"] = name
                data["first_seen_order"] = position
                base = old["row"] if old else None
                version = (connection.execute("SELECT COALESCE(MAX(version),0)+1 FROM hotel_list_candidates WHERE batch_id=? AND logical_key=?", (batch_id, logical_key)).fetchone()[0])
                connection.execute(
                    "INSERT INTO hotel_list_candidates(id,batch_id,logical_key,version,data_json,source_observation_ids_json,merge_reason_codes_json,property_id,resolution_status,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (str(uuid.uuid4()), batch_id, logical_key, version, json.dumps(data, ensure_ascii=False, sort_keys=True), base["source_observation_ids_json"] if base else "[]", json.dumps(["thin_user_name_edit"], ensure_ascii=False), None, "unresolved", "usable", now),
                )
            keep = {normalize_hotel_name(name) for name in cleaned}
            for old in current:
                if normalize_hotel_name(old["name"]) not in keep:
                    version = connection.execute("SELECT COALESCE(MAX(version),0)+1 FROM hotel_list_candidates WHERE batch_id=? AND logical_key=?", (batch_id, old["logical_key"])).fetchone()[0]
                    connection.execute(
                        "INSERT INTO hotel_list_candidates(id,batch_id,logical_key,version,data_json,source_observation_ids_json,merge_reason_codes_json,property_id,resolution_status,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (str(uuid.uuid4()), batch_id, old["logical_key"], version, old["row"]["data_json"], old["row"]["source_observation_ids_json"], json.dumps(["thin_user_name_delete"], ensure_ascii=False), None, "unresolved", "excluded", now),
                    )
        return self.thin_names(batch_id)

    @staticmethod
    def _promote_thin_names_in_connection(connection, batch_id: str, *, now: str) -> int:
        """Append usable candidate versions for every confirmed name.

        Candidate rows and extraction artifacts are immutable.  Promotion is
        therefore represented as a new candidate version and is a no-op once
        the latest version is already usable.  The helper is shared by the
        ordinary confirmation and the explicit recovery retry so a replay
        cannot multiply candidate versions.
        """
        current_rows = connection.execute(
            """SELECT logical_key,data_json,source_observation_ids_json,
                              merge_reason_codes_json,property_id,resolution_status,status
                         FROM hotel_list_candidates c
                        WHERE c.batch_id=? AND c.status<>'excluded'
                          AND c.version=(SELECT MAX(x.version)
                                           FROM hotel_list_candidates x
                                          WHERE x.batch_id=c.batch_id
                                            AND x.logical_key=c.logical_key)""",
            (batch_id,),
        ).fetchall()
        promoted = 0
        for candidate in current_rows:
            if candidate["status"] == "usable":
                continue
            try:
                reasons = json.loads(candidate["merge_reason_codes_json"] or "[]")
            except (TypeError, ValueError):
                reasons = []
            if not isinstance(reasons, list):
                reasons = []
            if "thin_name_confirmed" not in reasons:
                reasons.append("thin_name_confirmed")
            next_version = connection.execute(
                """SELECT COALESCE(MAX(version),0)+1
                         FROM hotel_list_candidates
                        WHERE batch_id=? AND logical_key=?""",
                (batch_id, candidate["logical_key"]),
            ).fetchone()[0]
            connection.execute(
                """INSERT INTO hotel_list_candidates(
                              id,batch_id,logical_key,version,data_json,
                              source_observation_ids_json,merge_reason_codes_json,
                              property_id,resolution_status,status,created_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    str(uuid.uuid4()), batch_id, candidate["logical_key"],
                    next_version, candidate["data_json"],
                    candidate["source_observation_ids_json"],
                    json.dumps(reasons, ensure_ascii=False, sort_keys=True),
                    candidate["property_id"], candidate["resolution_status"],
                    "usable", now,
                ),
            )
            promoted += 1
        return promoted

    def retry_thin_enrichment(
        self,
        batch_id: str,
        *,
        expected_digest: str,
        idempotency_key_hash: str,
    ) -> tuple[str, str, bool]:
        """Force one thin enrichment retry for an already-confirmed digest.

        Normal name confirmation intentionally reuses a successful same-digest
        run.  This narrow operation is the recovery escape hatch for a run
        produced by an older worker: it creates a fresh shortlist job even
        when the digest and historical version are unchanged.  The retry job
        id is deterministically derived from the request hash, so the
        existing jobs table supplies strict replay identity without
        overloading error fields or adding a migration.
        """
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            names, digest = self._thin_names_in_connection(connection, batch_id)
            if not names:
                raise HotelListError("hotel_name_list_invalid", "至少需要一个酒店名称")
            if digest != expected_digest:
                raise HotelListError("hotel_name_list_conflict", "名称清单已变化，请刷新后重试")
            retry_job_id = "thin-retry-" + sha256(
                f"{batch_id}:{digest}:{idempotency_key_hash}".encode("utf-8")
            ).hexdigest()
            row = connection.execute(
                """SELECT b.status,b.name_confirmation_hash,b.enrichment_digest,
                          b.enrichment_job_id,s.config_snapshot,
                          s.trip_version_id,t.current_version_id
                     FROM hotel_list_batches b
                     JOIN hotel_search_sessions s ON s.id=b.session_id
                     JOIN trips t ON t.id=s.trip_id
                    WHERE b.id=? AND b.deleted_at IS NULL""",
                (batch_id,),
            ).fetchone()
            if row is None:
                raise KeyError("hotel list batch not found")
            try:
                thin = bool(json.loads(row["config_snapshot"] or "{}").get("thin_flow_compat"))
            except (TypeError, ValueError):
                thin = False
            if not thin:
                raise HotelListError("hotel_name_list_not_thin", "该酒店列表不属于薄流程")
            if not row["name_confirmation_hash"] or row["name_confirmation_hash"] != digest:
                raise HotelListError("thin_names_not_confirmed", "酒店名称尚未确认")
            if row["current_version_id"] != row["trip_version_id"]:
                raise HotelListError("thin_enrichment_stale", "酒店流程绑定的行程版本已过期")

            # A selected final hotel or a generated TripVersion makes the
            # input intentionally immutable.  The old shortlist itself is
            # historical and can be superseded; a final choice cannot.
            finalized = connection.execute(
                """SELECT 1
                     FROM hotel_shortlist_confirmations c
                     JOIN hotel_shortlist_versions v ON v.id=c.shortlist_version_id
                    WHERE v.batch_id=?
                      AND (c.selected_candidate_id IS NOT NULL
                           OR c.result_trip_version_id IS NOT NULL)
                    LIMIT 1""",
                (batch_id,),
            ).fetchone()
            if finalized is not None:
                raise HotelListError("thin_enrichment_finalized", "最终酒店或行程已经确认，不能重试酒店核查")

            # Replaying the same explicit request is a no-write operation in
            # every terminal or active state because its job id is stable.
            prior = connection.execute(
                "SELECT id FROM jobs WHERE id=? AND target_kind='hotel_list_batch' AND target_id=? AND job_type='hotel_list_shortlist'",
                (retry_job_id, batch_id),
            ).fetchone()
            if prior is not None:
                return digest, retry_job_id, True

            active = connection.execute(
                """SELECT id,status,error_code,error_message
                     FROM jobs
                    WHERE target_kind='hotel_list_batch' AND target_id=?
                      AND job_type='hotel_list_shortlist'
                      AND status IN ('queued','leased','retry_wait')
                      AND cancel_requested=0
                    ORDER BY created_at DESC LIMIT 1""",
                (batch_id,),
            ).fetchone()
            if active is not None:
                # A normal confirmation job is already doing the same provider
                # work; do not create a duplicate active job underneath it.
                return digest, active["id"], True

            self._promote_thin_names_in_connection(connection, batch_id, now=now)
            job_id, _created = self.jobs.enqueue_in_connection(
                connection, JobTargetKind.HOTEL_LIST_BATCH, batch_id,
                JobType.HOTEL_LIST_SHORTLIST, max_attempts=self.job_max_attempts,
                job_id=retry_job_id,
            )
            connection.execute(
                """UPDATE hotel_list_batches
                      SET name_confirmation_hash=?,enrichment_digest=?,
                          enrichment_job_id=?,status='processing',
                          failure_code=NULL,failure_message=NULL,updated_at=?
                    WHERE id=?""",
                (digest, digest, job_id, now, batch_id),
            )
        return digest, job_id, False

    def confirm_thin_names(self, batch_id: str, *, expected_digest: str) -> tuple[str, bool]:
        with self.database.transaction() as connection:
            names, digest = self._thin_names_in_connection(connection, batch_id)
            if not names:
                raise HotelListError("hotel_name_list_invalid", "至少需要一个酒店名称")
            if digest != expected_digest:
                raise HotelListError("hotel_name_list_conflict", "名称清单已变化，请刷新后重试")
            now = datetime.now(timezone.utc).isoformat()
            row = connection.execute(
                """SELECT b.status,b.name_confirmation_hash,b.enrichment_digest,b.enrichment_job_id,
                          s.config_snapshot
                     FROM hotel_list_batches b
                     JOIN hotel_search_sessions s ON s.id=b.session_id
                    WHERE b.id=? AND b.deleted_at IS NULL""",
                (batch_id,),
            ).fetchone()
            if row is None:
                raise KeyError("hotel list batch not found")
            try:
                thin = bool(json.loads(row["config_snapshot"] or "{}").get("thin_flow_compat"))
            except (TypeError, ValueError):
                thin = False
            if not thin:
                raise HotelListError("hotel_name_list_not_thin", "该酒店列表不属于薄流程")
            # Thin flow confirmation is also the explicit completeness gate.
            # Legacy extraction classifies cards with missing optional evidence
            # as ``issue``; promote those immutable rows exactly once.
            self._promote_thin_names_in_connection(connection, batch_id, now=now)
            # A confirmation written by increment A predates the enrichment
            # columns.  It is not a completed B run and must be adopted by B.
            # A same-digest active/succeeded job is a safe replay; failed or
            # cancelled jobs are deliberately requeued with the same digest.
            existing_job = None
            if row["enrichment_digest"] == digest and row["enrichment_job_id"]:
                existing_job = connection.execute(
                    "SELECT id,status FROM jobs WHERE id=? AND target_kind='hotel_list_batch' AND target_id=? AND job_type='hotel_list_shortlist'",
                    (row["enrichment_job_id"], batch_id),
                ).fetchone()
                if existing_job is not None and existing_job["status"] in {"queued", "leased", "retry_wait"}:
                    return digest, True
                if existing_job is not None and existing_job["status"] == "succeeded" and row["status"] == "shortlist_ready":
                    return digest, True
            job_id, _ = self.jobs.enqueue_in_connection(
                connection, JobTargetKind.HOTEL_LIST_BATCH, batch_id,
                JobType.HOTEL_LIST_SHORTLIST, max_attempts=self.job_max_attempts,
            )
            connection.execute(
                "UPDATE hotel_list_batches SET name_confirmation_hash=?,enrichment_digest=?,enrichment_job_id=?,status='processing',failure_code=NULL,failure_message=NULL,updated_at=? WHERE id=?",
                (digest, digest, job_id, now, batch_id),
            )
        return digest, False

    def asset_path(self, batch_id: str, asset_id: str):
        with self.database.connect() as connection:
            row=connection.execute("SELECT relative_path,mime_type FROM hotel_list_assets WHERE id=? AND batch_id=?",(asset_id,batch_id)).fetchone()
        if row is None: raise KeyError("hotel list asset not found")
        path=(self.storage.root/row["relative_path"]).resolve()
        if not path.is_relative_to(self.storage.root) or not path.is_file(): raise KeyError("hotel list asset not found")
        return path,row["mime_type"]

    def slice_image(self, batch_id: str, slice_id: str) -> bytes:
        """Return one reconstructed PNG only when the slice belongs to batch_id.

        The relationship check happens before rebuilding so a guessed slice id
        cannot be used to access an asset from another batch.  ``rebuild_slice``
        performs the existing path containment and source-hash checks.
        """
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT 1 FROM hotel_list_slices WHERE id=? AND batch_id=?",
                (slice_id, batch_id),
            ).fetchone()
        if row is None:
            raise KeyError("hotel list slice not found")
        return self.rebuild_slice(slice_id)

    def coverage_digest(self,batch_id:str) -> str:
        with self.database.connect() as connection:
            candidates=[tuple(row) for row in connection.execute("""SELECT logical_key,version,id,status FROM hotel_list_candidates c WHERE batch_id=? AND version=(SELECT MAX(x.version) FROM hotel_list_candidates x WHERE x.batch_id=c.batch_id AND x.logical_key=c.logical_key) ORDER BY logical_key""",(batch_id,))]
            issues=[tuple(row) for row in connection.execute("SELECT id,issue_kind,target_kind,target_id,updated_at FROM hotel_list_issues WHERE batch_id=? AND status='open' ORDER BY id",(batch_id,))]
        return sha256(json.dumps({"candidates":candidates,"issues":issues},ensure_ascii=False,sort_keys=True,separators=(",",":")).encode()).hexdigest()

    def accept_partial(self, batch_id: str, digest: str) -> bool:
        now=datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            row=connection.execute("SELECT status,partial_ack_hash FROM hotel_list_batches WHERE id=?",(batch_id,)).fetchone()
            if row is None: raise KeyError("hotel list batch not found")
            if row["status"] != "partial": raise HotelListError("hotel_list_partial_ack_required","只有 partial 批次可以确认覆盖风险")
            current=self.coverage_digest(batch_id)
            if digest!=current: raise HotelListError("hotel_list_issue_conflict","列表候选或问题已变化，请刷新")
            usable=connection.execute("""SELECT COUNT(*) FROM hotel_list_candidates c WHERE batch_id=? AND status='usable' AND version=(SELECT MAX(x.version) FROM hotel_list_candidates x WHERE x.batch_id=c.batch_id AND x.logical_key=c.logical_key)""",(batch_id,)).fetchone()[0]
            if usable<5: raise HotelListError("hotel_list_partial_ack_required","可用候选不足五家")
            if row["partial_ack_hash"]==current: return False
            connection.execute("UPDATE hotel_list_batches SET partial_ack_hash=?,updated_at=? WHERE id=?",(digest,now,batch_id))
            self.jobs.enqueue_in_connection(connection,JobTargetKind.HOTEL_LIST_BATCH,batch_id,JobType.HOTEL_LIST_SHORTLIST,max_attempts=self.job_max_attempts)
        return True

    @staticmethod
    def _insert_issue(connection, batch_id: str, kind: str, target_kind: str, target_id: str, details: dict, now: str) -> None:
        existing = connection.execute("SELECT 1 FROM hotel_list_issues WHERE batch_id=? AND issue_kind=? AND target_kind=? AND target_id=? AND status='open'", (batch_id, kind, target_kind, target_id)).fetchone()
        if existing is None:
            connection.execute(
                "INSERT INTO hotel_list_issues(id,batch_id,issue_kind,target_kind,target_id,details_json,status,created_at,updated_at) VALUES(?,?,?,?,?,?,'open',?,?)",
                (str(uuid.uuid4()), batch_id, kind, target_kind, target_id, json.dumps(details, ensure_ascii=False, sort_keys=True), now, now),
            )
