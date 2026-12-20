"""OCR and strict extraction stages for hotel imports on the shared worker."""

from hashlib import sha256
import json

from ..adapters.extraction.hotel_extractor import HotelExtractionError, HotelExtractor
from ..adapters.ocr.base import OCRInput, OCRProvider, OCRProviderError
from ..models.hotels import HotelArtifactKind
from ..models.jobs import JobTargetKind, JobType
from ..repositories.hotel_import_repository import HotelImportRepository
from ..repositories.job_repository import Job
from .knowledge_pipeline import PipelineError
from .ocr_batch import OCRBatchProcessor


class HotelImportPipeline:
    def __init__(
        self,
        repository: HotelImportRepository,
        extractor: HotelExtractor,
        *,
        ocr_provider: OCRProvider | None,
        ocr_fallback_provider: OCRProvider | None = None,
    ) -> None:
        self.repository = repository
        self.extractor = extractor
        self.ocr_provider = ocr_provider
        self.ocr_fallback_provider = ocr_fallback_provider

    async def process(self, job: Job) -> None:
        if job.target_kind != JobTargetKind.HOTEL_IMPORT:
            raise PipelineError(
                "hotel_job_target_invalid", "酒店导入任务目标非法", retryable=False
            )
        self.repository.mark_processing(job.target_id)
        try:
            if job.job_type == JobType.HOTEL_OCR:
                await self._ocr(job.target_id)
                self.repository.jobs.enqueue(
                    JobTargetKind.HOTEL_IMPORT,
                    job.target_id,
                    JobType.HOTEL_EXTRACT,
                    max_attempts=self.repository.job_max_attempts,
                )
            elif job.job_type == JobType.HOTEL_EXTRACT:
                await self._extract(job.target_id)
            else:
                raise PipelineError(
                    "hotel_job_type_invalid", "酒店导入任务类型非法", retryable=False
                )
        except OCRProviderError as exc:
            self.repository.mark_failed(job.target_id, exc.code, str(exc))
            raise PipelineError(exc.code, str(exc), retryable=exc.retryable) from exc
        except HotelExtractionError as exc:
            self.repository.mark_failed(job.target_id, exc.code, str(exc))
            raise PipelineError(exc.code, str(exc), retryable=exc.retryable) from exc
        except PipelineError as exc:
            self.repository.mark_failed(job.target_id, exc.code, str(exc))
            raise
        except Exception:
            self.repository.mark_failed(
                job.target_id, "hotel_pipeline_failed", "酒店导入处理失败"
            )
            raise

    async def _ocr(self, import_id: str) -> None:
        if self.ocr_provider is None:
            raise PipelineError("ocr_not_configured", "OCR 尚未配置", retryable=False)
        assets = self.repository.load_assets(import_id)
        if not assets:
            raise PipelineError(
                "hotel_import_not_ready", "酒店截图导入没有图片", retryable=False
            )
        batch = await OCRBatchProcessor(
            self.ocr_provider, self.ocr_fallback_provider
        ).recognize(
            [
                OCRInput(sequence_no, content, mime_type, content_hash)
                for _, sequence_no, content, mime_type, content_hash in assets
            ]
        )
        results = batch.results
        normalized = "\n\n".join(
            f"[图片 {result.sequence_no + 1}]\n{result.text}" for result in results
        )
        combined_hash = sha256(
            "".join(asset[4] for asset in assets).encode("ascii")
        ).hexdigest()
        first = results[0]
        self.repository.append_artifact(
            import_id,
            kind=HotelArtifactKind.OCR_TEXT,
            content_text=normalized,
            provider=first.provider,
            model_id=first.model_id,
            prompt_version=(
                "hotel-ocr-transcribe-v1:fallback"
                if batch.degraded
                else "hotel-ocr-transcribe-v1"
            ),
            source_hash=combined_hash,
        )

    async def _extract(self, import_id: str) -> None:
        source_text = self.repository.source_text(import_id)
        result, _raw = await self.extractor.extract(source_text)
        normalized = json.dumps(
            result.model_dump(mode="json"),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        self.repository.append_artifact(
            import_id,
            kind=HotelArtifactKind.EXTRACTION_JSON,
            content_text=normalized,
            provider=self.extractor.model.provider,
            model_id=self.extractor.model.model_id,
            prompt_version=self.extractor.prompt_version,
            source_hash=sha256(source_text.encode("utf-8")).hexdigest(),
        )
