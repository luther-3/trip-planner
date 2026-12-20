from datetime import date, datetime, timezone
from io import BytesIO
import json

from PIL import Image
import pytest

from app.adapters.extraction.hotel_extractor import HotelExtractor
from app.adapters.ocr.base import OCRProviderError, OCRResult
from app.db import Database
from app.models.hotels import HotelSearchContext, TransportPreference
from app.repositories.hotel_import_repository import HotelImportRepository
from app.storage.hotel_storage import HotelStorage
from app.storage.image_storage import ImageUpload
from app.services.hotel_import_pipeline import HotelImportPipeline

from test_hotel_extraction import FakeModel, SOURCE, offer_payload


def png_bytes() -> bytes:
    stream = BytesIO()
    Image.new("RGB", (8, 6), "red").save(stream, format="PNG")
    return stream.getvalue()


def setup_repository(tmp_path) -> tuple[Database, HotelImportRepository]:
    database = Database(tmp_path)
    database.initialize()
    context = HotelSearchContext(
        check_in_date=date(2026, 9, 1),
        check_out_date=date(2026, 9, 3),
        adults=2,
        children=0,
        rooms=1,
        currency="CNY",
        max_total_price_minor=200000,
        transportation=TransportPreference.PUBLIC_TRANSIT,
        center_preference=True,
    )
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) VALUES ('trip',NULL,'now','now',1,'杭州','2026-09-01','2026-09-03','{}')"
        )
        connection.execute(
            "INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) VALUES ('version','trip',1,1,'plan','杭州','2026-09-01','2026-09-03','{}','now')"
        )
        connection.execute("UPDATE trips SET current_version_id='version' WHERE id='trip'")
        connection.execute(
            "INSERT INTO hotel_search_sessions(id,trip_id,trip_version_id,trip_version_no,plan_hash,status,transportation,context_json,context_hash,config_snapshot,idempotency_key_hash,request_hash,created_at,updated_at) VALUES ('session','trip','version',1,'plan','ready','public_transit',?,'context','{}','idem','request','now','now')",
            (context.model_dump_json(),),
        )
    storage = HotelStorage(
        tmp_path, max_bytes=1000, max_count=4, max_pixels=1000, quota_bytes=10000
    )
    return database, HotelImportRepository(database, storage)


@pytest.mark.asyncio
async def test_text_import_runs_received_processing_review_required(tmp_path) -> None:
    database, repository = setup_repository(tmp_path)
    created = repository.create_text(
        "session",
        SOURCE,
        purpose="main",
        source_platform="ctrip",
        captured_at=datetime.now(timezone.utc),
    )
    assert created.status == "received" and created.reused is False
    duplicate = repository.create_text(
        "session",
        SOURCE,
        purpose="main",
        source_platform="ctrip",
        captured_at=datetime.now(timezone.utc),
    )
    assert duplicate.import_id == created.import_id and duplicate.reused is True

    model = FakeModel(
        [json.dumps({"offers": [offer_payload()]}, ensure_ascii=False)]
    )
    pipeline = HotelImportPipeline(
        repository, HotelExtractor(model), ocr_provider=None
    )
    job = repository.jobs.lease_next("worker", lease_seconds=60)
    assert job is not None
    await pipeline.process(job)
    with database.connect() as connection:
        imported = connection.execute(
            "SELECT status FROM hotel_imports WHERE id=?", (created.import_id,)
        ).fetchone()
        artifact = connection.execute(
            "SELECT kind,content_text FROM hotel_import_artifacts WHERE import_id=?",
            (created.import_id,),
        ).fetchone()
    assert imported["status"] == "review_required"
    assert artifact["kind"] == "extraction_json"
    assert "BROKEN_OUTPUT" not in artifact["content_text"]


