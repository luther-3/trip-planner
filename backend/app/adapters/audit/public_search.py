"""Optional public search contract; no provider or credentials by default."""

from dataclasses import dataclass
from typing import Protocol

from ...models.audit import SourceAttemptStatus
from .base import SourceFailure


@dataclass(frozen=True)
class SearchQuery:
    text: str
    city: str | None = None


@dataclass(frozen=True)
class CallBudget:
    remaining: int


@dataclass(frozen=True)
class SearchHit:
    title: str
    url: str
    snippet: str = ""


class PublicSearchProvider(Protocol):
    async def search_official_sources(self, query: SearchQuery, budget: CallBudget) -> list[SearchHit] | SourceFailure: ...


class DisabledPublicSearchProvider:
    async def search_official_sources(self, query: SearchQuery, budget: CallBudget) -> SourceFailure:
        return SourceFailure(SourceAttemptStatus.NOT_CONFIGURED, "search_not_configured", "公开搜索未配置", False)


class FakePublicSearchProvider:
    def __init__(self, hits: list[SearchHit] | None = None) -> None:
        self.hits = hits or []

    async def search_official_sources(self, query: SearchQuery, budget: CallBudget) -> list[SearchHit]:
        return self.hits[: max(0, budget.remaining)]
