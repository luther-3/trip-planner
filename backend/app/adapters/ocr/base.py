"""Provider-neutral OCR contracts."""

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class OCRInput:
    sequence_no: int
    content: bytes
    mime_type: str
    sha256: str


@dataclass(frozen=True)
class OCRResult:
    sequence_no: int
    text: str
    provider: str
    model_id: str
    confidence: float | None = None
    usage: dict[str, int | None] | None = None


class OCRProviderError(RuntimeError):
    def __init__(self, code: str, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable


class OCRProvider(Protocol):
    async def recognize(self, image: OCRInput) -> OCRResult: ...