@pytest.mark.asyncio
async def test_image_import_uses_fake_ocr_then_shared_extract_job(tmp_path) -> None:
    database, repository = setup_repository(tmp_path)
    created = repository.create_images(
        "session",
        [ImageUpload(png_bytes(), "image/png")],
        purpose="main",
        source_platform="meituan",
        captured_at=datetime.now(timezone.utc),
    )

    class FakeOCR:
        model_id = "fake-ocr"

        async def recognize(self, image):
            return OCRResult(image.sequence_no, SOURCE, "fake", self.model_id)

    image_offer = offer_payload()
    for span in image_offer["evidence_spans"].values():
        span["start"] += len("[图片 1]\n")
        span["end"] += len("[图片 1]\n")
    model = FakeModel(
        [json.dumps({"offers": [image_offer]}, ensure_ascii=False)]
    )
    pipeline = HotelImportPipeline(
        repository, HotelExtractor(model), ocr_provider=FakeOCR()
    )
    ocr_job = repository.jobs.lease_next("worker", lease_seconds=60)
    assert ocr_job is not None
    await pipeline.process(ocr_job)
    assert repository.jobs.succeed(ocr_job.id, "worker") is True
    extract_job = repository.jobs.lease_next("worker", lease_seconds=60)
    assert extract_job is not None
    await pipeline.process(extract_job)
    with database.connect() as connection:
        assert [
            row[0]
            for row in connection.execute(
                "SELECT kind FROM hotel_import_artifacts WHERE import_id=? ORDER BY created_at,kind",
                (created.import_id,),
            )
        ] == ["ocr_text", "extraction_json"]
        assert connection.execute(
            "SELECT status FROM hotel_imports WHERE id=?", (created.import_id,)
        ).fetchone()[0] == "review_required"


@pytest.mark.asyncio
async def test_hotel_ocr_restarts_whole_batch_with_fallback(tmp_path) -> None:
    database, repository = setup_repository(tmp_path)
    created = repository.create_images(
        "session",
        [ImageUpload(png_bytes(), "image/png"), ImageUpload(png_bytes(), "image/png")],
        purpose="main",
        source_platform="meituan",
        captured_at=datetime.now(timezone.utc),
    )

    class PrimaryOCR:
        model_id = "primary"

        def __init__(self):
            self.calls = []

        async def recognize(self, image):
            self.calls.append(image.sequence_no)
            if image.sequence_no == 1:
                raise OCRProviderError("ocr_timeout", "timeout", retryable=True)
            return OCRResult(image.sequence_no, "discarded", "fake", self.model_id)

    class FallbackOCR:
        model_id = "fallback"

        def __init__(self):
            self.calls = []

        async def recognize(self, image):
            self.calls.append(image.sequence_no)
            text = SOURCE if image.sequence_no == 0 else "附页"
            return OCRResult(image.sequence_no, text, "fake", self.model_id)

    primary = PrimaryOCR()
    fallback = FallbackOCR()
    image_offer = offer_payload()
    for span in image_offer["evidence_spans"].values():
        span["start"] += len("[图片 1]\n")
        span["end"] += len("[图片 1]\n")
    pipeline = HotelImportPipeline(
        repository,
        HotelExtractor(
            FakeModel([json.dumps({"offers": [image_offer]}, ensure_ascii=False)])
        ),
        ocr_provider=primary,
        ocr_fallback_provider=fallback,
    )
    job = repository.jobs.lease_next("worker", lease_seconds=60)
    assert job is not None
    await pipeline.process(job)
    assert repository.jobs.succeed(job.id, "worker") is True
    extract_job = repository.jobs.lease_next("worker", lease_seconds=60)
    assert extract_job is not None
    await pipeline.process(extract_job)

    assert primary.calls == [0, 1]
    assert fallback.calls == [0, 1]
    with database.connect() as connection:
        artifact = connection.execute(
            "SELECT content_text,model_id,prompt_version FROM hotel_import_artifacts WHERE import_id=? AND kind='ocr_text'",
            (created.import_id,),
        ).fetchone()
    assert artifact["content_text"] == f"[图片 1]\n{SOURCE}\n\n[图片 2]\n附页"
    assert artifact["model_id"] == "fallback"
    assert artifact["prompt_version"] == "hotel-ocr-transcribe-v1:fallback"
    with database.connect() as connection:
        assert connection.execute(
            "SELECT status FROM hotel_imports WHERE id=?", (created.import_id,)
        ).fetchone()[0] == "review_required"
        assert connection.execute(
            "SELECT COUNT(*) FROM hotel_offer_snapshots WHERE import_id=?", (created.import_id,)
        ).fetchone()[0] == 0
