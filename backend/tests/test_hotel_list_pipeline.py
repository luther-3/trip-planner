import json
from hashlib import sha256
import asyncio
from io import BytesIO

import pytest
from PIL import Image, ImageDraw

from app.adapters.extraction.hotel_list_extractor import HotelListCardExtractor
from app.adapters.ocr.base import OCRProviderError, OCRResult
from app.models.jobs import JobStatus, JobTargetKind, JobType
from app.repositories.job_repository import Job
from app.services.hotel_list_pipeline import HotelListPipeline, split_ocr_subslices
from app.storage.image_storage import ImageUpload

from test_hotel_list_storage import png, setup


class CardModel:
    provider = "fake"
    model_id = "list-extract"
    def __init__(self): self.calls = 0; self.active = 0; self.max_active = 0
    async def complete(self, prompt):
        self.calls += 1
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.sleep(0.001)
            source = prompt.split("<UNTRUSTED_SOURCE>\n", 1)[1].split("\n</UNTRUSTED_SOURCE>", 1)[0]
            name = "山城酒店"; price = "680元"
            try:
                ns = source.index(name); ps = source.index(price)
            except ValueError:
                return json.dumps({"cards": []})
            return json.dumps({"cards": [{
                "hotel_name": name, "visible_start_price_minor": 68000,
                "card_order": 0, "completeness": "complete",
                "evidence_spans": {
                    "hotel_name": {"start": ns, "end": ns + len(name), "exact_text": name},
                    "visible_start_price_minor": {"start": ps, "end": ps + len(price), "exact_text": price},
                },
            }]}, ensure_ascii=False)
        finally:
            self.active -= 1


def job(batch_id):
    return Job("job", JobTargetKind.HOTEL_LIST_BATCH, batch_id, JobType.HOTEL_LIST_PROCESS, JobStatus.LEASED, 1, 2, "worker", None, False)


@pytest.mark.asyncio
async def test_primary_failure_restarts_all_slices_on_fallback_and_records_actual_model(tmp_path) -> None:
    database, _storage, repository, context = setup(tmp_path)
    batch_id = repository.create_images("session", [ImageUpload(png(), "image/png")], context=context, source_platform="ctrip", captured_at=__import__('datetime').datetime.now(__import__('datetime').timezone.utc))
    class Primary:
        model_id = "primary"
        def __init__(self): self.calls=[]
        async def recognize(self, image):
            self.calls.append(image.sequence_no)
            if image.sequence_no == 1: raise OCRProviderError("ocr_timeout", "timeout", retryable=True)
            return OCRResult(image.sequence_no, "discarded", "fake", self.model_id)
    class Fallback:
        model_id = "fallback"
        def __init__(self): self.calls=[]
        async def recognize(self, image): self.calls.append(image.sequence_no); return OCRResult(image.sequence_no, "山城酒店 680元", "fake", self.model_id)
    primary=Primary(); fallback=Fallback()
    await HotelListPipeline(repository, HotelListCardExtractor(CardModel()), ocr_provider=primary, ocr_fallback_provider=fallback).process(job(batch_id))
    assert sorted(primary.calls) == [0,0,1,1,2,2,3,3] and fallback.calls == [1,1]
    with database.connect() as connection:
        assert {r[0] for r in connection.execute("SELECT model_id FROM hotel_list_artifacts WHERE kind='ocr_text'")} == {"mixed:fallback,primary"}
        assert connection.execute("SELECT COUNT(*) FROM hotel_list_card_observations").fetchone()[0] == 2


