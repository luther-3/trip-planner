"""高德地图 Web Service API 封装。"""

import asyncio
import math
from contextlib import asynccontextmanager
from contextvars import ContextVar
from threading import Condition
from time import monotonic
from typing import Any, Dict, List, Optional

import httpx

from ..config import get_settings
from ..models.schemas import Location, POIInfo, WeatherInfo


AMAP_BASE_URL = "https://restapi.amap.com"
_SCOPED_HTTP_MIN_REQUEST_INTERVAL_SECONDS = 0.5
_SCOPED_HTTP_METHOD_NAMES = {
    "/v3/place/text": "place_text",
    "/v3/place/around": "place_around",
    "/v3/direction/walking": "route_walking",
    "/v3/direction/driving": "route_driving",
    "/v3/direction/transit/integrated": "route_transit",
}
_SCOPED_HTTP_ERROR_NAMES = {"request_failed", "invalid_response", "provider_error"}


class AmapServiceError(RuntimeError):
    """Raised when the Amap API cannot provide a usable response."""


class _ScopedHttpClient:
    """One task-owned client with thread-visible request-drain coordination."""

    def __init__(self, client: httpx.Client) -> None:
        self.client = client
        self._condition = Condition()
        self._active_requests = 0
        self._pending_work = 0
        self._next_request_at = 0.0
        self._closing = False
        self._http_attempts = 0
        self._http_methods: dict[str, int] = {}
        self._http_errors: dict[str, int] = {}

    def record_http_attempt(self, endpoint: str) -> None:
        method = _SCOPED_HTTP_METHOD_NAMES.get(endpoint, "other")
        with self._condition:
            self._http_attempts += 1
            self._http_methods[method] = self._http_methods.get(method, 0) + 1

    def record_http_error(self, category: str) -> None:
        safe_category = category if category in _SCOPED_HTTP_ERROR_NAMES else "request_failed"
        with self._condition:
            self._http_errors[safe_category] = self._http_errors.get(safe_category, 0) + 1

    def performance_snapshot(self) -> dict[str, Any]:
        """Return bounded counters only; never expose URLs, parameters or responses."""

        with self._condition:
            return {
                "available": True,
                "attempts": self._http_attempts,
                "methods": dict(self._http_methods),
                "safe_errors": dict(self._http_errors),
            }

    def begin_work(self) -> None:
        with self._condition:
            if self._closing:
                raise AmapServiceError("高德地图服务请求失败")
            self._pending_work += 1

    def finish_work(self) -> None:
        with self._condition:
            self._pending_work -= 1
            if self._pending_work == 0 and self._active_requests == 0:
                self._condition.notify_all()

    def begin_request(self) -> None:
        with self._condition:
            if self._closing:
                raise AmapServiceError("高德地图服务请求失败")
            self._active_requests += 1

    def wait_for_send_slot(self) -> None:
        with self._condition:
            while True:
                if self._closing:
                    raise AmapServiceError("高德地图服务请求失败")
                now = monotonic()
                delay = self._next_request_at - now
                if delay <= 0:
                    self._next_request_at = (
                        now + _SCOPED_HTTP_MIN_REQUEST_INTERVAL_SECONDS
                    )
                    return
                self._condition.wait(timeout=delay)

    def finish_request(self) -> None:
        with self._condition:
            self._active_requests -= 1
            if self._active_requests == 0 and self._pending_work == 0:
                self._condition.notify_all()

    def stop_and_wait(self) -> None:
        with self._condition:
            self._closing = True
            self._condition.notify_all()
            self._condition.wait_for(
                lambda: self._active_requests == 0 and self._pending_work == 0
            )


