"""Slice OCR and strict card extraction for one hotel-list batch."""

from hashlib import sha256
import asyncio
from io import BytesIO
import re

from PIL import Image

from ..adapters.extraction.hotel_list_extractor import HotelListCardExtractor
from ..adapters.ocr.base import OCRInput, OCRProvider, OCRProviderError, OCRResult
from ..models.jobs import JobTargetKind, JobType
from ..repositories.hotel_list_repository import HotelListRepository
from ..repositories.job_repository import Job
from .knowledge_pipeline import PipelineError


def split_ocr_subslices(content: bytes, *, max_height: int = 400) -> list[bytes]:
    """Split one persisted parent tile into ordered, non-overlapping OCR crops."""
    if max_height < 1:
        raise ValueError("max_height must be positive")
    with Image.open(BytesIO(content)) as source:
        source.load()
        image = source.convert("RGB")
    result: list[bytes] = []
    for start in range(0, image.height, max_height):
        stream = BytesIO()
        image.crop((0, start, image.width, min(image.height, start + max_height))).save(
            stream, format="PNG"
        )
        result.append(stream.getvalue())
    return result


def _aggregate_usage(results: list[OCRResult]) -> dict[str, int | None] | None:
    usages = [result.usage for result in results if result.usage is not None]
    if not usages:
        return None
    keys = sorted({key for usage in usages for key in usage})
    aggregated: dict[str, int | None] = {}
    for key in keys:
        values = [usage.get(key) for usage in usages]
        numeric = [value for value in values if isinstance(value, int)]
        aggregated[key] = sum(numeric) if numeric else None
    return aggregated