@pytest.mark.asyncio
async def test_one_original_failure_keeps_other_original_observations_and_marks_partial(tmp_path) -> None:
    database, _storage, repository, context = setup(tmp_path)
    batch_id = repository.create_images("session", [ImageUpload(png(1080,300), "image/png"), ImageUpload(png(1080,2200), "image/png")], context=context, source_platform="ctrip", captured_at=__import__('datetime').datetime.now(__import__('datetime').timezone.utc))
    inputs = repository.processing_inputs(batch_id)
    failed_parent_hashes = {
        sha256(crop).hexdigest() for crop in split_ocr_subslices(inputs[0]["content"])
    }
    class Provider:
        model_id="primary"
        async def recognize(self, image):
            if image.sha256 in failed_parent_hashes:
                raise OCRProviderError("ocr_request_rejected", "reject", retryable=False)
            return OCRResult(image.sequence_no, "山城酒店 680元", "fake", self.model_id)
    await HotelListPipeline(repository, HotelListCardExtractor(CardModel()), ocr_provider=Provider()).process(job(batch_id))
    with database.connect() as connection:
        assert connection.execute("SELECT status FROM hotel_list_batches WHERE id=?", (batch_id,)).fetchone()[0] == "partial"
        assert connection.execute("SELECT COUNT(*) FROM hotel_list_card_observations").fetchone()[0] == 2
        assert connection.execute("SELECT COUNT(*) FROM hotel_list_issues WHERE issue_kind='tile_failed'").fetchone()[0] == 1
        statuses = [row[0] for row in connection.execute("SELECT status FROM hotel_list_slices WHERE batch_id=?", (batch_id,))]
        assert statuses.count("failed") == 1 and statuses.count("succeeded") == 2


@pytest.mark.asyncio
async def test_extraction_provider_failure_is_isolated_and_preserves_ocr_for_retry(tmp_path) -> None:
    from app.adapters.extraction.knowledge_extractor import ExtractionError

    database, _storage, repository, context = setup(tmp_path)
    patterned = Image.new("RGB", (1080, 4000))
    draw = ImageDraw.Draw(patterned)
    for band, y in enumerate(range(0, patterned.height, 400)):
        draw.rectangle((0, y, patterned.width - 1, min(patterned.height - 1, y + 399)),
                       fill=(band * 20, band * 31, band * 41))
    image_stream = BytesIO()
    patterned.save(image_stream, format="PNG")
    batch_id = repository.create_images(
        "session", [ImageUpload(image_stream.getvalue(), "image/png")], context=context,
        source_platform="ctrip", captured_at=__import__("datetime").datetime.now(__import__("datetime").timezone.utc),
    )
    rows = repository.processing_inputs(batch_id)
    failed_hashes = {sha256(crop).hexdigest() for crop in split_ocr_subslices(rows[1]["content"])}
    other_hashes = {
        sha256(crop).hexdigest()
        for index, row in enumerate(rows) if index != 1
        for crop in split_ocr_subslices(row["content"])
    }
    assert not (failed_hashes & other_hashes)

    class Provider:
        model_id = "primary"
        async def recognize(self, image):
            text = "FAIL" if image.sha256 in failed_hashes else "no hotel card"
            return OCRResult(image.sequence_no, text, "fake", self.model_id)

    class Model:
        provider = "fake"; model_id = "extract"
        async def complete(self, prompt):
            source = prompt.split("<UNTRUSTED_SOURCE>\n", 1)[1].split("\n</UNTRUSTED_SOURCE>", 1)[0]
            if "FAIL" in source:
                raise ExtractionError("extraction_provider_unavailable", "temporary", retryable=True)
            return json.dumps({"cards": []})

    await HotelListPipeline(repository, HotelListCardExtractor(Model()), ocr_provider=Provider()).process(job(batch_id))
    with database.connect() as connection:
        statuses = [row[0] for row in connection.execute("SELECT status FROM hotel_list_slices WHERE batch_id=?", (batch_id,))]
        assert statuses.count("failed") == 1 and statuses.count("succeeded") == 2
        assert connection.execute(
            "SELECT COUNT(*) FROM hotel_list_artifacts WHERE batch_id=? AND kind='ocr_text'", (batch_id,)
        ).fetchone()[0] == 3
        assert connection.execute(
            "SELECT COUNT(*) FROM hotel_list_artifacts WHERE batch_id=? AND kind='card_extraction_json'", (batch_id,)
        ).fetchone()[0] == 2
        assert connection.execute(
            "SELECT failure_code FROM hotel_list_slices WHERE batch_id=? AND status='failed'", (batch_id,)
        ).fetchone()[0] == "extraction_provider_unavailable"


