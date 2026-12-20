"""Atomic M3 mobile intake over the existing knowledge/hotel repositories."""

import base64
import binascii
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
import uuid

from pydantic import ValidationError

from ..config import Settings
from ..db import Database, DatabaseError
from ..models.mobile_inbox import (
    MAX_IMAGE_BYTES,
    MAX_IMAGE_PIXELS,
    MAX_IMAGE_COUNT,
    MAX_HOTEL_IMAGE_COUNT,
    MAX_MANIFEST_BYTES,
    MAX_RAW_BODY_BYTES,
    MAX_TOTAL_IMAGE_BYTES,
    MobileInboxDraftStatus,
    MobileInboxHotelTarget,
    MobileInboxImageLimits,
    MobileInboxManifest,
    MobileInboxOptions,
    MobileInboxReceipt,
    MobileInboxSubmission,
)
from ..models.jobs import JobTargetKind, JobType
from ..repositories.hotel_list_repository import (
    HotelListError,
    HotelListRepository,
    PreparedHotelListImages,
)
from ..repositories.knowledge_item_repository import (
    KnowledgeItemRepository,
    PreparedKnowledgeItem,
)
from ..repositories.mobile_notebook_repository import parse_json_no_duplicates
from ..services.hotel_thin_flow import HotelThinFlowService, STRATEGY_LABELS
from ..storage.image_storage import ImageStorageError, ImageUpload


