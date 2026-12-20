import asyncio
import json
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from app.adapters.extraction.knowledge_extractor import KnowledgeExtractor
from app.adapters.ocr.base import OCRInput, OCRProviderError, OCRResult
from app.db import Database
from app.models.knowledge import JobType
from app.models.jobs import JobType as SharedJobType
from app.repositories.job_repository import JobRepository
from app.repositories.knowledge_item_repository import KnowledgeItemRepository
from app.repositories.knowledge_job_repository import KnowledgeJobRepository
from app.repositories.knowledge_repository import KnowledgeRepository
from app.repositories.effective_knowledge_repository import EffectiveKnowledgeRepository
from app.services.job_dispatcher import JobDispatcher
from app.services.knowledge_pipeline import DefaultKnowledgePipeline
from app.services.ocr_service import OCRService
from app.storage.knowledge_storage import ImageUpload, KnowledgeStorage
from app.workers.job_worker import JobWorker


def png_bytes() -> bytes:
    stream = BytesIO()
    Image.new("RGB", (4, 4), "red").save(stream, format="PNG")
    return stream.getvalue()


def _shared_worker(
    database: Database,
    jobs: KnowledgeJobRepository,
    pipeline: DefaultKnowledgePipeline,
) -> JobWorker:
    async def process(job) -> None:
        await pipeline.process(jobs._from_job(job))

    dispatcher = JobDispatcher({
        SharedJobType.KNOWLEDGE_OCR: process,
        SharedJobType.KNOWLEDGE_EXTRACT: process,
    })
    return JobWorker(JobRepository(database), dispatcher, poll_seconds=1, lease_seconds=60)


@pytest.mark.asyncio
async def test_text_item_runs_from_queued_job_to_published_claim(tmp_path: Path) -> None:
    database = Database(tmp_path)
    database.initialize()
    storage = KnowledgeStorage(tmp_path, max_bytes=1000, max_count=4, max_pixels=1000, quota_bytes=10000)
    item_repository = KnowledgeItemRepository(database, storage)
    text = "西湖很适合傍晚散步"
    item_id = item_repository.create_text(text).item_id
    evidence = "很适合傍晚散步"
    start = text.index(evidence)
    output = json.dumps({"entities": [{
        "entity_type": "attraction", "name": "西湖", "city": "杭州",
        "claims": [{"predicate": "recommendation_reason", "value": evidence,
            "evidence_text": evidence, "evidence_start": start,
            "evidence_end": start + len(evidence), "fact_type": "soft", "model_confidence": .95}]
    }]}, ensure_ascii=False)

    class Model:
        provider = "fake"
        model_id = "fake-v1"
        async def complete(self, _prompt: str) -> str: return output

    jobs = KnowledgeJobRepository(database)
    pipeline = DefaultKnowledgePipeline(
        item_repository=item_repository, job_repository=jobs,
        knowledge_repository=KnowledgeRepository(database), extractor=KnowledgeExtractor(Model()),
        ocr_service=None, max_attempts=3,
    )
    worker = _shared_worker(database, jobs, pipeline)
    assert await worker.run_once()
    with database.connect() as connection:
        item = connection.execute("SELECT status FROM knowledge_items WHERE id = ?", (item_id,)).fetchone()[0]
        job = connection.execute("SELECT status FROM knowledge_jobs WHERE item_id = ?", (item_id,)).fetchone()[0]
        claim = connection.execute("SELECT policy_status FROM knowledge_claims WHERE item_id = ?", (item_id,)).fetchone()[0]
    assert (item, job, claim) == ("published", "succeeded", "published")


def _extraction_payload(text: str) -> str:
    evidence = "很适合傍晚散步"
    start = text.index(evidence)
    return json.dumps({"entities": [{
        "entity_type": "attraction", "name": "西湖", "city": "杭州",
        "claims": [{"predicate": "recommendation_reason", "value": evidence,
            "evidence_text": evidence, "evidence_start": start,
            "evidence_end": start + len(evidence), "fact_type": "soft", "model_confidence": .95}]
    }]}, ensure_ascii=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "failure"])
