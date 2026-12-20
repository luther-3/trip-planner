"""Bounded Amap facts for hotel discovery and route decisions."""

import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
import json
import re
from dataclasses import dataclass

from ...models.schemas import Location
from ...services.amap_service import AmapService, AmapServiceError


class HotelAmapError(RuntimeError):
    def __init__(self, code: str, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable


@dataclass(frozen=True)
class HotelPOI:
    poi_id: str
    name: str
    address: str
    longitude: float
    latitude: float
    # Keep the category optional so existing fakes and persisted callers that
    # construct the original five-field value remain compatible.
    poi_type: str = ""

    @property
    def location(self) -> Location:
        return Location(longitude=self.longitude, latitude=self.latitude)


_COMMERCIAL_TYPE_LEAVES = ("商场", "购物中心", "商业街", "特色商业街")
_COMMERCIAL_NAME_MARKERS = (
    "商场", "购物中心", "商业综合体", "商业街", "特色商业街", "步行街", "商圈",
    "万达广场", "天街",
)
_ORDINARY_RETAIL_MARKERS = (
    "珠宝", "便利店", "便利", "超市", "专卖店", "药店", "手机店", "零售",
)


def is_commercial_complex_or_street(name: object, poi_type: object) -> bool:
    """Require a mall/street-level POI signal, not bare first-level 060000."""

    name_text = str(name or "")
    type_parts = [part.strip() for part in str(poi_type or "").split(";") if part.strip()]
    typed = len(type_parts) >= 2 and any(
        marker in part for part in type_parts[1:] for marker in _COMMERCIAL_TYPE_LEAVES
    )
    named = any(marker in name_text for marker in _COMMERCIAL_NAME_MARKERS)
    # Do not upgrade a normal jewellery/convenience/specialty retailer just
    # because a provider response also contains a broad shopping parent type.
    if any(marker in name_text for marker in _ORDINARY_RETAIL_MARKERS):
        return False
    return typed or named


@dataclass(frozen=True)
class HotelRouteFact:
    distance_meters: int
    duration_seconds: int
    walking_distance_meters: int
    transfer_count: int
    mode: str


class HotelAmapProvider:
    def __init__(self, service: AmapService | None) -> None:
        self.service = service

    @asynccontextmanager
    async def discovery_scope(self):
        """Use a task-scoped HTTP pool when the wrapped service provides one."""

        scope_factory = getattr(self.service, "request_scope", None)
        if callable(scope_factory):
            async with scope_factory() as scope:
                yield scope
        else:
            yield None

    def _configured(self) -> AmapService:
        if self.service is None or not self.service.is_configured:
            raise HotelAmapError("amap_not_configured", "高德地图尚未配置", retryable=False)
        return self.service

    @staticmethod
    async def _to_thread(service: AmapService, method, *args, **kwargs):
        submit_scoped = getattr(service, "run_in_request_scope", None)
        if callable(submit_scoped):
            return await submit_scoped(method, *args, **kwargs)
        return await asyncio.to_thread(method, *args, **kwargs)

    async def nearby_hotels(
        self, location: Location, *, radius_meters: int = 3000, limit: int = 20
    ) -> list[HotelPOI]:
        return await self._nearby(
            location, keywords="酒店", types="100000", radius_meters=radius_meters, limit=limit
        )

    async def nearby_metro_entrances(
        self, location: Location, *, radius_meters: int = 3000, limit: int = 20
    ) -> list[HotelPOI]:
        return await self._nearby(
            location,
            keywords="地铁站 出入口",
            types="150500",
            radius_meters=radius_meters,
            limit=limit,
        )

    async def nearby_labels(
        self, location: Location, *, radius_meters: int = 1500, limit: int = 5
    ) -> list[HotelPOI]:
        return await self._nearby(
            location, keywords="商圈", types="", radius_meters=radius_meters, limit=limit
        )

    async def nearby_commercial_supply(
        self, location: Location, *, radius_meters: int = 1800, limit: int = 30
    ) -> list[HotelPOI]:
        """Return one bounded, typed supply snapshot around an area candidate.

        Commercial maturity is deliberately evaluated from a combination of
        commercial-complex/street, dining, and hotel POIs.  Keeping the three
        categories in one provider call gives the area pipeline a clear call
        budget and prevents a raw POI count from being mistaken for a mature
        visitor-oriented neighbourhood.
        """

        return await self._nearby(
            location,
            # AMap treats a non-empty text keyword as an AND-like text
            # search.  Supplying both keyword text and a type union therefore
            # returns no rows in some cities; the type union already scopes
            # the three supply classes we need.
            keywords="",
            types="060000|050000|100000",
            radius_meters=radius_meters,
            limit=limit,
        )

    async def search_commercial_hubs(self, city: str, *, limit: int = 20) -> list[HotelPOI]:
        """Search city-wide mall/street hubs once, then keep only safe POIs."""

        service = self._configured()
        bounded_limit = min(max(1, int(limit)), 20)
        try:
            rows = await self._to_thread(service, service.search_poi, "购物中心", city, True)
        except AmapServiceError as exc:
            raise HotelAmapError(
                "amap_unavailable", "高德城市商业枢纽搜索不可用", retryable=True
            ) from exc
        except Exception as exc:
            raise HotelAmapError(
                "amap_unavailable", "高德城市商业枢纽搜索不可用", retryable=True
            ) from exc
        result: list[HotelPOI] = []
        seen: set[str] = set()
        for row in rows or []:
            if (
                not row.id
                or row.id in seen
                or not is_commercial_complex_or_street(row.name, row.type)
                or row.location is None
            ):
                continue
            seen.add(row.id)
            result.append(
                HotelPOI(
                    row.id,
                    row.name,
                    row.address,
                    row.location.longitude,
                    row.location.latitude,
                    row.type,
                )
            )
            if len(result) >= bounded_limit:
                break
        return result

    async def search_city_core(
        self, city: str, name: str, *, limit: int = 20
    ) -> list[HotelPOI]:
        """Search a proposed city-core name for provider verification.

        The name is only a lookup hint.  Callers still have to apply an exact
        identity check before persisting the result in the city-core cache.
        """

        service = self._configured()
        try:
            rows = await self._to_thread(service, service.search_poi, name, city, True)
        except AmapServiceError as exc:
            raise HotelAmapError(
                "amap_unavailable", "高德城市核心搜索不可用", retryable=True
            ) from exc
        except Exception as exc:
            raise HotelAmapError(
                "amap_unavailable", "高德城市核心搜索不可用", retryable=True
            ) from exc
        result: list[HotelPOI] = []
        seen: set[str] = set()
        for row in rows or []:
            if not row.id or row.id in seen:
                continue
            seen.add(row.id)
            result.append(
                HotelPOI(
                    row.id,
                    row.name,
                    row.address,
                    row.location.longitude,
                    row.location.latitude,
                    row.type,
                )
            )
            if len(result) >= min(max(1, int(limit)), 20):
                break
        return result

    async def _nearby(
        self,
        location: Location,
        *,
        keywords: str,
        types: str,
        radius_meters: int,
        limit: int,
    ) -> list[HotelPOI]:
        service = self._configured()
        try:
            rows = await self._to_thread(
                service,
                service.search_poi_around,
                location,
                keywords=keywords,
                types=types,
                radius=radius_meters,
                offset=min(limit, 20),
            )
        except AmapServiceError as exc:
            raise HotelAmapError("amap_unavailable", "高德地点搜索不可用", retryable=True) from exc
        except Exception as exc:
            raise HotelAmapError("amap_unavailable", "高德地点搜索不可用", retryable=True) from exc
        seen: set[str] = set()
        result: list[HotelPOI] = []
        for row in rows:
            if not row.id or row.id in seen:
                continue
            seen.add(row.id)
            result.append(
                HotelPOI(
                    row.id,
                    row.name,
                    row.address,
                    row.location.longitude,
                    row.location.latitude,
                    row.type,
                )
            )
            if len(result) >= limit:
                break
        return result

    async def route(
        self, origin: Location, destination: Location, *, city: str, mode: str
    ) -> HotelRouteFact:
        service = self._configured()
        try:
            result = await self._to_thread(
                service,
                service.plan_route_coordinates, origin, destination, city, mode
            )
        except AmapServiceError as exc:
            message = str(exc)
            not_found = "没有返回" in message or "无法解析" in message
            raise HotelAmapError(
                "hotel_route_unavailable" if not_found else "amap_unavailable",
                "高德路线不可用",
                retryable=not not_found,
            ) from exc
        except Exception as exc:
            raise HotelAmapError("amap_unavailable", "高德路线不可用", retryable=True) from exc
        return HotelRouteFact(
            int(result["distance"]),
            int(result["duration"]),
            int(result.get("walking_distance", 0)),
            int(result.get("transfer_count", 0)),
            mode,
        )


class HotelListAmapPrescreenProvider:
    """Resolve exact AMap properties and collect real route facts for list prescreen."""

    def __init__(
        self, database, properties, provider: HotelAmapProvider, *, route_concurrency: int = 2,
    ) -> None:
        if type(route_concurrency) is not int or not 1 <= route_concurrency <= 4:
            raise ValueError("route_concurrency must be an integer from 1 to 4")
        self.database=database; self.properties=properties; self.provider=provider
        self.route_concurrency = route_concurrency
        self._task_scope_active = ContextVar(
            f"hotel_list_prescreen_scope_{id(self)}", default=False,
        )

    @asynccontextmanager
    async def discovery_scope(self):
        """Share the underlying provider's optional task scope with the thin pipeline."""

        scope_factory = getattr(self.provider, "discovery_scope", None)
        if callable(scope_factory):
            async with scope_factory() as scope:
                token = self._task_scope_active.set(scope is not None)
                try:
                    yield scope
                finally:
                    self._task_scope_active.reset(token)
        else:
            token = self._task_scope_active.set(False)
            try:
                yield None
            finally:
                self._task_scope_active.reset(token)

    @staticmethod
    def _name(value): return re.sub(r"[^0-9a-z\u4e00-\u9fff]","",value.casefold())

    @staticmethod
    def _branch(value: str) -> str | None:
        matches=re.findall(r"[（(]([^）)]+)[）)]",value)
        branch=matches[-1] if matches else None
        return HotelListAmapPrescreenProvider._name(branch) if branch and ("店" in branch or "机场" in branch or "站" in branch) else None

    @classmethod
    def match_score(cls, ota_name: str, amap_name: str) -> int:
        left,right=cls._name(ota_name),cls._name(amap_name)
        if left==right: return 100
        left_branch,right_branch=cls._branch(ota_name),cls._branch(amap_name)
        if left_branch and right_branch and left_branch!=right_branch: return 0
        shorter,longer=sorted((left,right),key=len)
        if shorter and shorter in longer and len(shorter)/len(longer)>=0.75: return 90
        return 0

    async def resolve(self, name: str, context: dict) -> list[str]:
        city=context["_city"]; normalized=self._name(name)
        with self.database.connect() as connection:
            rows=connection.execute("SELECT id,canonical_name FROM hotel_properties WHERE city=? AND resolution_status='resolved'",(city,)).fetchall()
        exact=[row["id"] for row in rows if self._name(row["canonical_name"])==normalized]
        if exact: return exact
        service=self.provider._configured()
        try: pois=await self.provider._to_thread(service,service.search_poi,name,city,True)
        except Exception as exc: raise HotelAmapError("amap_unavailable","高德酒店搜索不可用",retryable=True) from exc
        ranked=sorted(((self.match_score(name,poi.name),poi) for poi in pois),key=lambda item:(-item[0],item[1].id))
        qualified=[item for item in ranked if item[0]>=90]
        if not qualified: return []
        top_score=qualified[0][0]
        selected=[poi for score,poi in qualified if score==top_score]
        return [self.properties.create_resolved_amap(city=city,name=poi.name,address=poi.address,longitude=poi.location.longitude,latitude=poi.location.latitude,amap_poi_id=poi.id) for poi in selected]

    async def prescreen(self, property_id: str, context: dict):
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT longitude,latitude FROM hotel_properties "
                "WHERE id=? AND resolution_status='resolved'",
                (property_id,),
            ).fetchone()
        if row is None or row["longitude"] is None:
            return None

        hotel = Location(longitude=row["longitude"], latitude=row["latitude"])
        plan = json.loads(context["_plan_json"])
        transportation = context["transportation"]
        mode = "transit" if transportation == "public_transit" else "driving"
        city = context["_city"]
        calls = 0
        total = 0
        worst = 0
        transfers = 0
        metro = None
        active_routes = 0
        route_peak = 0
        safe_errors: dict[str, int] = {}
        cache_counts = {"hit": 0, "join": 0}
        route_cache: dict[tuple, HotelRouteFact] = {}
        route_inflight: dict[tuple, asyncio.Task] = {}
        route_tasks: set[asyncio.Task] = set()

        # Real AMap calls outside the thin task scope retain their old serial
        # path, where there is no scoped pacer.  Fakes remain pool-optional.
        scoped = self._task_scope_active.get()
        effective_concurrency = self.route_concurrency
        cache_enabled = True
        if isinstance(self.provider, HotelAmapProvider) and not scoped:
            effective_concurrency = 1
            cache_enabled = False
        route_semaphore = asyncio.Semaphore(effective_concurrency)

        async def cancel_and_wait(tasks) -> None:
            selected = {task for task in tasks if task is not None}

            async def cleanup() -> None:
                pending = [task for task in selected if not task.done()]
                for task in pending:
                    task.cancel()
                if selected:
                    await asyncio.gather(*selected, return_exceptions=True)

            cleanup_task = asyncio.create_task(cleanup())
            cancellation = None
            while not cleanup_task.done():
                try:
                    await asyncio.shield(cleanup_task)
                except asyncio.CancelledError as exc:
                    cancellation = exc
            cleanup_task.result()
            if cancellation is not None:
                raise cancellation

        async def cancel_route_tasks() -> None:
            await cancel_and_wait(tuple(route_tasks))

        async def gather_ordered(coroutines):
            coroutines = list(coroutines)
            if not coroutines:
                return []
            if effective_concurrency == 1:
                # The legacy real-provider path outside a task scope remains
                # truly serial: a failure cannot start a later direction.
                results = []
                for index, coroutine in enumerate(coroutines):
                    try:
                        results.append(await coroutine)
                    except BaseException:
                        for unstarted in coroutines[index + 1:]:
                            close = getattr(unstarted, "close", None)
                            if callable(close):
                                close()
                        await cancel_route_tasks()
                        raise
                return results
            tasks = [asyncio.create_task(coroutine) for coroutine in coroutines]
            try:
                # We await each bounded sibling so in-scope to_thread work is
                # fully accounted before another hotel begins.  Exceptions are
                # inspected in input order instead of silently swallowed.
                results = await asyncio.gather(*tasks, return_exceptions=True)
                failure = next(
                    (result for result in results if isinstance(result, BaseException)),
                    None,
                )
                if failure is not None:
                    raise failure
                return results
            except BaseException:
                await cancel_and_wait(tasks)
                await cancel_route_tasks()
                raise

        async def perform_route(origin, destination, *, route_mode):
            nonlocal active_routes, route_peak
            async with route_semaphore:
                active_routes += 1
                route_peak = max(route_peak, active_routes)
                try:
                    return await self.provider.route(
                        origin, destination, city=city, mode=route_mode,
                    )
                except HotelAmapError as exc:
                    code = exc.code if exc.code in {
                        "amap_not_configured", "amap_unavailable", "hotel_route_unavailable",
                    } else "other"
                    safe_errors[code] = min(1_000_000, safe_errors.get(code, 0) + 1)
                    raise
                finally:
                    active_routes -= 1

        async def cached_route(origin, destination, *, route_mode, travel_date):
            nonlocal cache_counts
            if not cache_enabled:
                return await perform_route(origin, destination, route_mode=route_mode)
            key = (
                "route", city, route_mode, str(travel_date or ""),
                float(origin.longitude), float(origin.latitude),
                float(destination.longitude), float(destination.latitude),
            )
            if key in route_cache:
                cache_counts["hit"] = min(1_000_000, cache_counts["hit"] + 1)
                return route_cache[key]
            inflight = route_inflight.get(key)
            if inflight is not None:
                cache_counts["join"] = min(1_000_000, cache_counts["join"] + 1)
                return await asyncio.shield(inflight)

            async def perform_and_cache():
                task = asyncio.current_task()
                try:
                    result = await perform_route(origin, destination, route_mode=route_mode)
                    route_cache[key] = result
                    return result
                finally:
                    if route_inflight.get(key) is task:
                        route_inflight.pop(key, None)
                    if task is not None:
                        route_tasks.discard(task)

            task = asyncio.create_task(perform_and_cache())
            route_inflight[key] = task
            route_tasks.add(task)
            return await asyncio.shield(task)

        async def commute_route(origin, destination, *, travel_date):
            try:
                route = await cached_route(
                    origin, destination, route_mode=mode, travel_date=travel_date,
                )
            except HotelAmapError as exc:
                if transportation != "public_transit" or exc.code != "hotel_route_unavailable":
                    raise _RouteRejected("route is not eligible for walking fallback") from exc
                route = await cached_route(
                    origin, destination, route_mode="walking", travel_date=travel_date,
                )
                if route.distance_meters > 2000:
                    raise _RouteRejected("walking fallback exceeds 2 km")
            return route, 1

        def publish_route_observation(*, include_safe_errors: bool = False) -> None:
            observation = context.get("_hotel_route_observation")
            if not isinstance(observation, dict):
                return
            if route_peak:
                current_peak = observation.get("route_peak_concurrency")
                if not isinstance(current_peak, int) or isinstance(current_peak, bool):
                    current_peak = 0
                observation["route_peak_concurrency"] = max(current_peak, route_peak)
            observed_cache = observation.get("cache")
            if not isinstance(observed_cache, dict):
                observed_cache = {"hit": 0, "join": 0}
                observation["cache"] = observed_cache
            for key in cache_counts:
                old_count = observed_cache.get(key, 0)
                if not isinstance(old_count, int) or isinstance(old_count, bool):
                    old_count = 0
                observed_cache[key] = min(1_000_000, max(0, old_count) + cache_counts[key])
            if include_safe_errors and safe_errors:
                observed_errors = observation.get("provider_safe_errors")
                if not isinstance(observed_errors, dict):
                    observed_errors = {}
                    observation["provider_safe_errors"] = observed_errors
                for key, count in safe_errors.items():
                    safe_key = key if key in {
                        "amap_not_configured", "amap_unavailable", "hotel_route_unavailable",
                    } else "other"
                    observed_errors[safe_key] = min(
                        1_000_000,
                        max(0, observed_errors.get(safe_key, 0)) + count,
                    )

        try:
            if transportation == "public_transit":
                entrances = await self.provider.nearby_metro_entrances(hotel, limit=3)
                calls += 1
                walks = await gather_ordered([
                    cached_route(
                        hotel, entrance.location, route_mode="walking",
                        travel_date=context.get("check_in_date"),
                    )
                    for entrance in entrances
                ])
                # Count logical route decisions, not only cache misses.
                calls += len(walks)
                # Keep the existing hard gate based on actual walking distance.
                metro = min(
                    (route.walking_distance_meters or route.distance_meters for route in walks),
                    default=None,
                )

            for day in plan.get("days", []):
                attractions = day.get("attractions") or []
                if not attractions:
                    continue
                locations = [
                    Location(**item["location"])
                    for item in (attractions[0], attractions[-1])
                ]
                travel_date = day.get("date") or context.get("check_in_date")
                directions = (
                    (hotel, locations[0]),
                    (locations[1], hotel),
                )
                try:
                    day_routes = await gather_ordered([
                        commute_route(origin, destination, travel_date=travel_date)
                        for origin, destination in directions
                    ])
                except _RouteRejected:
                    publish_route_observation(include_safe_errors=True)
                    return None
                day_total = 0
                for route, logical_calls in day_routes:
                    day_total += route.duration_seconds
                    transfers += route.transfer_count
                    calls += logical_calls
                total += day_total
                worst = max(worst, day_total)
        except BaseException:
            await cancel_route_tasks()
            raise
        finally:
            publish_route_observation()

        return {
            "total_commute_seconds": total,
            "worst_day_seconds": worst,
            "transfer_count": transfers,
            "metro_walk_meters": metro,
            "route_complete": bool(total),
            "source_refs": ["amap"],
            "external_calls": calls,
            "_performance": {
                "cache": cache_counts,
                "safe_errors": safe_errors,
                "route_peak_concurrency": route_peak or None,
            },
        }


class _RouteRejected(RuntimeError):
    """A route group was safely rejected by the existing shortlist gates."""