@pytest.mark.asyncio
async def test_parent_pipeline_is_bounded_and_all_ocr_crops_share_global_limit(tmp_path) -> None:
    database, _storage, repository, context = setup(tmp_path)
    batch_id = repository.create_images(
        "session", [ImageUpload(png(1080, 4000), "image/png"), ImageUpload(png(1080, 4000), "image/png")],
        context=context, source_platform="ctrip", captured_at=__import__("datetime").datetime.now(__import__("datetime").timezone.utc),
    )
    parent_rows = repository.processing_inputs(batch_id)
    expected_ocr_calls = sum(len(split_ocr_subslices(row["content"])) for row in parent_rows)

    class Provider:
        model_id = "bounded"
        def __init__(self): self.active = 0; self.max_active = 0; self.calls = 0
        async def recognize(self, image):
            self.calls += 1
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            await asyncio.sleep(0.002)
            self.active -= 1
            return OCRResult(image.sequence_no, "no hotel card", "fake", self.model_id)

    provider = Provider()
    model = CardModel()
    pipeline = HotelListPipeline(
        repository, HotelListCardExtractor(model), ocr_provider=provider,
        ocr_concurrency=4, parent_concurrency=2,
    )
    await pipeline.process(job(batch_id))
    with database.connect() as connection:
        slice_statuses = [row[0] for row in connection.execute(
            "SELECT status FROM hotel_list_slices WHERE batch_id=?", (batch_id,)
        )]
    assert slice_statuses and set(slice_statuses) == {"succeeded"}
    assert provider.max_active > 1
    assert provider.max_active <= 4
    assert model.max_active == 2
    assert provider.calls == expected_ocr_calls


@pytest.mark.asyncio
async def test_saved_ocr_and_matching_extraction_are_reused_without_duplicate_rows(tmp_path) -> None:
    database, _storage, repository, context = setup(tmp_path)
    batch_id = repository.create_images(
        "session", [ImageUpload(png(1080, 300), "image/png")], context=context,
        source_platform="ctrip", captured_at=__import__("datetime").datetime.now(__import__("datetime").timezone.utc),
    )
    row = repository.processing_inputs(batch_id)[0]
    extractor = HotelListCardExtractor(CardModel())
    ocr_result = OCRResult(row["sequence_no"], "山城酒店 680元", "fake", "cached-ocr")
    parent_hash = sha256(row["content"]).hexdigest()
    repository.append_ocr_artifact(
        batch_id, row["slice_id"], ocr_result=ocr_result, source_hash=parent_hash,
        prompt_version="hotel-list-ocr-v2",
    )
    wrapped = f"[原图 {row['asset_sequence'] + 1} / 切片 {row['sequence_no'] + 1}]\n{ocr_result.text}"
    extraction, raw = await extractor.extract(wrapped)
    extraction_hash = sha256(wrapped.encode("utf-8")).hexdigest()
    repository.append_extraction_success(
        batch_id, row["slice_id"], extraction=extraction, raw_output=raw,
        source_hash=extraction_hash, extraction_provider="fake", extraction_model_id="list-extract",
        extraction_prompt_version=extractor.prompt_version,
    )
    with database.transaction() as connection:
        connection.execute("UPDATE hotel_list_slices SET status='pending' WHERE id=?", (row["slice_id"],))
    initial_model_calls = extractor.model.calls

    class NoOCR:
        async def recognize(self, _image): raise AssertionError("saved OCR should be reused")

    await HotelListPipeline(repository, extractor, ocr_provider=NoOCR()).process(job(batch_id))
    assert extractor.model.calls == initial_model_calls
    with database.connect() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM hotel_list_artifacts WHERE batch_id=? AND kind='ocr_text'", (batch_id,)
        ).fetchone()[0] == 1
        assert connection.execute(
            "SELECT COUNT(*) FROM hotel_list_artifacts WHERE batch_id=? AND kind='card_extraction_json'", (batch_id,)
        ).fetchone()[0] == 1
        assert connection.execute(
            "SELECT COUNT(*) FROM hotel_list_card_observations WHERE batch_id=?", (batch_id,)
        ).fetchone()[0] == len(extraction.cards)
        assert connection.execute(
            "SELECT status FROM hotel_list_slices WHERE id=?", (row["slice_id"],)
        ).fetchone()[0] == "succeeded"