class HotelListPipeline:
    def __init__(self, repository: HotelListRepository, extractor: HotelListCardExtractor, *, ocr_provider: OCRProvider, ocr_fallback_provider: OCRProvider | None = None, ocr_concurrency: int = 4, parent_concurrency: int = 2) -> None:
        self.repository = repository; self.extractor = extractor
        self.ocr_provider = ocr_provider; self.ocr_fallback_provider = ocr_fallback_provider
        if not 1 <= ocr_concurrency <= 8:
            raise ValueError("OCR concurrency is outside supported range")
        if not 1 <= parent_concurrency <= 4:
            raise ValueError("parent concurrency is outside supported range")
        self.ocr_concurrency = ocr_concurrency
        self.parent_concurrency = parent_concurrency

    async def _recognize_one(self, image: OCRInput, semaphore: asyncio.Semaphore) -> tuple[OCRResult, bool]:
        async with semaphore:
            try:
                return await self.ocr_provider.recognize(image), False
            except OCRProviderError as exc:
                if self.ocr_fallback_provider is None or exc.code not in {
                    "ocr_timeout", "ocr_network_error", "ocr_rate_limited", "ocr_provider_unavailable",
                    "ocr_quota_exhausted",
                }:
                    raise
                # Keep the fallback inside the same global permit: primary and
                # fallback calls together never exceed the configured quota.
                return await self.ocr_fallback_provider.recognize(image), True

    async def _recognize_parent(
        self, content: bytes, sequence_no: int, *, ocr_semaphore: asyncio.Semaphore | None = None,
    ) -> tuple[OCRResult, bool]:
        crops = split_ocr_subslices(content)
        inputs = [
            OCRInput(
                sequence_no=index,
                content=crop,
                mime_type="image/png",
                sha256=sha256(crop).hexdigest(),
            )
            for index, crop in enumerate(crops)
        ]
        semaphore = ocr_semaphore or asyncio.Semaphore(self.ocr_concurrency)

        async def recognize(input_image: OCRInput):
            return await self._recognize_one(input_image, semaphore)

        results = await asyncio.gather(*(recognize(item) for item in inputs), return_exceptions=True)
        errors = [item for item in results if isinstance(item, BaseException)]
        if errors:
            raise errors[0]
        ocr_results = [item[0] for item in results]
        degraded = any(item[1] for item in results)
        if any(result.sequence_no != index for index, result in enumerate(ocr_results)):
            raise OCRProviderError("ocr_response_invalid", "OCR 子切片顺序非法", retryable=False)
        providers = sorted({result.provider for result in ocr_results})
        models = sorted({result.model_id for result in ocr_results})
        combined = "\n".join(result.text for result in ocr_results)
        return OCRResult(
            sequence_no=sequence_no,
            text=combined,
            provider=providers[0] if len(providers) == 1 else "mixed:" + ",".join(providers),
            model_id=models[0] if len(models) == 1 else "mixed:" + ",".join(models),
            confidence=min((result.confidence for result in ocr_results if result.confidence is not None), default=None),
            usage=_aggregate_usage(ocr_results),
        ), degraded

    async def process(self, job: Job) -> None:
        if job.target_kind != JobTargetKind.HOTEL_LIST_BATCH or job.job_type != JobType.HOTEL_LIST_PROCESS:
            raise PipelineError("hotel_list_job_invalid", "酒店列表任务非法", retryable=False)
        inputs = self.repository.processing_inputs(job.target_id)
        # Parent tiles are pipelined, but every child OCR request shares this
        # single semaphore (including fallback requests) so total provider
        # concurrency remains capped at the pre-existing value of four.
        ocr_semaphore = asyncio.Semaphore(self.ocr_concurrency)
        parent_semaphore = asyncio.Semaphore(self.parent_concurrency)

        async def process_parent(row: dict) -> None:
            async with parent_semaphore:
                self.repository.mark_slice_processing(row["slice_id"])
                try:
                    cached = row.get("ocr_artifact")
                    if cached:
                        ocr_result = OCRResult(
                            row["sequence_no"], cached["content_text"], cached["provider"], cached["model_id"]
                        )
                        degraded = ":fallback" in cached["prompt_version"]
                    else:
                        ocr_result, degraded = await self._recognize_parent(
                            row["content"], row["sequence_no"], ocr_semaphore=ocr_semaphore
                        )
                        self.repository.append_ocr_artifact(
                            job.target_id, row["slice_id"], ocr_result=ocr_result,
                            source_hash=sha256(row["content"]).hexdigest(),
                            prompt_version="hotel-list-ocr-v2" + (":fallback" if degraded else ""),
                        )
                except Exception as exc:
                    self.repository.save_processing_failure(
                        job.target_id, "slice", row["slice_id"], self._failure_code(exc, "hotel_list_ocr_failed")
                    )
                    return
                wrapped = f"[原图 {row['asset_sequence'] + 1} / 切片 {row['sequence_no'] + 1}]\n{ocr_result.text}"
                extraction_source_hash = sha256(wrapped.encode("utf-8")).hexdigest()
                try:
                    cached_extraction = self.repository.matching_extraction_artifact(
                        row["slice_id"], source_hash=extraction_source_hash,
                        prompt_version=self.extractor.prompt_version,
                    )
                    if cached_extraction is not None:
                        try:
                            extraction = self.extractor._parse(cached_extraction["content_text"], wrapped)
                        except Exception:
                            # A parser contract may have changed while the old
                            # artifact remains immutable; only then request a
                            # fresh extraction under the current code.
                            cached_extraction = None
                    if cached_extraction is not None:
                        self.repository.mark_reused_extraction_success(
                            job.target_id, row["slice_id"], artifact_id=cached_extraction["id"],
                            extraction=extraction,
                        )
                    else:
                        extraction, raw = await self.extractor.extract(wrapped)
                        self.repository.append_extraction_success(
                            job.target_id, row["slice_id"], extraction=extraction, raw_output=raw,
                            source_hash=extraction_source_hash,
                            extraction_provider=self.extractor.model.provider,
                            extraction_model_id=self.extractor.model.model_id,
                            extraction_prompt_version=self.extractor.prompt_version,
                        )
                except Exception as exc:
                    self.repository.save_processing_failure(
                        job.target_id, "slice", row["slice_id"], self._failure_code(exc, "hotel_list_extraction_failed")
                    )

        await asyncio.gather(*(process_parent(row) for row in inputs))
        self.repository.finish_processing(job.target_id)

    @staticmethod
    def _failure_code(error: Exception, fallback: str) -> str:
        code = getattr(error, "code", None)
        if isinstance(code, str) and re.fullmatch(r"[a-zA-Z0-9_]{1,100}", code):
            return code
        return fallback
