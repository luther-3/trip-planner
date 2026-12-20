import asyncio
import json
from io import BytesIO

import pytest
from PIL import Image

from app.adapters.extraction.hotel_list_extractor import HotelListCardExtractor
from app.adapters.ocr.base import OCRResult
from app.models.jobs import JobStatus, JobTargetKind, JobType
from app.repositories.job_repository import Job
from app.services.hotel_list_pipeline import HotelListPipeline, split_ocr_subslices
from app.storage.image_storage import ImageUpload
from test_hotel_list_storage import png, setup


def image_bytes(height: int) -> bytes:
    stream = BytesIO()
    Image.new("RGB", (40, height), "white").save(stream, format="PNG")
    return stream.getvalue()


class Model:
    provider = "fake"
    model_id = "extract"
    prompt_version = "v1"
    async def complete(self, prompt):
        source = prompt.split("<UNTRUSTED_SOURCE>\n", 1)[1].split("\n</UNTRUSTED_SOURCE>", 1)[0]
        return json.dumps({"cards": []}) if source else json.dumps({"cards": []})


def leased_job(batch_id: str, attempt: int = 1) -> Job:
    return Job("job", JobTargetKind.HOTEL_LIST_BATCH, batch_id, JobType.HOTEL_LIST_PROCESS, JobStatus.LEASED, attempt, 2, "worker", None, False)


