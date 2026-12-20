"""Interfaces for bounded, structured planning map providers."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Protocol

from ...models.planning import PlanningProviderResult
from ...models.schemas import Location, POIInfo, WeatherInfo


@dataclass(frozen=True)
class PlanningMapSnapshot:
    """The bounded map facts needed by the initial Planner call."""

    attractions: PlanningProviderResult[list[POIInfo]]
    weather: PlanningProviderResult[list[WeatherInfo]]
    # Optional exact-name checks for local attraction knowledge.  These are
    # separate from the generic POI search so a model cannot treat an
    # unverified knowledge name as a provider fact.
    knowledge_attractions: PlanningProviderResult[list[POIInfo]] | None = None

    @property
    def sources(self) -> tuple[PlanningProviderResult[object], ...]:
        return tuple(
            item
            for item in (self.attractions, self.weather, self.knowledge_attractions)
            if item is not None
        )

    @property
    def call_budget(self) -> int:
        return max(item.budget.limit for item in self.sources)

    @property
    def calls_used(self) -> int:
        return max(item.budget.used for item in self.sources)


class PlanningMapProvider(Protocol):
    """Strongly typed map boundary for the core trip Planner.

    Implementations may add bounded route support for later planning slices,
    but hotel search is intentionally absent from this interface.
    """

    max_external_calls: int

    async def search_attractions(
        self, city: str, keywords: str = "景点"
    ) -> PlanningProviderResult[list[POIInfo]]:
        ...

    async def verify_attractions(
        self, city: str, names: tuple[str, ...]
    ) -> PlanningProviderResult[list[POIInfo]]:
        """Verify at most a small set of exact-name knowledge candidates."""
        ...

    async def get_weather(
        self, city: str, start_date: str, end_date: str
    ) -> PlanningProviderResult[list[WeatherInfo]]:
        ...

    async def route(
        self, origin: Location, destination: Location, *, city: str, mode: str
    ) -> PlanningProviderResult[dict]:
        ...

    async def collect(
        self,
        *,
        city: str,
        start_date: str,
        end_date: str,
        keywords: str = "景点",
    ) -> PlanningMapSnapshot:
        ...