class MobileInboxError(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class MobileInboxStoredInvalid(MobileInboxError):
    """A persisted receipt failed integrity validation and must surface as 500."""


class MobileInboxRepository:
    def __init__(
        self,
        database: Database,
        settings: Settings,
        *,
        server_id: str,
        knowledge_items: KnowledgeItemRepository,
        hotel_lists: HotelListRepository,
    ) -> None:
        self.database = database
        self.settings = settings
        self.server_id = server_id
        self.knowledge_items = knowledge_items
        self.hotel_lists = hotel_lists

    def options(self) -> MobileInboxOptions:
        knowledge_storage = self.knowledge_items.storage
        hotel_storage = self.hotel_lists.storage
        hotel_enabled = bool(
            self.settings.hotel_thin_flow_enabled
            and self.settings.hotel_list_enabled
            and self.settings.hotel_enable_image_upload
        )
        targets = self._hotel_targets() if hotel_enabled else []
        return MobileInboxOptions(
            schema_version=1,
            server_id=self.server_id,
            knowledge_images_enabled=self.settings.knowledge_enable_image_upload,
            hotel_images_enabled=hotel_enabled,
            knowledge_limits=MobileInboxImageLimits(
                max_count=min(MAX_IMAGE_COUNT, knowledge_storage.max_count),
                max_bytes=min(MAX_IMAGE_BYTES, knowledge_storage.max_bytes),
                max_pixels=min(MAX_IMAGE_PIXELS, knowledge_storage.max_pixels),
                max_total_bytes=min(MAX_TOTAL_IMAGE_BYTES, knowledge_storage.quota_bytes),
            ),
            hotel_limits=MobileInboxImageLimits(
                max_count=min(MAX_HOTEL_IMAGE_COUNT, hotel_storage.max_count),
                max_bytes=min(MAX_IMAGE_BYTES, hotel_storage.max_bytes),
                max_pixels=min(MAX_IMAGE_PIXELS, hotel_storage.max_pixels),
                max_total_bytes=min(MAX_TOTAL_IMAGE_BYTES, hotel_storage.quota_bytes),
            ),
            hotel_targets=targets,
        )

    def _hotel_targets(self) -> list[MobileInboxHotelTarget]:
        with closing(self.database.connect()) as connection:
            rows = connection.execute(
                """SELECT s.id AS session_id,s.trip_id,s.trip_version_id,s.plan_hash,
                          s.status,t.city,a.id AS area_id,a.name AS area_name,a.metrics_json
                     FROM hotel_search_sessions s
                     JOIN trips t ON t.id=s.trip_id AND t.current_version_id=s.trip_version_id
                     JOIN hotel_recommended_areas a
                       ON a.session_id=s.id AND a.selection_status='accepted'
                    WHERE s.status IN ('ready','partial')
                      AND NOT EXISTS (
                          SELECT 1 FROM hotel_list_batches b
                           WHERE b.session_id=s.id AND b.purpose='main'
                             AND b.status<>'recycled' AND b.deleted_at IS NULL
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM hotel_shortlist_confirmations c
                          JOIN hotel_shortlist_versions v ON v.id=c.shortlist_version_id
                          JOIN hotel_list_batches b ON b.id=v.batch_id
                           WHERE b.session_id=s.id
                             AND (c.selected_candidate_id IS NOT NULL
                                  OR c.result_trip_version_id IS NOT NULL)
                      )
                    ORDER BY s.updated_at DESC,s.created_at DESC,s.id
                    LIMIT 100"""
            ).fetchall()
            result: list[MobileInboxHotelTarget] = []
            seen: set[str] = set()
            for row in rows:
                session_id = row["session_id"]
                if session_id in seen:
                    continue
                seen.add(session_id)
                try:
                    accepted_context = HotelThinFlowService.list_context_in_connection(
                        connection, session_id
                    )
                except Exception:
                    # Invalid/corrupt or ambiguous sessions are not offered as
                    # selectable targets; intake itself returns a safe stale error.
                    continue
                if accepted_context.accepted_area_ids != [row["area_id"]]:
                    continue
                context_hash = sha256(accepted_context.model_dump_json().encode("utf-8")).hexdigest()
                try:
                    metrics = json.loads(row["metrics_json"] or "{}")
                except (TypeError, ValueError):
                    metrics = {}
                strategy_kind = metrics.get("strategy_kind")
                strategy_label = metrics.get("strategy_label") or STRATEGY_LABELS.get(
                    strategy_kind, "已选住宿区域"
                )
                result.append(
                    MobileInboxHotelTarget(
                        session_id=session_id,
                        trip_id=row["trip_id"],
                        trip_version_id=row["trip_version_id"],
                        plan_hash=row["plan_hash"],
                        area_id=row["area_id"],
                        context_hash=context_hash,
                        city=row["city"],
                        area_name=row["area_name"],
                        strategy_label=strategy_label,
                    )
                )
                if len(result) == 50:
                    break
        return result

    def submit(
        self, *, token_hash: str, raw_body: bytes, expected_draft_id: str
    ) -> MobileInboxReceipt:
        submission, manifest, uploads = self._parse_submission(raw_body)
        if str(manifest.draft_id) != expected_draft_id:
            raise MobileInboxError("mobile_inbox_invalid")
        manifest_json_bytes = submission.manifest_json.encode("utf-8")
        manifest_hash = sha256(manifest_json_bytes).hexdigest()
        if manifest_hash != submission.manifest_sha256:
            raise MobileInboxError("mobile_inbox_invalid")
        if str(manifest.server_id) != self.server_id:
            raise MobileInboxError("mobile_server_mismatch")

        with self.database.transaction() as connection:
            server_id = self._validate_mobile_session_in_connection(connection, token_hash)
            if server_id != self.server_id:
                raise MobileInboxError("mobile_server_mismatch")
            existing = connection.execute(
                "SELECT * FROM mobile_inbox_receipts WHERE draft_id=?",
                (str(manifest.draft_id),),
            ).fetchone()
            if existing is not None:
                if (
                    existing["server_id"] != server_id
                    or existing["manifest_sha256"] != manifest_hash
                    or existing["manifest_json"] != submission.manifest_json
                ):
                    raise MobileInboxError("mobile_inbox_conflict")
                return self._receipt_from_row(existing, expected_server_id=server_id)

        # A persisted submission wins over current feature flags, quotas, and
        # hotel context. This is the lost-response recovery path and must not
        # recreate its target/job after later configuration or target changes.
        prepared_knowledge: PreparedKnowledgeItem | None = None
        prepared_hotel: PreparedHotelListImages | None = None
        if manifest.purpose == "knowledge_text":
            assert manifest.knowledge is not None and manifest.text is not None
            prepared_knowledge = self.knowledge_items.prepare_text(
                manifest.text,
                city_hint=manifest.knowledge.city_hint,
                source_url=manifest.knowledge.source_url,
                user_note=manifest.knowledge.user_note,
            )
        elif manifest.purpose == "knowledge_images":
            if not self.settings.knowledge_enable_image_upload:
                raise MobileInboxError("mobile_inbox_disabled")
            assert manifest.knowledge is not None
            try:
                prepared_knowledge = self.knowledge_items.prepare_images(
                    uploads,
                    city_hint=manifest.knowledge.city_hint,
                    source_url=manifest.knowledge.source_url,
                    user_note=manifest.knowledge.user_note,
                )
                self._match_validated_images(manifest, prepared_knowledge.images or [])
            except ImageStorageError as exc:
                self._raise_image_storage_error(exc)
        else:
            if not (
                self.settings.hotel_thin_flow_enabled
                and self.settings.hotel_list_enabled
                and self.settings.hotel_enable_image_upload
            ):
                raise MobileInboxError("mobile_inbox_disabled")
            try:
                raw_images = self.hotel_lists.storage.validate_uploads(uploads)
                self._match_validated_images(manifest, raw_images)
                prepared_hotel = self.hotel_lists.prepare_thin_images(uploads)
            except ImageStorageError as exc:
                self._raise_image_storage_error(exc)
            except HotelListError:
                raise MobileInboxError("mobile_inbox_invalid") from None

        try:
            with self.database.transaction() as connection:
                server_id = self._validate_mobile_session_in_connection(connection, token_hash)
                if server_id != self.server_id:
                    raise MobileInboxError("mobile_server_mismatch")
                existing = connection.execute(
                    "SELECT * FROM mobile_inbox_receipts WHERE draft_id=?",
                    (str(manifest.draft_id),),
                ).fetchone()
                if existing is not None:
                    if (
                        existing["server_id"] != server_id
                        or existing["manifest_sha256"] != manifest_hash
                        or existing["manifest_json"] != submission.manifest_json
                    ):
                        raise MobileInboxError("mobile_inbox_conflict")
                    return self._receipt_from_row(existing, expected_server_id=server_id)

                if manifest.purpose in {"knowledge_text", "knowledge_images"}:
                    assert prepared_knowledge is not None
                    if prepared_knowledge.input_type == "text":
                        created = self.knowledge_items.create_text_in_connection(
                            connection, prepared_knowledge
                        )
                    else:
                        created = self.knowledge_items.create_images_in_connection(
                            connection, prepared_knowledge
                        )
                    target_kind = JobTargetKind.KNOWLEDGE_ITEM.value
                    target_id = created.item_id
                    initial_job_id = created.initial_job_id
                else:
                    assert manifest.hotel is not None and prepared_hotel is not None
                    context = self._validate_hotel_manifest_in_connection(
                        connection, manifest
                    )
                    created_hotel = self.hotel_lists.create_thin_images_in_connection(
                        connection,
                        str(manifest.hotel.session_id),
                        prepared_hotel,
                        context=context,
                        source_platform=manifest.hotel.source_platform,
                        captured_at=manifest.hotel.captured_at,
                    )
                    target_kind = JobTargetKind.HOTEL_LIST_BATCH.value
                    target_id = created_hotel.batch_id
                    initial_job_id = created_hotel.initial_job_id

                if not initial_job_id:
                    raise MobileInboxError("mobile_inbox_invalid")
                self._validate_initial_job_in_connection(
                    connection, initial_job_id, target_kind, target_id, manifest.purpose
                )
                receipt_id = str(uuid.uuid4())
                received_at = datetime.now(timezone.utc).isoformat()
                connection.execute(
                    """INSERT INTO mobile_inbox_receipts(
                           draft_id,server_id,manifest_json,manifest_sha256,receipt_id,
                           purpose,target_kind,target_id,initial_job_id,received_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (
                        str(manifest.draft_id), server_id, submission.manifest_json,
                        manifest_hash, receipt_id, manifest.purpose, target_kind,
                        target_id, initial_job_id, received_at,
                    ),
                )
                row = connection.execute(
                    "SELECT * FROM mobile_inbox_receipts WHERE draft_id=?",
                    (str(manifest.draft_id),),
                ).fetchone()
                if row is None:
                    raise MobileInboxError("mobile_inbox_invalid")
                return self._receipt_from_row(row, expected_server_id=server_id)
        except MobileInboxError:
            self._cleanup_prepared(prepared_knowledge, prepared_hotel)
            raise
        except ImageStorageError as exc:
            self._cleanup_prepared(prepared_knowledge, prepared_hotel)
            self._raise_image_storage_error(exc)
        except DatabaseError:
            receipt, conclusive = self._receipt_after_ambiguous_commit(
                str(manifest.draft_id), expected_server_id=self.server_id,
                expected_manifest_hash=manifest_hash,
            )
            if receipt is not None:
                return receipt
            if conclusive:
                self._cleanup_prepared(prepared_knowledge, prepared_hotel)
            raise
        except Exception:
            # Application/domain exceptions roll back before leaving the
            # transaction manager; only a DatabaseError has ambiguous commit
            # semantics and gets a receipt lookup above.
            self._cleanup_prepared(prepared_knowledge, prepared_hotel)
            raise

    @staticmethod
    def _raise_image_storage_error(exc: ImageStorageError) -> None:
        if exc.code in {
            "image_too_large", "image_pixels_exceeded", "image_count_exceeded",
            "image_total_too_large", "storage_quota_exceeded",
        }:
            raise MobileInboxError("mobile_inbox_too_large") from None
        raise MobileInboxError("mobile_inbox_invalid") from None

    @staticmethod
    def _parse_submission(raw_body: bytes) -> tuple[MobileInboxSubmission, MobileInboxManifest, list[ImageUpload]]:
        if len(raw_body) > MAX_RAW_BODY_BYTES:
            raise MobileInboxError("mobile_inbox_too_large")
        try:
            value = parse_json_no_duplicates(raw_body.decode("utf-8"))
            submission = MobileInboxSubmission.model_validate(value)
            manifest_bytes = submission.manifest_json.encode("utf-8")
            if len(manifest_bytes) > MAX_MANIFEST_BYTES:
                raise ValueError("manifest_too_large")
            if sha256(manifest_bytes).hexdigest() != submission.manifest_sha256:
                raise ValueError("manifest_hash_mismatch")
            manifest = MobileInboxManifest.model_validate(
                parse_json_no_duplicates(submission.manifest_json)
            )
            uploads: list[ImageUpload] = []
            if len(submission.images) != len(manifest.images):
                raise ValueError("image_count_mismatch")
            total_bytes = 0
            for request_image, image_meta in zip(submission.images, manifest.images, strict=True):
                if request_image.asset_id != image_meta.asset_id:
                    raise ValueError("asset_order_mismatch")
                try:
                    encoded = request_image.data_base64
                    image_bytes = base64.b64decode(encoded, validate=True)
                except (binascii.Error, ValueError):
                    raise ValueError("base64_invalid") from None
                if base64.b64encode(image_bytes).decode("ascii") != request_image.data_base64:
                    raise ValueError("base64_noncanonical")
                total_bytes += len(image_bytes)
                if total_bytes > MAX_TOTAL_IMAGE_BYTES:
                    raise OverflowError("image_total_too_large")
                if (
                    len(image_bytes) != image_meta.byte_size
                    or sha256(image_bytes).hexdigest() != image_meta.sha256
                ):
                    raise ValueError("image_hash_or_size_mismatch")
                uploads.append(ImageUpload(image_bytes, image_meta.mime_type))
            if manifest.purpose == "knowledge_text" and submission.images:
                raise ValueError("text_submission_has_images")
            return submission, manifest, uploads
        except OverflowError:
            raise MobileInboxError("mobile_inbox_too_large") from None
        except ValidationError as exc:
            if MobileInboxRepository._validation_is_too_large(exc):
                raise MobileInboxError("mobile_inbox_too_large") from None
            raise MobileInboxError("mobile_inbox_invalid") from None
        except (UnicodeDecodeError, ValueError, TypeError, RecursionError, binascii.Error):
            raise MobileInboxError("mobile_inbox_invalid") from None

    @staticmethod
    def _validation_is_too_large(exc: ValidationError) -> bool:
        for error in exc.errors():
            message = str(error.get("msg", "")).casefold()
            kind = str(error.get("type", "")).casefold()
            location = error.get("loc", ())
            if any(token in message for token in (
                "too_large", "exceeded", "pixels_exceeded", "image_total",
            )):
                return True
            if "too_long" in kind or "string_too_long" in kind:
                return True
            if "less_than_equal" in kind and "byte_size" in location:
                return True
            if "too_long" in kind and "images" in location:
                return True
        return False

    @staticmethod
    def _match_validated_images(manifest: MobileInboxManifest, images) -> None:
        if len(images) != len(manifest.images):
            raise MobileInboxError("mobile_inbox_invalid")
        total = 0
        for expected, actual in zip(manifest.images, images, strict=True):
            total += actual.byte_size
            if total > MAX_TOTAL_IMAGE_BYTES:
                raise MobileInboxError("mobile_inbox_too_large")
            if (
                actual.sha256 != expected.sha256
                or actual.byte_size != expected.byte_size
                or actual.mime_type != expected.mime_type
                or actual.pixel_width != expected.pixel_width
                or actual.pixel_height != expected.pixel_height
            ):
                raise MobileInboxError("mobile_inbox_invalid")

    def _validate_mobile_session_in_connection(self, connection, token_hash: str) -> str:
        now = datetime.now(timezone.utc)
        row = connection.execute(
            "SELECT expires_at FROM sessions WHERE token_hash=?", (token_hash,)
        ).fetchone()
        if row is None or row["expires_at"] <= now.isoformat():
            raise MobileInboxError("mobile_session_invalid")
        connection.execute(
            "UPDATE sessions SET last_seen_at=? WHERE token_hash=?",
            (now.isoformat(), token_hash),
        )
        identity = connection.execute(
            "SELECT server_id FROM server_identity WHERE id=1"
        ).fetchone()
        if identity is None:
            raise MobileInboxError("mobile_inbox_invalid")
        return str(identity["server_id"])

    @staticmethod
    def _validate_hotel_manifest_in_connection(connection, manifest: MobileInboxManifest):
        hotel = manifest.hotel
        assert hotel is not None
        try:
            context = HotelThinFlowService.list_context_in_connection(
                connection, str(hotel.session_id)
            )
        except Exception:
            raise MobileInboxError("mobile_inbox_context_stale") from None
        session = connection.execute(
            """SELECT trip_id,trip_version_id,plan_hash FROM hotel_search_sessions WHERE id=?""",
            (str(hotel.session_id),),
        ).fetchone()
        accepted_context_hashes = {
            sha256(context.model_dump_json().encode("utf-8")).hexdigest(),
        }
        if context.ranking_preference == "balanced":
            # An unsubmitted M3 draft from before the independent preference
            # field used the same accepted-area context without this key.
            # Accept that exact legacy hash, but keep all other context fields
            # bound to today's snapshot and still persist the new default.
            accepted_context_hashes.add(sha256(
                context.model_dump_json(exclude={"ranking_preference"}).encode("utf-8")
            ).hexdigest())
        if (
            session is None
            or session["trip_id"] != str(hotel.trip_id)
            or session["trip_version_id"] != str(hotel.trip_version_id)
            or session["plan_hash"] != hotel.plan_hash
            or context.accepted_area_ids != [str(hotel.area_id)]
            or hotel.context_hash not in accepted_context_hashes
        ):
            raise MobileInboxError("mobile_inbox_context_stale")
        occupied = connection.execute(
            """SELECT 1 FROM hotel_list_batches
                 WHERE session_id=? AND purpose='main'
                   AND status<>'recycled' AND deleted_at IS NULL LIMIT 1""",
            (str(hotel.session_id),),
        ).fetchone()
        finalized = connection.execute(
            """SELECT 1
                 FROM hotel_shortlist_confirmations c
                 JOIN hotel_shortlist_versions v ON v.id=c.shortlist_version_id
                 JOIN hotel_list_batches b ON b.id=v.batch_id
                WHERE b.session_id=?
                  AND (c.selected_candidate_id IS NOT NULL
                       OR c.result_trip_version_id IS NOT NULL)
                LIMIT 1""",
            (str(hotel.session_id),),
        ).fetchone()
        if occupied is not None or finalized is not None:
            raise MobileInboxError("mobile_inbox_context_stale")
        return context

    @staticmethod
    def _validate_initial_job_in_connection(
        connection, job_id: str, target_kind: str, target_id: str, purpose: str
    ) -> None:
        expected_job_type = (
            JobType.KNOWLEDGE_EXTRACT.value
            if purpose == "knowledge_text"
            else JobType.KNOWLEDGE_OCR.value
            if purpose == "knowledge_images"
            else JobType.HOTEL_LIST_PROCESS.value
        )
        row = connection.execute(
            "SELECT target_kind,target_id,job_type FROM jobs WHERE id=?", (job_id,)
        ).fetchone()
        if (
            row is None
            or row["target_kind"] != target_kind
            or row["target_id"] != target_id
            or row["job_type"] != expected_job_type
        ):
            raise MobileInboxError("mobile_inbox_invalid")

    def get_receipt(self, draft_id: str, *, server_id: str) -> MobileInboxReceipt:
        with closing(self.database.connect()) as connection:
            row = connection.execute(
                "SELECT * FROM mobile_inbox_receipts WHERE draft_id=? AND server_id=?",
                (draft_id, server_id),
            ).fetchone()
        if row is None:
            raise MobileInboxError("mobile_inbox_not_found")
        return self._receipt_from_row(row, expected_server_id=server_id)

    def get_status(self, draft_id: str, *, server_id: str) -> MobileInboxDraftStatus:
        receipt = self.get_receipt(draft_id, server_id=server_id)
        now = datetime.now(timezone.utc)
        state = self._processing_state(receipt, now)
        messages = {
            "queued": "电脑已接收，等待处理。",
            "processing": "电脑正在处理。",
            "needs_review": "处理完成，需在电脑审核结果。",
            "succeeded": "处理成功。",
            "failed": "处理失败；原资料仍保留在手机，可在电脑查看。",
            "deleted": "电脑已接收，但对应资料已被回收或删除。",
            "unknown": "暂时无法确认处理状态，请稍后刷新。",
        }
        return MobileInboxDraftStatus(
            schema_version=1,
            receipt=receipt,
            checked_at=now.isoformat(),
            processing_state=state,
            message=messages[state],
        )

    def _processing_state(self, receipt: MobileInboxReceipt, now: datetime) -> str:
        if receipt.target_kind == "knowledge_item":
            jobs = self._jobs_for_target(JobTargetKind.KNOWLEDGE_ITEM.value, str(receipt.target_id))
            with closing(self.database.connect()) as connection:
                row = connection.execute(
                    "SELECT status FROM knowledge_items WHERE id=?",
                    (str(receipt.target_id),),
                ).fetchone()
            if row is None or row["status"] == "recycled":
                return "deleted"
            domain_status = row["status"]
            succeeded = domain_status == "published"
            needs_review = domain_status == "review_required"
            failed = domain_status == "failed"
        else:
            jobs = self._jobs_for_target(JobTargetKind.HOTEL_LIST_BATCH.value, str(receipt.target_id))
            with closing(self.database.connect()) as connection:
                row = connection.execute(
                    "SELECT status,deleted_at FROM hotel_list_batches WHERE id=?",
                    (str(receipt.target_id),),
                ).fetchone()
            if row is None or row["status"] == "recycled" or row["deleted_at"] is not None:
                return "deleted"
            domain_status = row["status"]
            succeeded = domain_status in {"shortlist_ready", "confirmed", "archived"}
            needs_review = domain_status in {"review_required", "partial"}
            failed = domain_status == "failed"

        valid_jobs = [
            job for job in jobs
            if job["status"] in {"queued", "leased", "retry_wait"}
            and not job["cancel_requested"]
            and (
                job["status"] != "leased"
                or (
                    job["lease_owner"] is not None
                    and job["lease_expires_at"] is not None
                    and job["lease_expires_at"] > now.isoformat()
                )
            )
        ]
        if succeeded:
            return "succeeded"
        if needs_review:
            return "needs_review"
        if domain_status == "received":
            return "queued"
        if any(job["status"] == "leased" for job in valid_jobs):
            return "processing"
        if any(job["status"] in {"queued", "retry_wait"} for job in valid_jobs):
            return "queued"
        if failed:
            return "failed"
        if domain_status == "processing":
            return "unknown"
        return "unknown"

    def _jobs_for_target(self, target_kind: str, target_id: str) -> list[dict]:
        with closing(self.database.connect()) as connection:
            rows = connection.execute(
                """SELECT status,cancel_requested,lease_owner,lease_expires_at
                     FROM jobs WHERE target_kind=? AND target_id=?
                    ORDER BY created_at,id""",
                (target_kind, target_id),
            ).fetchall()
        return [dict(row) for row in rows]

    def _receipt_after_ambiguous_commit(
        self, draft_id: str, *, expected_server_id: str, expected_manifest_hash: str
    ) -> tuple[MobileInboxReceipt | None, bool]:
        try:
            with closing(self.database.connect()) as connection:
                row = connection.execute(
                    "SELECT * FROM mobile_inbox_receipts WHERE draft_id=?",
                    (draft_id,),
                ).fetchone()
        except Exception:
            # If persistence is temporarily unreadable, leave this attempt's
            # files alone rather than risk deleting a committed target's assets.
            return None, False
        if row is None or row["manifest_sha256"] != expected_manifest_hash:
            return None, True
        return self._receipt_from_row(row, expected_server_id=expected_server_id), True

    def _cleanup_prepared(
        self,
        knowledge: PreparedKnowledgeItem | None,
        hotel: PreparedHotelListImages | None,
    ) -> None:
        if knowledge is not None and knowledge.staged:
            self.knowledge_items.storage.cleanup(knowledge.staged)
        if hotel is not None and hotel.staged:
            self.hotel_lists.storage.cleanup(hotel.staged)

    @staticmethod
    def _receipt_from_row(row, *, expected_server_id: str) -> MobileInboxReceipt:
        try:
            manifest_json = row["manifest_json"]
            manifest_bytes = manifest_json.encode("utf-8")
            if len(manifest_bytes) > MAX_MANIFEST_BYTES:
                raise ValueError("stored_manifest_too_large")
            if sha256(manifest_bytes).hexdigest() != row["manifest_sha256"]:
                raise ValueError("stored_manifest_hash_mismatch")
            manifest = MobileInboxManifest.model_validate(
                parse_json_no_duplicates(manifest_json)
            )
            if (
                str(manifest.draft_id) != row["draft_id"]
                or str(manifest.server_id) != row["server_id"]
                or manifest.purpose != row["purpose"]
                or row["server_id"] != expected_server_id
            ):
                raise ValueError("stored_manifest_identity_mismatch")
            return MobileInboxReceipt(
                schema_version=1,
                receipt_id=row["receipt_id"],
                server_id=row["server_id"],
                draft_id=row["draft_id"],
                manifest_sha256=row["manifest_sha256"],
                purpose=row["purpose"],
                target_kind=row["target_kind"],
                target_id=row["target_id"],
                initial_job_id=row["initial_job_id"],
                received_at=row["received_at"],
                status="received",
            )
        except Exception:
            raise MobileInboxStoredInvalid("mobile_inbox_invalid") from None