async def test_inflight_extraction_cannot_publish_after_recycle_and_restore(
    tmp_path: Path, outcome: str,
) -> None:
    database = Database(tmp_path)
    database.initialize()
    storage = KnowledgeStorage(tmp_path, max_bytes=1000, max_count=4, max_pixels=1000, quota_bytes=10000)
    items = KnowledgeItemRepository(database, storage)
    text = "西湖很适合傍晚散步"
    created = items.create_text(text)
    entered, release = asyncio.Event(), asyncio.Event()

    class Model:
        provider = "fake"
        model_id = "blocked-extraction"
        calls = 0

        async def complete(self, _prompt: str) -> str:
            self.calls += 1
            entered.set()
            await release.wait()
            if outcome == "failure":
                raise RuntimeError("controlled local failure")
            return _extraction_payload(text)

    model = Model()
    jobs = KnowledgeJobRepository(database)
    pipeline = DefaultKnowledgePipeline(
        item_repository=items, job_repository=jobs,
        knowledge_repository=KnowledgeRepository(database), extractor=KnowledgeExtractor(model),
        ocr_service=None, max_attempts=3,
    )
    worker = _shared_worker(database, jobs, pipeline)
    processing = asyncio.create_task(worker.run_once())
    await asyncio.wait_for(entered.wait(), timeout=2)

    assert items.recycle(created.item_id, recycle_days=30) is not None
    assert items.restore(created.item_id)
    release.set()
    assert await processing

    with database.connect() as connection:
        item = connection.execute(
            "SELECT status FROM knowledge_items WHERE id=?", (created.item_id,)
        ).fetchone()["status"]
        old_job = connection.execute(
            "SELECT status,cancel_requested FROM jobs WHERE id=?", (created.initial_job_id,)
        ).fetchone()
        queued = connection.execute(
            "SELECT id,status FROM jobs WHERE target_kind='knowledge_item' AND target_id=? "
            "AND job_type='knowledge_extract' AND status IN ('queued','leased','retry_wait') "
            "AND cancel_requested=0", (created.item_id,),
        ).fetchall()
        claims = connection.execute(
            "SELECT COUNT(*) FROM knowledge_claims WHERE item_id=?", (created.item_id,)
        ).fetchone()[0]
    assert model.calls == 1
    assert item == "received"
    assert (old_job["status"], old_job["cancel_requested"]) == ("cancelled", 1)
    assert len(queued) == 1 and queued[0]["id"] != created.initial_job_id
    assert claims == 0
    assert EffectiveKnowledgeRepository(database).find(name="西湖", city="杭州") == []


@pytest.mark.asyncio
async def test_queued_recycled_item_skips_model_and_restore_requeues_processing(
    tmp_path: Path,
) -> None:
    database = Database(tmp_path)
    database.initialize()
    storage = KnowledgeStorage(tmp_path, max_bytes=1000, max_count=4, max_pixels=1000, quota_bytes=10000)
    items = KnowledgeItemRepository(database, storage)
    text = "西湖很适合傍晚散步"
    created = items.create_text(text)

    class Model:
        provider = "fake"
        model_id = "counted-extraction"
        calls = 0

        async def complete(self, _prompt: str) -> str:
            self.calls += 1
            return _extraction_payload(text)

    model = Model()
    jobs = KnowledgeJobRepository(database)
    pipeline = DefaultKnowledgePipeline(
        item_repository=items, job_repository=jobs,
        knowledge_repository=KnowledgeRepository(database), extractor=KnowledgeExtractor(model),
        ocr_service=None, max_attempts=3,
    )
    worker = _shared_worker(database, jobs, pipeline)

    assert items.recycle(created.item_id, recycle_days=30) is not None
    assert await worker.run_once() is False
    assert model.calls == 0
    assert items.restore(created.item_id)
    with database.connect() as connection:
        restored = connection.execute(
            "SELECT id,status,cancel_requested FROM jobs WHERE target_kind='knowledge_item' "
            "AND target_id=? AND job_type='knowledge_extract' ORDER BY created_at DESC LIMIT 1",
            (created.item_id,),
        ).fetchone()
    assert restored["id"] != created.initial_job_id
    assert (restored["status"], restored["cancel_requested"]) == ("queued", 0)
    assert await worker.run_once()
    assert model.calls == 1
    with database.connect() as connection:
        status = connection.execute(
            "SELECT status FROM knowledge_items WHERE id=?", (created.item_id,)
        ).fetchone()[0]
    assert status == "published"


