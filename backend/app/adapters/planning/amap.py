"""Structured, budgeted AMap adapter for the initial Planner."""

from __future__ import annotations

import asyncio
import contextvars
from datetime import date, timedelta
import inspect
import re
from typing import Any

from ...models.planning import ProviderBudget, ProviderStatus, PlanningProviderResult
from ...models.schemas import Location, POIInfo, WeatherInfo
from ...services.amap_service import AmapService, AmapServiceError
from ...services.entity_resolution import normalize_name
from .base import PlanningMapProvider, PlanningMapSnapshot


class AmapPlanningMapProvider:
    """Use the in-process Python AMap service, never a subprocess tool."""

    provider_name = "amap"
    _NON_ATTRACTION_TYPES = (
        "地名地址信息",
        "道路附属设施",
        "交通设施服务",
    )
    _PRIMARY_ATTRACTION_TYPES = (
        "风景名胜",
        "科教文化服务",
        "公园广场",
        "购物服务;商场",
        "购物服务;特色商业街",
        "体育休闲服务",
    )
    _DETAIL_NAME_MARKERS = (
        "停车场",
        "出入口",
        "打卡点",
        "观景",
        "售票处",
        "入口",
        "出口",
        "店)",
        "店）",
    )

    def __init__(
        self,
        service: AmapService | None,
        *,
        max_external_calls: int = 2,
        max_calls: int | None = None,
    ) -> None:
        self.service = service
        self.max_external_calls = max(0, int(max_external_calls if max_calls is None else max_calls))
        # The default Planner instance is shared by the app.  Keep accounting
        # request/task-local so concurrent requests cannot reset one another's
        # budget.
        self._calls_used = contextvars.ContextVar(
            f"planning_map_calls_{id(self)}", default=0
        )

    @property
    def calls_used(self) -> int:
        return self._calls_used.get()

    def reset_budget(self) -> None:
        self._calls_used.set(0)

    def resume_budget(self, used: int) -> None:
        """Continue one request budget across separate synchronous async bridges."""

        normalized = int(used)
        if normalized < 0 or normalized > self.max_external_calls:
            raise ValueError("invalid provider call budget offset")
        self._calls_used.set(normalized)

    def _budget(self, used: int | None = None) -> ProviderBudget:
        current = self._calls_used.get()
        return ProviderBudget(self.max_external_calls, current if used is None else used)

    def _claim_call(self) -> int | None:
        current = self._calls_used.get()
        if current >= self.max_external_calls:
            return None
        current += 1
        self._calls_used.set(current)
        return current

    def _unavailable(
        self,
        *,
        purpose: str,
        captured_at: str,
        error_code: str,
    ) -> PlanningProviderResult[Any]:
        return PlanningProviderResult(
            provider=self.provider_name,
            purpose=purpose,
            status=ProviderStatus.UNAVAILABLE,
            data=[],
            source_ref=None,
            captured_at=captured_at,
            budget=self._budget(),
            error_code=error_code,
        )

    def _budget_exhausted(self, *, purpose: str, captured_at: str) -> PlanningProviderResult[Any]:
        return PlanningProviderResult(
            provider=self.provider_name,
            purpose=purpose,
            status=ProviderStatus.FAILED,
            data=[],
            source_ref=None,
            captured_at=captured_at,
            budget=self._budget(),
            error_code="planning_call_budget_exhausted",
        )

    def _configured(self, *, purpose: str, captured_at: str) -> PlanningProviderResult[Any] | None:
        if self.service is None or not getattr(self.service, "is_configured", True):
            return self._unavailable(
                purpose=purpose,
                captured_at=captured_at,
                error_code="amap_not_configured",
            )
        return None

    @staticmethod
    def _now() -> str:
        return PlanningProviderResult.now()

    @staticmethod
    def _source_ref(kind: str, city: str) -> str:
        # Keep source refs stable and free of API keys or raw provider payloads.
        return f"amap:{kind}:{city}"

    @staticmethod
    def _is_timeout(error: BaseException) -> bool:
        cause = getattr(error, "__cause__", None)
        return (
            isinstance(error, TimeoutError)
            or isinstance(cause, TimeoutError)
            or "timeout" in type(error).__name__.casefold()
            or "timeout" in type(cause).__name__.casefold()
            or "timeout" in str(error).casefold()
        )

    @classmethod
    def _is_primary_attraction_type(cls, poi_type: str) -> bool:
        """Return whether an AMap type belongs to the attraction domain."""

        normalized = str(poi_type or "")
        if any(normalized.startswith(prefix) for prefix in cls._NON_ATTRACTION_TYPES):
            return False
        return any(prefix in normalized for prefix in cls._PRIMARY_ATTRACTION_TYPES)

    async def search_attractions(
        self, city: str, keywords: str = "景点"
    ) -> PlanningProviderResult[list[POIInfo]]:
        captured_at = self._now()
        unavailable = self._configured(purpose="attractions", captured_at=captured_at)
        if unavailable is not None:
            return unavailable
        if self._claim_call() is None:
            return self._budget_exhausted(purpose="attractions", captured_at=captured_at)
        try:
            rows = await asyncio.to_thread(self.service.search_poi, keywords or "景点", city, True)
        except TimeoutError:
            return PlanningProviderResult(
                provider=self.provider_name,
                purpose="attractions",
                status=ProviderStatus.FAILED,
                data=[],
                source_ref=None,
                captured_at=captured_at,
                budget=self._budget(),
                error_code="amap_timeout",
            )
        except (AmapServiceError, OSError, ValueError) as exc:
            return PlanningProviderResult(
                provider=self.provider_name,
                purpose="attractions",
                status=ProviderStatus.FAILED,
                data=[],
                source_ref=None,
                captured_at=captured_at,
                budget=self._budget(),
                error_code="amap_timeout" if self._is_timeout(exc) else "amap_attractions_failed",
            )
        except Exception:
            # Provider implementation details must not escape the boundary.
            return PlanningProviderResult(
                provider=self.provider_name,
                purpose="attractions",
                status=ProviderStatus.FAILED,
                data=[],
                source_ref=None,
                captured_at=captured_at,
                budget=self._budget(),
                error_code="amap_attractions_failed",
            )

        unique: list[POIInfo] = []
        seen: set[str] = set()
        for item in rows or []:
            row = item if isinstance(item, POIInfo) else POIInfo.model_validate(item)
            # A keyword search is not a type guarantee.  Keep only primary
            # attraction classes and explicitly reject restaurant (050),
            # accommodation (100), ordinary retail, transport and address
            # POIs before exposing facts to the Planner.
            if (
                not row.id
                or row.id in seen
                or not self._is_primary_attraction_type(row.type)
            ):
                continue
            seen.add(row.id)
            unique.append(row)
        status = ProviderStatus.SUCCESS if unique else ProviderStatus.FAILED
        return PlanningProviderResult(
            provider=self.provider_name,
            purpose="attractions",
            status=status,
            data=unique,
            source_ref=self._source_ref("poi-search", city) if unique else None,
            captured_at=captured_at,
            budget=self._budget(),
            error_code=None if unique else "amap_attractions_not_found",
        )

    async def verify_attractions(
        self, city: str, names: tuple[str, ...]
    ) -> PlanningProviderResult[list[POIInfo]]:
        """Verify a bounded set of local attraction names through AMap.

        The generic attraction search is intentionally not treated as proof
        for a knowledge entity. Each requested name gets one bounded AMap
        lookup and is admitted only when exactly one normalized-name POI with
        an id is returned. Zero or multiple matches stay unverified.
        """

        captured_at = self._now()
        requested: list[str] = []
        seen_names: set[str] = set()
        for value in tuple(names or ())[:5]:
            name = str(value or "").strip()
            normalized = normalize_name(name)
            if not normalized or normalized in seen_names:
                continue
            seen_names.add(normalized)
            requested.append(name)
        if not requested:
            return PlanningProviderResult(
                provider=self.provider_name,
                purpose="knowledge_attractions",
                status=ProviderStatus.SUCCESS,
                data=[],
                source_ref=None,
                captured_at=captured_at,
                budget=self._budget(),
            )
        unavailable = self._configured(
            purpose="knowledge_attractions", captured_at=captured_at
        )
        if unavailable is not None:
            return unavailable

        verified: list[POIInfo] = []
        missing: list[str] = []
        seen_ids: set[str] = set()
        for index, name in enumerate(requested):
            if self._claim_call() is None:
                missing.extend(requested[index:])
                break
            try:
                rows = await asyncio.to_thread(self.service.search_poi, name, city, True)
                candidates: list[tuple[int, POIInfo]] = []
                for item in rows or []:
                    poi = item if isinstance(item, POIInfo) else POIInfo.model_validate(item)
                    score = self._attraction_identity_score(name, poi)
                    if score:
                        candidates.append((score, poi))
                # Accept only a unique highest-scoring non-road POI. This
                # covers safe names such as “十八梯”→“重庆十八梯传统风貌区”
                # without using model-generated aliases or edit distance.
                if not candidates:
                    missing.append(name)
                    continue
                top_score = max(score for score, _poi in candidates)
                top = [poi for score, poi in candidates if score == top_score]
                if len(top) != 1 or top[0].id in seen_ids:
                    missing.append(name)
                    continue
                seen_ids.add(top[0].id)
                verified.append(top[0])
            except Exception:
                # Keep provider internals outside Planner context. The missing
                # name remains considered-only and is visible via provenance.
                missing.append(name)

        status = ProviderStatus.SUCCESS if not missing else ProviderStatus.PARTIAL
        return PlanningProviderResult(
            provider=self.provider_name,
            purpose="knowledge_attractions",
            status=status,
            data=verified,
            source_ref=self._source_ref("poi-verify", city) if verified else None,
            captured_at=captured_at,
            budget=self._budget(),
            error_code=None if status == ProviderStatus.SUCCESS else "amap_knowledge_attractions_partial",
            missing=tuple(missing),
        )

    @classmethod
    def _attraction_identity_score(cls, requested: str, poi: POIInfo) -> int:
        """Rank a main POI deterministically; return zero for unsafe identities."""

        poi_type = str(poi.type or "")
        if not poi.id or not cls._is_primary_attraction_type(poi_type):
            return 0
        left = normalize_name(requested)
        right = normalize_name(poi.name)
        if not left or not right:
            return 0
        if left == right:
            score = 100
        else:
            shorter, longer = sorted((left, right), key=len)
            if len(shorter) < 3 or shorter not in longer:
                return 0
            score = 60
        if any(token in poi_type for token in ("购物中心", "特色商业街", "植物园", "博物馆")):
            score += 25
        elif "风景名胜" in poi_type or "公园" in poi_type:
            score += 10
        if any(marker in str(poi.name) for marker in ("传统风貌区", "崖壁步道", "步行街")):
            score += 20
        if any(marker in str(poi.name) for marker in cls._DETAIL_NAME_MARKERS):
            score -= 30
        if re.search(r"[A-Za-zＡ-Ｚａ-ｚ][馆区]", str(poi.name)):
            score -= 20
        return max(0, score)

    async def get_weather(
        self, city: str, start_date: str, end_date: str
    ) -> PlanningProviderResult[list[WeatherInfo]]:
        captured_at = self._now()
        unavailable = self._configured(purpose="weather", captured_at=captured_at)
        if unavailable is not None:
            return unavailable
        if self._claim_call() is None:
            return self._budget_exhausted(purpose="weather", captured_at=captured_at)
        try:
            rows = await asyncio.to_thread(self.service.get_weather, city)
        except TimeoutError:
            return PlanningProviderResult(
                provider=self.provider_name,
                purpose="weather",
                status=ProviderStatus.FAILED,
                data=[],
                source_ref=None,
                captured_at=captured_at,
                budget=self._budget(),
                error_code="amap_timeout",
            )
        except (AmapServiceError, OSError, ValueError) as exc:
            return PlanningProviderResult(
                provider=self.provider_name,
                purpose="weather",
                status=ProviderStatus.FAILED,
                data=[],
                source_ref=None,
                captured_at=captured_at,
                budget=self._budget(),
                error_code="amap_timeout" if self._is_timeout(exc) else "amap_weather_failed",
            )
        except Exception:
            return PlanningProviderResult(
                provider=self.provider_name,
                purpose="weather",
                status=ProviderStatus.FAILED,
                data=[],
                source_ref=None,
                captured_at=captured_at,
                budget=self._budget(),
                error_code="amap_weather_failed",
            )

        expected = self._dates(start_date, end_date)
        by_date: dict[str, WeatherInfo] = {}
        for item in rows or []:
            weather = item if isinstance(item, WeatherInfo) else WeatherInfo.model_validate(item)
            if weather.date in expected:
                by_date.setdefault(weather.date, weather)
        data = [by_date[item] for item in expected if item in by_date]
        missing = tuple(item for item in expected if item not in by_date)
        status = ProviderStatus.SUCCESS if not missing else ProviderStatus.PARTIAL
        if not data:
            status = ProviderStatus.PARTIAL
        return PlanningProviderResult(
            provider=self.provider_name,
            purpose="weather",
            status=status,
            data=data,
            source_ref=self._source_ref("weather", city) if data else None,
            captured_at=captured_at,
            budget=self._budget(),
            error_code=None if data and status == ProviderStatus.SUCCESS else "amap_weather_partial",
            missing=missing,
        )

    async def attractions(
        self, city: str, keywords: str = "景点"
    ) -> PlanningProviderResult[list[POIInfo]]:
        """Short alias for callers that model the provider as a fact source."""
        return await self.search_attractions(city, keywords)

    async def search_poi(
        self, city: str, keywords: str = "景点"
    ) -> PlanningProviderResult[list[POIInfo]]:
        """Compatibility alias that still returns the structured result."""
        return await self.search_attractions(city, keywords)

    async def weather(
        self, city: str, start_date: str, end_date: str
    ) -> PlanningProviderResult[list[WeatherInfo]]:
        return await self.get_weather(city, start_date, end_date)

    async def route(
        self, origin: Location, destination: Location, *, city: str, mode: str
    ) -> PlanningProviderResult[dict]:
        captured_at = self._now()
        unavailable = self._configured(purpose="route", captured_at=captured_at)
        if unavailable is not None:
            return unavailable
        if self._claim_call() is None:
            return self._budget_exhausted(purpose="route", captured_at=captured_at)
        try:
            result = await asyncio.to_thread(
                self.service.plan_route_coordinates, origin, destination, city, mode
            )
        except TimeoutError:
            return PlanningProviderResult(
                provider=self.provider_name,
                purpose="route",
                status=ProviderStatus.FAILED,
                data={},
                source_ref=None,
                captured_at=captured_at,
                budget=self._budget(),
                error_code="amap_timeout",
            )
        except (AmapServiceError, OSError, ValueError) as exc:
            return PlanningProviderResult(
                provider=self.provider_name,
                purpose="route",
                status=ProviderStatus.FAILED,
                data={},
                source_ref=None,
                captured_at=captured_at,
                budget=self._budget(),
                error_code="amap_timeout" if self._is_timeout(exc) else "amap_route_failed",
            )
        except Exception:
            return PlanningProviderResult(
                provider=self.provider_name,
                purpose="route",
                status=ProviderStatus.FAILED,
                data={},
                source_ref=None,
                captured_at=captured_at,
                budget=self._budget(),
                error_code="amap_route_failed",
            )
        return PlanningProviderResult(
            provider=self.provider_name,
            purpose="route",
            status=ProviderStatus.SUCCESS,
            data=dict(result or {}),
            source_ref=f"amap:route:{city}",
            captured_at=captured_at,
            budget=self._budget(),
        )

    async def collect(
        self,
        *,
        city: str,
        start_date: str,
        end_date: str,
        keywords: str = "景点",
    ) -> PlanningMapSnapshot:
        self.reset_budget()
        attractions = await self.search_attractions(city, keywords)
        weather = await self.get_weather(city, start_date, end_date)
        return PlanningMapSnapshot(attractions=attractions, weather=weather)

    def collect_sync(self, **kwargs: Any) -> PlanningMapSnapshot:
        return asyncio.run(self.collect(**kwargs))

    @staticmethod
    def _dates(start_date: str, end_date: str) -> list[str]:
        try:
            start = date.fromisoformat(start_date)
            end = date.fromisoformat(end_date)
        except ValueError:
            return []
        if end < start:
            return []
        return [(start + timedelta(days=index)).isoformat() for index in range((end - start).days + 1)]


# Both spellings are kept as a small compatibility convenience for adapters
# imported by downstream tests and local experiments.
AmapPlanningProvider = AmapPlanningMapProvider