class AmapService:
    """高德地图服务封装。"""

    def __init__(self, api_key: str | None = None):
        self.api_key = get_settings().amap_api_key if api_key is None else api_key
        if not self.api_key:
            raise AmapServiceError("高德地图 API Key 未配置")
        self._request_client: ContextVar[_ScopedHttpClient | None] = ContextVar(
            f"amap_request_client_{id(self)}", default=None
        )

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key)

    @asynccontextmanager
    async def request_scope(self):
        """Reuse one HTTP client within a hotel discovery task."""

        request_client = getattr(self, "_request_client", None)
        if request_client is None:
            # Older lightweight subclasses may implement the service contract
            # without calling AmapService.__init__; keep them pool-optional.
            yield None
            return
        current = request_client.get()
        if current is not None:
            # Nested adapter/pipeline scopes inherit the outer task's client.
            yield current
            return

        scoped_client = _ScopedHttpClient(httpx.Client(timeout=15.0))
        token = self._request_client.set(scoped_client)
        try:
            yield scoped_client
        finally:
            self._request_client.reset(token)
            drain = asyncio.create_task(asyncio.to_thread(scoped_client.stop_and_wait))
            cancelled: asyncio.CancelledError | None = None
            try:
                while not drain.done():
                    try:
                        await asyncio.shield(drain)
                    except asyncio.CancelledError as exc:
                        cancelled = exc
                drain.result()
            finally:
                scoped_client.client.close()
            if cancelled is not None:
                raise cancelled

    async def run_in_request_scope(self, method, *args, **kwargs):
        """Submit a tracked thread call before its first byte can leave the task."""

        request_client = getattr(self, "_request_client", None)
        scope = request_client.get() if request_client is not None else None
        if scope is None:
            return await asyncio.to_thread(method, *args, **kwargs)

        scope.begin_work()
        try:
            worker = asyncio.create_task(asyncio.to_thread(method, *args, **kwargs))
        except BaseException:
            scope.finish_work()
            raise

        def worker_finished(completed: asyncio.Task) -> None:
            scope.finish_work()
            if not completed.cancelled():
                # A cancelled outer waiter still leaves this physical worker
                # running; retrieve its eventual exception without suppressing
                # it for any non-cancelled waiter awaiting the task.
                completed.exception()

        worker.add_done_callback(worker_finished)
        return await asyncio.shield(worker)

    def _request(self, path: str, params: Dict[str, Any]) -> Dict[str, Any]:
        request_params = {
            **params,
            "key": self.api_key,
            "output": "json",
        }
        request_client = getattr(self, "_request_client", None)
        scope = request_client.get() if request_client is not None else None
        if scope is not None:
            scope.wait_for_send_slot()
            scope.begin_request()
            scope.record_http_attempt(path)
        try:
            if scope is None:
                response = httpx.get(
                    f"{AMAP_BASE_URL}{path}",
                    params=request_params,
                    timeout=15.0,
                )
            else:
                response = scope.client.get(
                    f"{AMAP_BASE_URL}{path}", params=request_params
                )
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            if scope is not None:
                scope.record_http_error(
                    "invalid_response" if isinstance(exc, ValueError) else "request_failed"
                )
            raise AmapServiceError("高德地图服务请求失败") from exc
        finally:
            if scope is not None:
                scope.finish_request()

        if str(payload.get("status")) != "1":
            if scope is not None:
                scope.record_http_error("provider_error")
            info = payload.get("info") or "未知错误"
            raise AmapServiceError(f"高德地图服务返回错误: {info}")
        return payload

    @staticmethod
    def _parse_location(value: Any) -> Optional[Location]:
        if isinstance(value, dict):
            longitude = value.get("longitude", value.get("lng"))
            latitude = value.get("latitude", value.get("lat"))
        elif isinstance(value, (list, tuple)) and len(value) >= 2:
            longitude, latitude = value[0], value[1]
        elif isinstance(value, str) and "," in value:
            longitude, latitude = value.split(",", 1)
        else:
            return None

        try:
            longitude = float(longitude)
            latitude = float(latitude)
        except (TypeError, ValueError):
            return None

        if not (math.isfinite(longitude) and math.isfinite(latitude)):
            return None
        return Location(longitude=longitude, latitude=latitude)

    @staticmethod
    def _as_text(value: Any, default: str = "") -> str:
        if value is None:
            return default
        if isinstance(value, list):
            return ", ".join(str(item) for item in value if item is not None)
        return str(value)

    def search_poi(
        self,
        keywords: str,
        city: str,
        citylimit: bool = True,
    ) -> List[POIInfo]:
        """搜索并转换高德 POI 结果。"""
        payload = self._request(
            "/v3/place/text",
            {
                "keywords": keywords,
                "city": city,
                "citylimit": "true" if citylimit else "false",
                "extensions": "all",
                "offset": 20,
                "page": 1,
            },
        )

        pois: List[POIInfo] = []
        for item in payload.get("pois", []):
            location = self._parse_location(item.get("location"))
            if not location:
                continue
            name = self._as_text(item.get("name"), "未命名地点")
            address = self._as_text(item.get("address"))
            if not address:
                address = "".join(
                    self._as_text(item.get(key))
                    for key in ("pname", "cityname", "adname")
                )
            pois.append(
                POIInfo(
                    id=self._as_text(item.get("id"), f"{name}-{location.longitude}"),
                    name=name,
                    type=self._as_text(item.get("type"), "地点"),
                    address=address,
                    location=location,
                    tel=self._as_text(item.get("tel")) or None,
                )
            )
        return pois

    def search_poi_around(
        self,
        location: Location,
        *,
        keywords: str = "",
        types: str = "",
        radius: int = 3000,
        offset: int = 20,
    ) -> List[POIInfo]:
        payload = self._request(
            "/v3/place/around",
            {
                "location": f"{location.longitude},{location.latitude}",
                "keywords": keywords,
                "types": types,
                "radius": max(1, min(radius, 50000)),
                "sortrule": "distance",
                "extensions": "all",
                "offset": max(1, min(offset, 20)),
                "page": 1,
            },
        )
        pois: List[POIInfo] = []
        for item in payload.get("pois", []):
            parsed = self._parse_location(item.get("location"))
            if not parsed or not item.get("id"):
                continue
            pois.append(
                POIInfo(
                    id=self._as_text(item["id"]),
                    name=self._as_text(item.get("name"), "未命名地点"),
                    type=self._as_text(item.get("type"), "地点"),
                    address=self._as_text(item.get("address")),
                    location=parsed,
                    tel=self._as_text(item.get("tel")) or None,
                )
            )
        return pois

    def get_weather(self, city: str) -> List[WeatherInfo]:
        """查询未来天气并转换为应用模型。"""
        payload = self._request(
            "/v3/weather/weatherInfo",
            {"city": city, "extensions": "all"},
        )
        forecasts = payload.get("forecasts", [])
        if not forecasts:
            return []

        weather: List[WeatherInfo] = []
        for item in forecasts[0].get("casts", []):
            weather.append(
                WeatherInfo(
                    date=self._as_text(item.get("date")),
                    day_weather=self._as_text(item.get("dayweather")),
                    night_weather=self._as_text(item.get("nightweather")),
                    day_temp=item.get("daytemp", 0),
                    night_temp=item.get("nighttemp", 0),
                    wind_direction=self._as_text(item.get("daywind")),
                    wind_power=self._as_text(item.get("daypower")),
                )
            )
        return weather

    def plan_route(
        self,
        origin_address: str,
        destination_address: str,
        origin_city: Optional[str] = None,
        destination_city: Optional[str] = None,
        route_type: str = "walking",
    ) -> Dict[str, Any]:
        """将地址解析为坐标后规划步行、驾车或公交路线。"""
        route_type = route_type.lower()
        endpoints = {
            "walking": "/v3/direction/walking",
            "driving": "/v3/direction/driving",
            "transit": "/v3/direction/transit/integrated",
        }
        if route_type not in endpoints:
            raise AmapServiceError(f"不支持的路线类型: {route_type}")

        origin = self.geocode(origin_address, origin_city)
        destination = self.geocode(destination_address, destination_city)
        if not origin or not destination:
            raise AmapServiceError("起点或终点无法解析为坐标")

        params: Dict[str, Any] = {
            "origin": f"{origin.longitude},{origin.latitude}",
            "destination": f"{destination.longitude},{destination.latitude}",
        }
        if route_type == "transit":
            city = destination_city or origin_city
            if not city:
                raise AmapServiceError("公交路线必须提供城市")
            params["city"] = city

        payload = self._request(endpoints[route_type], params)
        route = payload.get("route", {})
        candidates = route.get("transits" if route_type == "transit" else "paths", [])
        if not candidates:
            raise AmapServiceError("高德地图没有返回可用路线")

        first = candidates[0]
        distance = float(first.get("distance", 0) or 0)
        duration = int(float(first.get("duration", 0) or 0))
        return {
            "distance": distance,
            "duration": duration,
            "route_type": route_type,
            "description": (
                f"{route_type}路线,距离约 {distance:.0f} 米,"
                f"预计 {max(1, duration // 60)} 分钟"
            ),
        }

    def plan_route_coordinates(
        self,
        origin: Location,
        destination: Location,
        city: str,
        route_type: str,
    ) -> Dict[str, Any]:
        route_type = route_type.lower()
        endpoints = {
            "walking": "/v3/direction/walking",
            "driving": "/v3/direction/driving",
            "transit": "/v3/direction/transit/integrated",
        }
        if route_type not in endpoints:
            raise AmapServiceError(f"不支持的路线类型: {route_type}")
        params: Dict[str, Any] = {
            "origin": f"{origin.longitude},{origin.latitude}",
            "destination": f"{destination.longitude},{destination.latitude}",
        }
        if route_type == "transit":
            if not city:
                raise AmapServiceError("公交路线必须提供城市")
            params["city"] = city
        payload = self._request(endpoints[route_type], params)
        route = payload.get("route", {})
        candidates = route.get("transits" if route_type == "transit" else "paths", [])
        if not candidates:
            raise AmapServiceError("高德地图没有返回可用路线")
        first = candidates[0]
        distance = int(float(first.get("distance", 0) or 0))
        duration = int(float(first.get("duration", 0) or 0))
        walking_distance = 0
        transfer_count = 0
        if route_type == "transit":
            walking_distance = int(float(first.get("walking_distance", 0) or 0))
            ride_segments = 0
            for segment in first.get("segments", []):
                buslines = ((segment.get("bus") or {}).get("buslines") or [])
                railway = segment.get("railway") or {}
                if buslines or railway.get("id") or railway.get("name"):
                    ride_segments += 1
            transfer_count = max(0, ride_segments - 1)
        elif route_type == "walking":
            walking_distance = distance
        return {
            "distance": distance,
            "duration": duration,
            "walking_distance": walking_distance,
            "transfer_count": transfer_count,
            "route_type": route_type,
        }

    def geocode(self, address: str, city: Optional[str] = None) -> Optional[Location]:
        """地址转坐标。"""
        params: Dict[str, Any] = {"address": address}
        if city:
            params["city"] = city
        payload = self._request("/v3/geocode/geo", params)
        geocodes = payload.get("geocodes", [])
        if not geocodes:
            return None
        return self._parse_location(geocodes[0].get("location"))

    def get_poi_detail(self, poi_id: str) -> Dict[str, Any]:
        """获取 POI 详情。"""
        payload = self._request(
            "/v3/place/detail",
            {"id": poi_id, "extensions": "all"},
        )
        pois = payload.get("pois", [])
        return pois[0] if pois else {}


_amap_service: Optional[AmapService] = None


def get_amap_service() -> AmapService:
    """获取高德地图服务单例。"""
    global _amap_service
    if _amap_service is None:
        _amap_service = AmapService()
    return _amap_service