@pytest.mark.asyncio
async def test_recycled_inflight_ocr_cannot_persist_or_enqueue_extract(tmp_path: Path) -> None:
    database = Database(tmp_path)
    database.initialize()
    storage = KnowledgeStorage(tmp_path, max_bytes=1000, max_count=4, max_pixels=1000, quota_bytes=10000)
    items = KnowledgeItemRepository(database, storage)
    created = items.create_images([ImageUpload(png_bytes(), "image/png")])
    entered, release = asyncio.Event(), asyncio.Event()

    class OCR:
        model_id = "blocked-ocr"
        calls = 0

        async def recognize(self, image: OCRInput) -> OCRResult:
            self.calls += 1
            entered.set()
            await release.wait()
            return OCRResult(image.sequence_no, "西湖很适合傍晚散步", "fake", self.model_id)

    class Model:
        provider = "fake"
        model_id = "must-not-run"
        calls = 0

        async def complete(self, _prompt: str) -> str:
            self.calls += 1
            return "{}"

    ocr, model = OCR(), Model()
    jobs = KnowledgeJobRepository(database)
    pipeline = DefaultKnowledgePipeline(
        item_repository=items, job_repository=jobs,
        knowledge_repository=KnowledgeRepository(database), extractor=KnowledgeExtractor(model),
        ocr_service=OCRService(database, ocr, storage.root), max_attempts=3,
    )
    worker = _shared_worker(database, jobs, pipeline)
    processing = asyncio.create_task(worker.run_once())
    await asyncio.wait_for(entered.wait(), timeout=2)

    assert items.recycle(created.item_id, recycle_days=30) is not None
    assert items.restore(created.item_id)
    release.set()
    assert await processing

    with database.connect() as connection:
        artifacts = connection.execute(
            "SELECT COUNT(*) FROM knowledge_artifacts WHERE item_id=?", (created.item_id,)
        ).fetchone()[0]
        old_job = connection.execute(
            "SELECT status,cancel_requested FROM jobs WHERE id=?", (created.initial_job_id,)
        ).fetchone()
        active = connection.execute(
            "SELECT job_type,status FROM jobs WHERE target_kind='knowledge_item' AND target_id=? "
            "AND status IN ('queued','leased','retry_wait') AND cancel_requested=0",
            (created.item_id,),
        ).fetchall()
    assert ocr.calls == 1
    assert model.calls == 0
    assert artifacts == 0
    assert (old_job["status"], old_job["cancel_requested"]) == ("cancelled", 1)
    assert len(active) == 1 and (active[0]["job_type"], active[0]["status"]) == (
        "knowledge_ocr", "queued"
    )


@pytest.mark.asyncio
async def test_fallback_ocr_marks_all_derived_claims_for_review(tmp_path: Path) -> None:
    database = Database(tmp_path)
    database.initialize()
    storage = KnowledgeStorage(
        tmp_path, max_bytes=1000, max_count=4, max_pixels=1000, quota_bytes=10000
    )
    item_repository = KnowledgeItemRepository(database, storage)
    item_id = item_repository.create_images(
        [ImageUpload(png_bytes(), "image/png")]
    ).item_id
    source = "西湖很适合傍晚散步"
    normalized = f"[图片 1]\n{source}"
    evidence = "很适合傍晚散步"
    start = normalized.index(evidence)
    output = json.dumps(
        {
            "entities": [
                {
                    "entity_type": "attraction",
                    "name": "西湖",
                    "city": "杭州",
                    "claims": [
                        {
                            "predicate": "recommendation_reason",
                            "value": evidence,
                            "evidence_text": evidence,
                            "evidence_start": start,
                            "evidence_end": start + len(evidence),
                            "fact_type": "soft",
                            "model_confidence": 0.99,
                        }
                    ],
                }
            ]
        },
        ensure_ascii=False,
    )

    class PrimaryOCR:
        model_id = "qwen3.5-ocr"

        async def recognize(self, _image: OCRInput) -> OCRResult:
            raise OCRProviderError("ocr_timeout", "timeout", retryable=True)

    class FallbackOCR:
        model_id = "qwen-vl-ocr"

        async def recognize(self, image: OCRInput) -> OCRResult:
            return OCRResult(image.sequence_no, source, "fake", self.model_id)

    class Model:
        provider = "fake"
        model_id = "fake-v1"

        async def complete(self, _prompt: str) -> str:
            return output

    jobs = KnowledgeJobRepository(database)
    pipeline = DefaultKnowledgePipeline(
        item_repository=item_repository,
        job_repository=jobs,
        knowledge_repository=KnowledgeRepository(database),
        extractor=KnowledgeExtractor(Model()),
        ocr_service=OCRService(database, PrimaryOCR(), storage.root, FallbackOCR()),
        max_attempts=3,
    )
    worker = _shared_worker(database, jobs, pipeline)
    assert await worker.run_once()
    assert await worker.run_once()
    jobs.enqueue(item_id, JobType.EXTRACT, max_attempts=3)
    assert await worker.run_once()

    with database.connect() as connection:
        claims = connection.execute(
            "SELECT policy_status,review_reason FROM knowledge_claims WHERE item_id=?",
            (item_id,),
        ).fetchall()
        artifacts = connection.execute(
            "SELECT model_id,prompt_version FROM knowledge_artifacts WHERE item_id=? AND kind='normalized_text'",
            (item_id,),
        ).fetchall()
        item_status = connection.execute(
            "SELECT status FROM knowledge_items WHERE id=?", (item_id,)
        ).fetchone()[0]
    assert {(row["policy_status"], row["review_reason"]) for row in claims} == {
        ("review_required", "ocr_fallback")
    }
    assert len(claims) == 2
    assert {(row["model_id"], row["prompt_version"]) for row in artifacts} == {
        ("qwen-vl-ocr", "ocr-transcribe-v1:fallback")
    }
    assert item_status == "review_required"
