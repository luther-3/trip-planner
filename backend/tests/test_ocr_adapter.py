from io import BytesIO
import asyncio
import json
from pathlib import Path

import httpx
from PIL import Image
import pytest

from app.adapters.ocr.base import OCRInput, OCRProviderError, OCRResult
from app.adapters.ocr.vision_api import VisionAPIProvider
from app.db import Database
from app.repositories.knowledge_item_repository import KnowledgeItemRepository
from app.services.ocr_service import OCRService
from app.services.ocr_batch import OCRBatchProcessor
from app.storage.knowledge_storage import ImageUpload, KnowledgeStorage


def png_bytes(color: str) -> bytes:
    stream = BytesIO()
    Image.new("RGB", (4, 4), color).save(stream, format="PNG")
    return stream.getvalue()


class RecordingProvider:
    def __init__(self, model_id: str, *, failure_code: str | None = None, failure_at: int = 0):
        self.model_id = model_id
        self.failure_code = failure_code
        self.failure_at = failure_at
        self.calls: list[int] = []

    async def recognize(self, image: OCRInput) -> OCRResult:
        self.calls.append(image.sequence_no)
        if self.failure_code and image.sequence_no == self.failure_at:
            raise OCRProviderError(
                self.failure_code,
                "sanitized failure",
                retryable=self.failure_code in {
                    "ocr_timeout", "ocr_network_error", "ocr_rate_limited", "ocr_provider_unavailable"
                },
            )
        return OCRResult(image.sequence_no, f"{self.model_id}-{image.sequence_no}", "fake", self.model_id)


def batch_inputs() -> list[OCRInput]:
    return [
        OCRInput(0, b"first-private-image", "image/png", "hash-1"),
        OCRInput(1, b"second-private-image", "image/png", "hash-2"),
    ]


@pytest.mark.asyncio
async def test_batch_primary_success_never_calls_fallback() -> None:
    primary = RecordingProvider("primary")
    fallback = RecordingProvider("fallback")
    result = await OCRBatchProcessor(primary, fallback).recognize(batch_inputs())
    assert primary.calls == [0, 1]
    assert fallback.calls == []
    assert result.degraded is False
    assert result.primary_error_code is None
    assert result.actual_model_id == "primary"
    assert [item.model_id for item in result.results] == ["primary", "primary"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_code",
    ["ocr_timeout", "ocr_network_error", "ocr_rate_limited", "ocr_provider_unavailable", "ocr_quota_exhausted"],
)
async def test_batch_retriable_primary_failure_restarts_entire_fallback_batch(error_code: str) -> None:
    primary = RecordingProvider("primary", failure_code=error_code, failure_at=1)
    fallback = RecordingProvider("fallback")
    result = await OCRBatchProcessor(primary, fallback).recognize(batch_inputs())
    assert primary.calls == [0, 1]
    assert fallback.calls == [0, 1]
    assert result.degraded is True
    assert result.primary_error_code == error_code
    assert result.actual_model_id == "fallback"
    assert [item.text for item in result.results] == ["fallback-0", "fallback-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_code",
    ["ocr_auth_failed", "ocr_request_rejected", "ocr_response_invalid", "ocr_empty_text"],
)
async def test_batch_permanent_primary_failure_never_calls_fallback(error_code: str) -> None:
    primary = RecordingProvider("primary", failure_code=error_code)
    fallback = RecordingProvider("fallback")
    with pytest.raises(OCRProviderError, match="sanitized"):
        await OCRBatchProcessor(primary, fallback).recognize(batch_inputs())
    assert fallback.calls == []


@pytest.mark.asyncio
async def test_batch_fallback_failure_is_not_retried_or_switched_back() -> None:
    primary = RecordingProvider("primary", failure_code="ocr_timeout")
    fallback = RecordingProvider("fallback", failure_code="ocr_network_error")
    with pytest.raises(OCRProviderError) as caught:
        await OCRBatchProcessor(primary, fallback).recognize(batch_inputs())
    assert caught.value.code == "ocr_network_error"
    assert primary.calls == [0]
    assert fallback.calls == [0]


@pytest.mark.asyncio
async def test_concurrent_batches_do_not_share_degraded_state() -> None:
    class ContentAwarePrimary:
        model_id = "primary"

        async def recognize(self, image: OCRInput) -> OCRResult:
            if image.content == b"needs-fallback":
                raise OCRProviderError("ocr_timeout", "timeout", retryable=True)
            return OCRResult(image.sequence_no, "primary-text", "fake", self.model_id)

    class Fallback:
        model_id = "fallback"

        async def recognize(self, image: OCRInput) -> OCRResult:
            return OCRResult(image.sequence_no, "fallback-text", "fake", self.model_id)

    processor = OCRBatchProcessor(ContentAwarePrimary(), Fallback())
    primary_result, fallback_result = await asyncio.gather(
        processor.recognize([OCRInput(0, b"primary-ok", "image/png", "one")]),
        processor.recognize([OCRInput(0, b"needs-fallback", "image/png", "two")]),
    )
    assert (primary_result.degraded, primary_result.actual_model_id) == (False, "primary")
    assert (fallback_result.degraded, fallback_result.actual_model_id) == (True, "fallback")