@pytest.mark.asyncio
async def test_v2_extraction_artifact_is_not_reused_after_price_prompt_upgrade(tmp_path) -> None:
    database, _storage, repository, context = setup(tmp_path)
    batch_id = repository.create_images(
        "session", [ImageUpload(png(1080, 300), "image/png")], context=context,
        source_platform="ctrip", captured_at=__import__("datetime").datetime.now(__import__("datetime").timezone.utc),
    )
    row = repository.processing_inputs(batch_id)[0]
    extractor = HotelListCardExtractor(CardModel())
    ocr_result = OCRResult(row["sequence_no"], "山城酒店 680元", "fake", "cached-ocr")
    parent_hash = sha256(row["content"]).hexdigest()
    repository.append_ocr_artifact(
        batch_id, row["slice_id"], ocr_result=ocr_result, source_hash=parent_hash,
        prompt_version="hotel-list-ocr-v2",
    )
    wrapped = f"[原图 {row['asset_sequence'] + 1} / 切片 {row['sequence_no'] + 1}]\n{ocr_result.text}"
    extraction, raw = await extractor.extract(wrapped)
    extraction_hash = sha256(wrapped.encode("utf-8")).hexdigest()
    repository.append_extraction_success(
        batch_id, row["slice_id"], extraction=extraction, raw_output=raw,
        source_hash=extraction_hash, extraction_provider="fake", extraction_model_id="list-extract",
        extraction_prompt_version="hotel-list-card-extraction-v2",
    )
    with database.connect() as connection:
        old_artifact = connection.execute(
            "SELECT id,content_text,prompt_version FROM hotel_list_artifacts "
            "WHERE slice_id=? AND kind='card_extraction_json'", (row["slice_id"],)
        ).fetchone()
    assert old_artifact["prompt_version"] == "hotel-list-card-extraction-v2"
    with database.transaction() as connection:
        connection.execute("UPDATE hotel_list_slices SET status='pending' WHERE id=?", (row["slice_id"],))
    initial_model_calls = extractor.model.calls

    class NoOCR:
        async def recognize(self, _image): raise AssertionError("saved OCR should be reused")

    await HotelListPipeline(repository, extractor, ocr_provider=NoOCR()).process(job(batch_id))
    assert extractor.model.calls == initial_model_calls + 1
    with database.connect() as connection:
        artifacts = connection.execute(
            "SELECT id,content_text,prompt_version FROM hotel_list_artifacts "
            "WHERE slice_id=? AND kind='card_extraction_json' ORDER BY version", (row["slice_id"],)
        ).fetchall()
        assert len(artifacts) == 2
        assert dict(artifacts[0]) == dict(old_artifact)
        assert artifacts[1]["prompt_version"] == HotelListCardExtractor.prompt_version
        assert connection.execute(
            "SELECT COUNT(*) FROM hotel_list_artifacts WHERE batch_id=? AND kind='ocr_text'", (batch_id,)
        ).fetchone()[0] == 1


