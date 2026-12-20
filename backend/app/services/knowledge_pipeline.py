"""Execution contract and orchestrator used by the knowledge worker."""

from typing import Protocol

from ..repositories.knowledge_job_repository import KnowledgeJob
from ..models.knowledge import JobType
from ..repositories.knowledge_job_repository import KnowledgeJobRepository, is_current_knowledge_job
from ..repositories.knowledge_item_repository import KnowledgeItemRepository
from ..repositories.knowledge_repository import KnowledgeRepository
from ..adapters.extraction.knowledge_extractor import ExtractionError, KnowledgeExtractor
from ..adapters.ocr.base import OCRProviderError
from .ocr_service import OCRService


class PipelineError(RuntimeError):
    def __init__(self, code: str, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable


class KnowledgePipeline(Protocol):
    async def process(self, job: KnowledgeJob) -> None: ...


class PendingKnowledgePipeline:
    """Safe placeholder until OCR and extraction stages are wired."""

    async def process(self, job: KnowledgeJob) -> None:
        raise PipelineError(
            "pipeline_stage_unavailable",
            f"任务阶段 {job.job_type.value} 尚未启用",
            retryable=False,
        )


class DefaultKnowledgePipeline:
    def __init__(
        self,
        *,
        item_repository: KnowledgeItemRepository,
        job_repository: KnowledgeJobRepository,
        knowledge_repository: KnowledgeRepository,
        extractor: KnowledgeExtractor,
        ocr_service: OCRService | None,
        max_attempts: int,
    ) -> None:
        self.item_repository = item_repository
        self.job_repository = job_repository
        self.knowledge_repository = knowledge_repository
        self.extractor = extractor
        self.ocr_service = ocr_service
        self.max_attempts = max_attempts

    async def process(self, job: KnowledgeJob) -> None:
        if not self._mark_processing(job):
            return
        try:
            if job.job_type == JobType.OCR:
                if self.ocr_service is None:
                    raise PipelineError("ocr_not_configured", "OCR 尚未配置", retryable=False)
                await self.ocr_service.process_item(job.item_id, job=job)
                with self.item_repository.database.transaction() as connection:
                    self.job_repository.enqueue_followup_if_current(
                        connection, job, JobType.EXTRACT, max_attempts=self.max_attempts
                    )
            elif job.job_type == JobType.EXTRACT:
                source_text, source_kind = self.knowledge_repository.source_text(job.item_id)
                extraction, raw = await self.extractor.extract(source_text)
                self.knowledge_repository.persist_extraction(
                    job.item_id,
                    source_text,
                    extraction,
                    raw,
                    self.extractor.model,
                    self.extractor.prompt_version,
                    forced_review_reason=(
                        "ocr_fallback" if source_kind == "ocr_fallback" else None
                    ),
                    job=job,
                )
            elif job.job_type == JobType.PURGE:
                self.item_repository.purge_expired()
            else:
                raise PipelineError("job_type_unsupported", "不支持的知识任务类型", retryable=False)
        except OCRProviderError as exc:
            self._mark_failed(job, exc.code, str(exc))
            raise PipelineError(exc.code, str(exc), retryable=exc.retryable) from exc
        except ExtractionError as exc:
            self._mark_failed(job, exc.code, str(exc))
            raise PipelineError(exc.code, str(exc), retryable=exc.retryable) from exc
        except PipelineError as exc:
            self._mark_failed(job, exc.code, str(exc))
            raise
        except Exception:
            self._mark_failed(job, "unexpected_pipeline_error", "知识处理发生未预期错误")
            raise

    def _mark_processing(self, job: KnowledgeJob) -> bool:
        with self.item_repository.database.transaction() as connection:
            if not is_current_knowledge_job(connection, job):
                return False
            if job.job_type == JobType.PURGE:
                return True
            item = connection.execute(
                "SELECT status FROM knowledge_items WHERE id=?", (job.item_id,)
            ).fetchone()
            if item is None or item["status"] == "recycled":
                return False
            result = connection.execute(
                """UPDATE knowledge_items SET status = 'processing', failure_code = NULL,
                   failure_message = NULL, updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                   WHERE id = ? AND status != 'recycled'""",
                (job.item_id,),
            )
            return result.rowcount == 1

    def _mark_failed(self, job: KnowledgeJob, code: str, message: str) -> None:
        if job.job_type == JobType.PURGE:
            return
        with self.item_repository.database.transaction() as connection:
            item = connection.execute(
                "SELECT status FROM knowledge_items WHERE id=?", (job.item_id,)
            ).fetchone()
            if item is None or item["status"] == "recycled":
                return
            if not is_current_knowledge_job(connection, job):
                return
            connection.execute(
                """UPDATE knowledge_items SET status = 'failed', failure_code = ?, failure_message = ?,
                   updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE id = ? AND status != 'recycled'""",
                (code, message[:500], job.item_id),
            )