@pytest.mark.asyncio
async def test_parent_is_split_into_ordered_400px_crops_and_usage_is_summed():
    crops = split_ocr_subslices(image_bytes(1001))
    assert len(crops) == 3
    assert [Image.open(BytesIO(crop)).height for crop in crops] == [400, 400, 201]

    class Provider:
        model_id = "primary"
        def __init__(self): self.calls = []; self.active = 0; self.max_active = 0
        async def recognize(self, image):
            self.calls.append(image.sequence_no); self.active += 1; self.max_active = max(self.max_active, self.active)
            await asyncio.sleep(0)
            self.active -= 1
            return OCRResult(image.sequence_no, f"part-{image.sequence_no}", "fake", "primary", usage={"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5})

    provider = Provider()
    result, degraded = await HotelListPipeline(None, HotelListCardExtractor(Model()), ocr_provider=provider)._recognize_parent(image_bytes(1001), 7)
    assert not degraded and provider.calls == [0, 1, 2] and provider.max_active <= 4
    assert result.sequence_no == 7 and result.text == "part-0\npart-1\npart-2"
    assert result.usage == {"completion_tokens": 9, "prompt_tokens": 6, "total_tokens": 15}


@pytest.mark.asyncio
async def test_mixed_primary_fallback_is_marked_and_keeps_order_and_usage():
    class Primary:
        async def recognize(self, image):
            if image.sequence_no == 1:
                from app.adapters.ocr.base import OCRProviderError
                raise OCRProviderError("ocr_timeout", "timeout", retryable=True)
            return OCRResult(image.sequence_no, f"p{image.sequence_no}", "p", "primary", usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2})

    class Fallback:
        async def recognize(self, image):
            return OCRResult(image.sequence_no, f"f{image.sequence_no}", "f", "fallback", usage={"prompt_tokens": 4, "completion_tokens": 5, "total_tokens": 9})

    result, degraded = await HotelListPipeline(None, HotelListCardExtractor(Model()), ocr_provider=Primary(), ocr_fallback_provider=Fallback())._recognize_parent(image_bytes(801), 2)
    assert degraded and result.text == "p0\nf1\np2"
    assert result.provider == "mixed:f,p"
    assert result.model_id == "mixed:fallback,primary"
    assert result.usage == {"completion_tokens": 7, "prompt_tokens": 6, "total_tokens": 13}


@pytest.mark.asyncio
async def test_quota_exhaustion_uses_configured_fallback_model():
    class Primary:
        async def recognize(self, image):
            from app.adapters.ocr.base import OCRProviderError
            raise OCRProviderError(
                "ocr_quota_exhausted", "quota exhausted", retryable=False
            )

    class Fallback:
        def __init__(self): self.calls = []
        async def recognize(self, image):
            self.calls.append(image.sequence_no)
            return OCRResult(image.sequence_no, f"fallback-{image.sequence_no}", "f", "fallback")

    fallback = Fallback()
    result, degraded = await HotelListPipeline(
        None, HotelListCardExtractor(Model()),
        ocr_provider=Primary(), ocr_fallback_provider=fallback,
    )._recognize_parent(image_bytes(801), 2)
    assert degraded
    assert result.text == "fallback-0\nfallback-1\nfallback-2"
    assert result.model_id == "fallback"
    assert fallback.calls == [0, 1, 2]


def test_retry_failed_is_idempotent_and_resets_only_failed_parent(tmp_path):
    database, _storage, repository, context = setup(tmp_path)
    batch_id = repository.create_images(
        "session", [ImageUpload(png(), "image/png")], context=context,
        source_platform="ctrip", captured_at=__import__("datetime").datetime.now(__import__("datetime").timezone.utc),
    )
    with database.transaction() as connection:
        rows = connection.execute("SELECT id FROM hotel_list_slices WHERE batch_id=? ORDER BY sequence_no", (batch_id,)).fetchall()
        connection.execute("UPDATE jobs SET status='succeeded' WHERE target_id=?", (batch_id,))
    repository.save_processing_failure(batch_id, "slice", rows[0][0], "ocr_timeout")
    repository.finish_processing(batch_id)
    job_id, reused = repository.retry_failed(batch_id, idempotency_key_hash="key-a")
    assert job_id and not reused
    with database.transaction() as connection:
        assert connection.execute("SELECT status FROM hotel_list_slices WHERE id=?", (rows[0][0],)).fetchone()[0] == "pending"
        assert connection.execute("SELECT status FROM hotel_list_slices WHERE id=?", (rows[1][0],)).fetchone()[0] == "pending"
        assert connection.execute("SELECT COUNT(*) FROM hotel_list_issues WHERE status='resolved'").fetchone()[0] == 1
    # The retry is now running, so an identical replay returns the original job.
    job_again, reused = repository.retry_failed(batch_id, idempotency_key_hash="key-a")
    assert job_again == job_id and reused

    # A new failure creates a new issue generation.  It may be retried with a
    # new key instead of being mistaken for the first request.
    with database.transaction() as connection:
        connection.execute("UPDATE jobs SET status='succeeded' WHERE target_id=?", (batch_id,))
    repository.save_processing_failure(batch_id, "slice", rows[0][0], "ocr_timeout")
    repository.finish_processing(batch_id)
    second_job, second_reused = repository.retry_failed(batch_id, idempotency_key_hash="key-b")
    assert second_job and not second_reused and second_job != job_id


@pytest.mark.asyncio
async def test_extraction_failure_keeps_ocr_and_retry_reuses_it(tmp_path):
    database, _storage, repository, context = setup(tmp_path)
    batch_id = repository.create_images(
        "session", [ImageUpload(image_bytes(300), "image/png")], context=context,
        source_platform="ctrip", captured_at=__import__("datetime").datetime.now(__import__("datetime").timezone.utc),
    )

    class OCR:
        def __init__(self): self.calls = 0
        async def recognize(self, image):
            self.calls += 1
            return OCRResult(image.sequence_no, "山城酒店", "fake", "ocr")

    class InvalidExtraction:
        provider = "fake"; model_id = "extract"
        async def complete(self, prompt): return "not-json"

    ocr = OCR()
    pipeline = HotelListPipeline(repository, HotelListCardExtractor(InvalidExtraction()), ocr_provider=ocr)
    await pipeline.process(leased_job(batch_id))
    with database.transaction() as connection:
        assert ocr.calls == 1
        assert connection.execute("SELECT COUNT(*) FROM hotel_list_artifacts WHERE kind='ocr_text'").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM hotel_list_artifacts WHERE kind='card_extraction_json'").fetchone()[0] == 0
        connection.execute("UPDATE jobs SET status='succeeded' WHERE target_id=?", (batch_id,))
    repository.retry_failed(batch_id, idempotency_key_hash="cache-test")

    class NoOCR:
        async def recognize(self, image): raise AssertionError("cached OCR should be reused")

    await HotelListPipeline(repository, HotelListCardExtractor(InvalidExtraction()), ocr_provider=NoOCR()).process(leased_job(batch_id, 2))
    assert ocr.calls == 1
