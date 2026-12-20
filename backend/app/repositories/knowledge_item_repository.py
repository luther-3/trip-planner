"""Persistence boundary for immutable knowledge inbox submissions."""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
import uuid

from ..db import Database
from ..storage.knowledge_storage import ImageUpload, KnowledgeStorage, ValidatedImage
from ..models.knowledge import JobType
from .knowledge_job_repository import KnowledgeJobRepository
from .knowledge_repository import KnowledgeRepository


@dataclass(frozen=True)
class CreatedKnowledgeItem:
    item_id: str
    status: str
    duplicate: bool
    initial_job_id: str | None = None


@dataclass
class PreparedKnowledgeItem:
    """Validated knowledge input ready to be persisted by an outer transaction."""

    item_id: str
    input_type: str
    content_hash: str
    created_at: str
    source_url: str | None
    city_hint: str | None
    user_note: str | None
    original_text: str | None
    images: list[ValidatedImage] | None = None
    staged: list[tuple[Path, Path, str]] = field(default_factory=list)


class KnowledgeItemRepository:
    def __init__(self, database: Database, storage: KnowledgeStorage, *, job_max_attempts: int = 3) -> None:
        self.database = database
        self.storage = storage
        self.job_max_attempts = job_max_attempts
        self.job_repository = KnowledgeJobRepository(database)

    def create_text(
        self,
        text: str,
        *,
        source_url: str | None = None,
        city_hint: str | None = None,
        user_note: str | None = None,
    ) -> CreatedKnowledgeItem:
        prepared = self.prepare_text(
            text, source_url=source_url, city_hint=city_hint, user_note=user_note
        )
        with self.database.transaction() as connection:
            return self.create_text_in_connection(connection, prepared)

    def prepare_text(
        self,
        text: str,
        *,
        source_url: str | None = None,
        city_hint: str | None = None,
        user_note: str | None = None,
    ) -> PreparedKnowledgeItem:
        if not text.strip():
            raise ValueError("资料原文不能为空")
        content_hash = sha256(text.encode("utf-8")).hexdigest()
        return PreparedKnowledgeItem(
            item_id=str(uuid.uuid4()), input_type="text", content_hash=content_hash,
            created_at=datetime.now(timezone.utc).isoformat(), source_url=source_url,
            city_hint=city_hint, user_note=user_note, original_text=text,
        )

    def create_text_in_connection(self, connection, prepared: PreparedKnowledgeItem) -> CreatedKnowledgeItem:
        if prepared.input_type != "text" or prepared.original_text is None:
            raise ValueError("knowledge_text_prepare_invalid")
        duplicate = connection.execute(
            "SELECT 1 FROM knowledge_items WHERE content_hash = ? LIMIT 1",
            (prepared.content_hash,),
        ).fetchone() is not None
        self._insert_item(
            connection, prepared.item_id, "text", prepared.content_hash,
            prepared.created_at, prepared.source_url, prepared.city_hint,
            prepared.user_note, prepared.original_text,
        )
        job_id = self._insert_initial_job(
            connection, prepared.item_id, JobType.EXTRACT, prepared.created_at
        )
        return CreatedKnowledgeItem(prepared.item_id, "received", duplicate, job_id)

    def create_images(
        self,
        uploads: list[ImageUpload],
        *,
        source_url: str | None = None,
        city_hint: str | None = None,
        user_note: str | None = None,
    ) -> CreatedKnowledgeItem:
        prepared = self.prepare_images(
            uploads, source_url=source_url, city_hint=city_hint, user_note=user_note
        )
        try:
            with self.database.transaction() as connection:
                return self.create_images_in_connection(connection, prepared)
        except Exception:
            self.storage.cleanup(prepared.staged)
            raise

    def prepare_images(
        self,
        uploads: list[ImageUpload],
        *,
        source_url: str | None = None,
        city_hint: str | None = None,
        user_note: str | None = None,
    ) -> PreparedKnowledgeItem:
        images = self.storage.validate_uploads(uploads)
        content_hash = sha256("".join(image.sha256 for image in images).encode("ascii")).hexdigest()
        return PreparedKnowledgeItem(
            item_id=str(uuid.uuid4()), input_type="images", content_hash=content_hash,
            created_at=datetime.now(timezone.utc).isoformat(), source_url=source_url,
            city_hint=city_hint, user_note=user_note, original_text=None, images=images,
        )

    def create_images_in_connection(self, connection, prepared: PreparedKnowledgeItem) -> CreatedKnowledgeItem:
        if prepared.input_type != "images" or not prepared.images:
            raise ValueError("knowledge_images_prepare_invalid")
        current_bytes = connection.execute(
            "SELECT COALESCE(SUM(byte_size), 0) FROM knowledge_assets"
        ).fetchone()[0]
        self.storage.ensure_quota(
            current_bytes, sum(image.byte_size for image in prepared.images)
        )
        duplicate = connection.execute(
            "SELECT 1 FROM knowledge_items WHERE content_hash = ? LIMIT 1",
            (prepared.content_hash,),
        ).fetchone() is not None
        prepared.staged = self.storage.stage(prepared.item_id, prepared.images)
        self._insert_item(
            connection, prepared.item_id, "images", prepared.content_hash,
            prepared.created_at, prepared.source_url, prepared.city_hint,
            prepared.user_note, None,
        )
        for sequence_no, (image, (_, _, relative_path)) in enumerate(
            zip(prepared.images, prepared.staged, strict=True)
        ):
            connection.execute(
                """INSERT INTO knowledge_assets(
                    id, item_id, sequence_no, kind, relative_path, sha256, mime_type,
                    byte_size, pixel_width, pixel_height, created_at
                ) VALUES (?, ?, ?, 'image', ?, ?, ?, ?, ?, ?, ?)""",
                (
                    str(uuid.uuid4()), prepared.item_id, sequence_no, relative_path,
                    image.sha256, image.mime_type, image.byte_size, image.pixel_width,
                    image.pixel_height, prepared.created_at,
                ),
            )
        job_id = self._insert_initial_job(
            connection, prepared.item_id, JobType.OCR, prepared.created_at
        )
        self.storage.finalize(prepared.staged)
        return CreatedKnowledgeItem(prepared.item_id, "received", duplicate, job_id)

    @staticmethod
    def _insert_item(
        connection, item_id: str, input_type: str, content_hash: str, now: str,
        source_url: str | None, city_hint: str | None, user_note: str | None,
        original_text: str | None,
    ) -> None:
        connection.execute(
            """INSERT INTO knowledge_items(
                id, input_type, source_url, city_hint, user_note, original_text,
                content_hash, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'received', ?, ?)""",
            (
                item_id, input_type, source_url, city_hint, user_note, original_text,
                content_hash, now, now,
            ),
        )

    def _insert_initial_job(self, connection, item_id: str, job_type: JobType, now: str) -> str:
        job_id = str(uuid.uuid4())
        connection.execute(
            """INSERT INTO knowledge_jobs(
                id, item_id, job_type, status, attempt_count, max_attempts,
                available_at, created_at, updated_at
            ) VALUES (?, ?, ?, 'queued', 0, ?, ?, ?, ?)""",
            (job_id, item_id, job_type.value, self.job_max_attempts, now, now, now),
        )
        return job_id

    def recycle(self, item_id: str, *, recycle_days: int) -> str | None:
        from datetime import timedelta

        now = datetime.now(timezone.utc)
        purge_after = now + timedelta(days=recycle_days)
        with self.database.transaction() as connection:
            result = connection.execute(
                """UPDATE knowledge_items
                   SET status = 'recycled', deleted_at = ?, purge_after = ?, updated_at = ?
                   WHERE id = ? AND status != 'recycled'""",
                (now.isoformat(), purge_after.isoformat(), now.isoformat(), item_id),
            )
            if result.rowcount == 1:
                self.job_repository.cancel_item_processing_in_connection(
                    connection, item_id, now=now.isoformat()
                )
        return purge_after.isoformat() if result.rowcount == 1 else None

    def restore(self, item_id: str) -> bool:
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            item = connection.execute(
                "SELECT input_type FROM knowledge_items WHERE id=? AND status='recycled'",
                (item_id,),
            ).fetchone()
            if item is None:
                return False

            # A recycle/restore cycle must not revive a provider call that was
            # already in flight when the item left the active inbox. Its job id
            # stays cancelled; restore creates a fresh job below when needed.
            self.job_repository.cancel_item_processing_in_connection(
                connection, item_id, now=now
            )
            claim_count = connection.execute(
                "SELECT COUNT(*) FROM knowledge_claims WHERE item_id=?", (item_id,)
            ).fetchone()[0]
            target_status = (
                KnowledgeRepository._item_status(connection, item_id)
                if claim_count else "received"
            )
            result = connection.execute(
                """UPDATE knowledge_items SET status = ?, deleted_at = NULL, purge_after = NULL, updated_at = ?
                   WHERE id = ? AND status = 'recycled'""",
                (target_status, now, item_id),
            )
            if result.rowcount == 1 and claim_count == 0:
                has_normalized_text = connection.execute(
                    """SELECT 1 FROM knowledge_artifacts
                       WHERE item_id=? AND kind='normalized_text'
                         AND prompt_version LIKE 'ocr-transcribe-v1%' LIMIT 1""",
                    (item_id,),
                ).fetchone() is not None
                job_type = (
                    JobType.EXTRACT
                    if item["input_type"] == "text" or has_normalized_text
                    else JobType.OCR
                )
                self.job_repository.enqueue_in_connection(
                    connection, item_id, job_type, max_attempts=self.job_max_attempts
                )
        return result.rowcount == 1

    def purge_expired(self, *, now: datetime | None = None) -> list[str]:
        current = now or datetime.now(timezone.utc)
        with self.database.transaction() as connection:
            rows = connection.execute(
                "SELECT id FROM knowledge_items WHERE status = 'recycled' AND purge_after <= ?",
                (current.isoformat(),),
            ).fetchall()
            ids = [row["id"] for row in rows]
            connection.executemany("DELETE FROM knowledge_items WHERE id = ?", [(item_id,) for item_id in ids])
            connection.execute(
                """DELETE FROM knowledge_entities
                   WHERE status != 'merged'
                     AND NOT EXISTS (
                         SELECT 1 FROM knowledge_claims c WHERE c.entity_id = knowledge_entities.id
                     )"""
            )
        for item_id in ids:
            self.storage.cleanup_item(item_id)
        return ids
