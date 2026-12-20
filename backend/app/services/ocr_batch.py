"""Provider-neutral, whole-batch OCR fallback orchestration."""

from dataclasses import dataclass

from ..adapters.ocr.base import OCRInput, OCRProvider, OCRProviderError, OCRResult


FALLBACK_ERROR_CODES = frozenset(
    {
        "ocr_timeout",
        "ocr_network_error",
        "ocr_rate_limited",
        "ocr_provider_unavailable",
        "ocr_quota_exhausted",
    }
)


@dataclass(frozen=True)
class OCRBatchResult:
    results: tuple[OCRResult, ...]
    degraded: bool
    primary_error_code: str | None
    actual_model_id: str


class OCRBatchProcessor:
    """Run one ordered provider batch, restarting once on an allowed failure."""

    def __init__(self, primary: OCRProvider, fallback: OCRProvider | None = None) -> None:
        self.primary = primary
        self.fallback = fallback

    async def recognize(self, images: list[OCRInput]) -> OCRBatchResult:
        if not images:
            raise ValueError("OCR batch must contain at least one image")
        try:
            results = await self._run(self.primary, images)
        except OCRProviderError as exc:
            if self.fallback is None or exc.code not in FALLBACK_ERROR_CODES:
                raise
            fallback_results = await self._run(self.fallback, images)
            return self._result(
                fallback_results,
                degraded=True,
                primary_error_code=exc.code,
            )
        return self._result(results, degraded=False, primary_error_code=None)

    @staticmethod
    async def _run(provider: OCRProvider, images: list[OCRInput]) -> list[OCRResult]:
        results: list[OCRResult] = []
        for image in images:
            result = await provider.recognize(image)
            if result.sequence_no != image.sequence_no:
                raise OCRProviderError(
                    "ocr_response_invalid",
                    "OCR 服务返回的图片顺序非法",
                    retryable=False,
                )
            results.append(result)
        return results

    @staticmethod
    def _result(
        results: list[OCRResult],
        *,
        degraded: bool,
        primary_error_code: str | None,
    ) -> OCRBatchResult:
        model_ids = {result.model_id for result in results}
        providers = {result.provider for result in results}
        if len(model_ids) != 1 or len(providers) != 1:
            raise OCRProviderError(
                "ocr_response_invalid",
                "OCR 批次返回的模型元数据不一致",
                retryable=False,
            )
        return OCRBatchResult(
            results=tuple(results),
            degraded=degraded,
            primary_error_code=primary_error_code,
            actual_model_id=results[0].model_id,
        )
