"""Versioned OCR artifact generation with item-level atomicity."""

from datetime import datetime, timezone
from hashlib import sha256
import sqlite3
import uuid

from ..adapters.ocr.base import OCRInput, OCRProvider, OCRResult
from ..db import Database
from ..repositories.knowledge_job_repository import KnowledgeJob, is_current_knowledge_job
from .ocr_batch import OCRBatchProcessor

OCR_PROMPT_VERSION = "ocr-transcribe-v1"


class OCRService:
    def __init__(
        self,
        database: Database,
        provider: OCRProvider,
        asset_root,
        fallback_provider: OCRProvider | None = None,
    ) -> None:
        self.database = database
        self.provider = provider
        self.fallback_provider = fallback_provider
        self.asset_root = asset_root.resolve()

    async def process_item(self, item_id: str, *, job: KnowledgeJob | None = None) -> str:
        assets = self._load_assets(item_id)
        if not assets:
            raise ValueError("image item has no assets")
        combined_hash = sha256(
            "".join(asset.sha256 for asset, _ in assets).encode("ascii")
        ).hexdigest()
        cached = self._find_cached_normalized(item_id, combined_hash)
        if cached is not None:
            return cached
        batch = await OCRBatchProcessor(self.provider, self.fallback_provider).recognize(
            [asset for asset, _ in assets]
        )
        results: list[tuple[str, OCRInput, OCRResult]] = [
            (asset_id, asset, result)
            for (asset, asset_id), result in zip(assets, batch.results, strict=True)
        ]
        normalized = "\n\n".join(
            f"[图片 {result.sequence_no + 1}]\n{result.text}" for _, _, result in results
        )
        prompt_version = OCR_PROMPT_VERSION + (":fallback" if batch.degraded else "")
        self._persist(item_id, results, normalized, combined_hash, prompt_version, job=job)
        return normalized

    def _load_assets(self, item_id: str) -> list[tuple[OCRInput, str]]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM knowledge_assets WHERE item_id = ? ORDER BY sequence_no", (item_id,)
            ).fetchall()
        assets: list[tuple[OCRInput, str]] = []
        for row in rows:
            path = (self.asset_root / row["relative_path"]).resolve()
            if not path.is_relative_to(self.asset_root) or not path.is_file():
                raise ValueError("stored knowledge asset is missing or unsafe")
            assets.append(
                (
                    OCRInput(
                        sequence_no=row["sequence_no"], content=path.read_bytes(),
                        mime_type=row["mime_type"], sha256=row["sha256"],
                    ),
                    row["id"],
                )
            )
        return assets

    def _find_cached_normalized(self, item_id: str, input_hash: str) -> str | None:
        model_id = getattr(self.provider, "model_id", None)
        if not model_id:
            return None
        with self.database.connect() as connection:
            row = connection.execute(
                """SELECT content_text FROM knowledge_artifacts
                   WHERE item_id = ? AND asset_id IS NULL AND kind = 'normalized_text'
                     AND input_hash = ? AND model_id = ? AND prompt_version = ?
                   ORDER BY version DESC LIMIT 1""",
                (item_id, input_hash, model_id, OCR_PROMPT_VERSION),
            ).fetchone()
        return row["content_text"] if row else None

    def _persist(
        self,
        item_id: str,
        results: list[tuple[str, OCRInput, OCRResult]],
        normalized: str,
        combined_hash: str,
        prompt_version: str,
        *,
        job: KnowledgeJob | None = None,
    ) -> bool:
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            item = connection.execute(
                "SELECT status FROM knowledge_items WHERE id=?", (item_id,)
            ).fetchone()
            if item is None or item["status"] == "recycled":
                return False
            if job is not None and (
                job.item_id != item_id or not is_current_knowledge_job(connection, job)
            ):
                return False
            for asset_id, image, result in results:
                version = self._next_version(connection, item_id, asset_id, "ocr_text")
                connection.execute(
                    """INSERT INTO knowledge_artifacts(
                        id, item_id, asset_id, kind, content_text, provider, model_id,
                        prompt_version, input_hash, version, created_at
                    ) VALUES (?, ?, ?, 'ocr_text', ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        str(uuid.uuid4()), item_id, asset_id, result.text, result.provider,
                        result.model_id, prompt_version, image.sha256, version, now,
                    ),
                )
            version = self._next_version(connection, item_id, None, "normalized_text")
            first = results[0][2]
            connection.execute(
                """INSERT INTO knowledge_artifacts(
                    id, item_id, asset_id, kind, content_text, provider, model_id,
                    prompt_version, input_hash, version, created_at
                ) VALUES (?, ?, NULL, 'normalized_text', ?, ?, ?, ?, ?, ?, ?)""",
                (
                    str(uuid.uuid4()), item_id, normalized, first.provider, first.model_id,
                    prompt_version, combined_hash, version, now,
                ),
            )
        return True

    @staticmethod
    def _next_version(
        connection: sqlite3.Connection, item_id: str, asset_id: str | None, kind: str
    ) -> int:
        row = connection.execute(
            """SELECT COALESCE(MAX(version), 0) FROM knowledge_artifacts
               WHERE item_id = ? AND asset_id IS ? AND kind = ?""",
            (item_id, asset_id, kind),
        ).fetchone()
        return row[0] + 1
