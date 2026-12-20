"""Provider-neutral evidence contracts."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from ...models.audit import AuthorityLevel, EvidenceSourceKind, SourceAttemptStatus


@dataclass(frozen=True)
class FactCandidate:
    source_kind: EvidenceSourceKind
    authority_level: AuthorityLevel
    source_ref: str
    fact: dict[str, Any]
    captured_at: datetime
    valid_until: datetime | None = None
    source_url: str | None = None
    title: str | None = None
    excerpt: str | None = None


@dataclass(frozen=True)
class SourceFailure:
    status: SourceAttemptStatus
    error_code: str
    message: str
    retryable: bool = False


class EvidenceProvider(Protocol):
    async def lookup(self, query: dict[str, Any]) -> list[FactCandidate] | SourceFailure: ...