@pytest.mark.parametrize("mismatch", ["source_hash", "prompt_version"])
@pytest.mark.asyncio
async def test_extraction_artifact_is_not_reused_when_hash_or_prompt_differs(tmp_path, mismatch) -> None:
    database, _storage, repository, context = setup(tmp_path)
    batch_id = repository.create_images(
        "session", [ImageUpload(png(1080, 300), "image/png")], context=context,
        source_platform="ctrip", captured_at=__import__("datetime").datetime.now(__import__("datetime").timezone.utc),
    )
    row = repository.processing_inputs(batch_id)[0]
    extractor = HotelListCardExtractor(CardModel())
    ocr_result = OCRResult(row["sequence_no"], "山城酒店 680元", "fake", "cached-ocr")
    repository.append_ocr_artifact(
        batch_id, row["slice_id"], ocr_result=ocr_result,
        source_hash=sha256(row["content"]).hexdigest(), prompt_version="hotel-list-ocr-v2",
    )
    wrapped = f"[原图 {row['asset_sequence'] + 1} / 切片 {row['sequence_no'] + 1}]\n{ocr_result.text}"
    extraction, raw = await extractor.extract(wrapped)
    actual_hash = sha256(wrapped.encode("utf-8")).hexdigest()
    repository.append_extraction_success(
        batch_id, row["slice_id"], extraction=extraction, raw_output=raw,
        source_hash="stale-hash" if mismatch == "source_hash" else actual_hash,
        extraction_provider="fake", extraction_model_id="list-extract",
        extraction_prompt_version="old-prompt" if mismatch == "prompt_version" else extractor.prompt_version,
    )
    with database.transaction() as connection:
        connection.execute("UPDATE hotel_list_slices SET status='pending' WHERE id=?", (row["slice_id"],))
    initial_model_calls = extractor.model.calls

    class NoOCR:
        async def recognize(self, _image): raise AssertionError("saved OCR should be reused")

    await HotelListPipeline(repository, extractor, ocr_provider=NoOCR()).process(job(batch_id))
    assert extractor.model.calls == initial_model_calls + 1
    with database.connect() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM hotel_list_artifacts WHERE batch_id=? AND kind='card_extraction_json'", (batch_id,)
        ).fetchone()[0] == 2


@pytest.mark.asyncio
async def test_cached_extraction_parser_runtime_error_falls_back_to_new_extract(tmp_path, monkeypatch) -> None:
    database, _storage, repository, context = setup(tmp_path)
    batch_id = repository.create_images(
        "session", [ImageUpload(png(1080, 300), "image/png")], context=context,
        source_platform="ctrip", captured_at=__import__("datetime").datetime.now(__import__("datetime").timezone.utc),
    )
    row = repository.processing_inputs(batch_id)[0]
    extractor = HotelListCardExtractor(CardModel())
    ocr_result = OCRResult(row["sequence_no"], "山城酒店 680元", "fake", "cached-ocr")
    repository.append_ocr_artifact(
        batch_id, row["slice_id"], ocr_result=ocr_result,
        source_hash=sha256(row["content"]).hexdigest(), prompt_version="hotel-list-ocr-v2",
    )
    wrapped = f"[原图 {row['asset_sequence'] + 1} / 切片 {row['sequence_no'] + 1}]\n{ocr_result.text}"
    extraction, raw = await extractor.extract(wrapped)
    extraction_hash = sha256(wrapped.encode("utf-8")).hexdigest()
    repository.append_extraction_success(
        batch_id, row["slice_id"], extraction=extraction, raw_output=raw,
        source_hash=extraction_hash, extraction_provider="fake", extraction_model_id="list-extract",
        extraction_prompt_version=extractor.prompt_version,
    )
    with database.transaction() as connection:
        connection.execute("UPDATE hotel_list_slices SET status='pending' WHERE id=?", (row["slice_id"],))
    original_parse = HotelListCardExtractor._parse
    parse_calls = 0

    def fail_once(raw_output, source_text):
        nonlocal parse_calls
        parse_calls += 1
        if parse_calls == 1:
            raise RuntimeError("parser implementation changed")
        return original_parse(raw_output, source_text)

    monkeypatch.setattr(HotelListCardExtractor, "_parse", staticmethod(fail_once))

    class NoOCR:
        async def recognize(self, _image): raise AssertionError("saved OCR should be reused")

    initial_calls = extractor.model.calls
    await HotelListPipeline(repository, extractor, ocr_provider=NoOCR()).process(job(batch_id))
    assert parse_calls >= 2
    assert extractor.model.calls == initial_calls + 1
    with database.connect() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM hotel_list_artifacts WHERE batch_id=? AND kind='card_extraction_json'", (batch_id,)
        ).fetchone()[0] == 2