@pytest.mark.asyncio
async def test_vision_adapter_sends_image_without_exposing_it_in_result() -> None:
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "西湖日落"}}]})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = VisionAPIProvider(
        base_url="https://vision.invalid/v1", api_key="secret", model_id="vision-model",
        timeout=10, client=client,
    )
    result = await provider.recognize(OCRInput(0, b"private-image", "image/png", "hash"))
    await client.aclose()
    assert result.text == "西湖日落"
    assert "data:image/png;base64," in seen["messages"][0]["content"][1]["image_url"]["url"]
    assert "private-image" not in repr(result)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "code", "retryable"),
    [(401, "ocr_auth_failed", False), (429, "ocr_rate_limited", True), (503, "ocr_provider_unavailable", True)],
)
async def test_provider_statuses_map_to_stable_errors(status: int, code: str, retryable: bool) -> None:
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(status, text="sensitive provider body"))
    )
    provider = VisionAPIProvider(
        base_url="https://vision.invalid/v1", api_key="secret", model_id="vision-model",
        timeout=10, client=client,
    )
    with pytest.raises(OCRProviderError) as caught:
        await provider.recognize(OCRInput(0, b"x", "image/png", "hash"))
    await client.aclose()
    assert (caught.value.code, caught.value.retryable) == (code, retryable)
    assert "sensitive" not in str(caught.value)


@pytest.mark.asyncio
async def test_provider_distinguishes_quota_exhaustion_from_auth_failure() -> None:
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(
            403,
            json={"error": {
                "code": "insufficient_quota",
                "message": "sensitive account and billing details",
            }},
        ))
    )
    provider = VisionAPIProvider(
        base_url="https://vision.invalid/v1", api_key="secret", model_id="vision-model",
        timeout=10, client=client,
    )
    with pytest.raises(OCRProviderError) as caught:
        await provider.recognize(OCRInput(0, b"x", "image/png", "hash"))
    await client.aclose()
    assert (caught.value.code, caught.value.retryable) == ("ocr_quota_exhausted", False)
    assert "sensitive" not in str(caught.value)


@pytest.mark.asyncio
async def test_ocr_service_preserves_order_is_atomic_and_caches(tmp_path: Path) -> None:
    database = Database(tmp_path)
    database.initialize()
    storage = KnowledgeStorage(
        tmp_path, max_bytes=10000, max_count=4, max_pixels=1000, quota_bytes=100000
    )
    item_id = KnowledgeItemRepository(database, storage).create_images(
        [ImageUpload(png_bytes("red"), "image/png"), ImageUpload(png_bytes("blue"), "image/png")]
    ).item_id

    class FakeProvider:
        model_id = "fake-v1"
        calls = 0

        async def recognize(self, image: OCRInput) -> OCRResult:
            self.calls += 1
            return OCRResult(image.sequence_no, f"第{image.sequence_no + 1}页", "fake", self.model_id)

    provider = FakeProvider()
    service = OCRService(database, provider, storage.root)
    first = await service.process_item(item_id)
    second = await service.process_item(item_id)
    assert first == second == "[图片 1]\n第1页\n\n[图片 2]\n第2页"
    assert provider.calls == 2
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM knowledge_artifacts").fetchone()[0] == 3


@pytest.mark.asyncio
async def test_single_image_failure_leaves_no_partial_artifacts(tmp_path: Path) -> None:
    database = Database(tmp_path)
    database.initialize()
    storage = KnowledgeStorage(
        tmp_path, max_bytes=10000, max_count=4, max_pixels=1000, quota_bytes=100000
    )
    item_id = KnowledgeItemRepository(database, storage).create_images(
        [ImageUpload(png_bytes("red"), "image/png"), ImageUpload(png_bytes("blue"), "image/png")]
    ).item_id

    class FailingProvider:
        model_id = "fake-v1"

        async def recognize(self, image: OCRInput) -> OCRResult:
            if image.sequence_no == 1:
                raise OCRProviderError("ocr_empty_text", "empty", retryable=False)
            return OCRResult(image.sequence_no, "ok", "fake", self.model_id)

    with pytest.raises(OCRProviderError):
        await OCRService(database, FailingProvider(), storage.root).process_item(item_id)
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM knowledge_artifacts").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_knowledge_fallback_artifact_is_consistent_and_never_used_as_primary_cache(
    tmp_path: Path,
) -> None:
    database = Database(tmp_path)
    database.initialize()
    storage = KnowledgeStorage(
        tmp_path, max_bytes=10000, max_count=4, max_pixels=1000, quota_bytes=100000
    )
    item_id = KnowledgeItemRepository(database, storage).create_images(
        [ImageUpload(png_bytes("red"), "image/png"), ImageUpload(png_bytes("blue"), "image/png")]
    ).item_id
    primary = RecordingProvider("primary", failure_code="ocr_timeout", failure_at=1)
    fallback = RecordingProvider("fallback")
    service = OCRService(database, primary, storage.root, fallback)

    await service.process_item(item_id)
    await service.process_item(item_id)

    assert primary.calls == [0, 1, 0, 1]
    assert fallback.calls == [0, 1, 0, 1]
    with database.connect() as connection:
        artifacts = connection.execute(
            "SELECT kind,model_id,prompt_version FROM knowledge_artifacts WHERE item_id=?",
            (item_id,),
        ).fetchall()
    assert len(artifacts) == 6
    assert {row["model_id"] for row in artifacts} == {"fallback"}
    assert {row["prompt_version"] for row in artifacts} == {"ocr-transcribe-v1:fallback"}
