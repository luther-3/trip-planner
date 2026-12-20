import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from math import ulp
import threading
from time import monotonic
from urllib.parse import urlsplit

import httpx
import pytest

from app.adapters.hotel.amap import HotelAmapError, HotelAmapProvider, HotelListAmapPrescreenProvider
from app.models.schemas import Location, POIInfo
from app.repositories.hotel_property_repository import HotelPropertyRepository
from app.services import amap_service as amap_service_module
from app.services.amap_service import AmapService, AmapServiceError
from test_hotel_list_storage import setup


class FakeAmapService(AmapService):
    def __init__(self, payloads):
        self.api_key = "fake"
        self.payloads = payloads

    def _request(self, path, params):
        value = self.payloads[path]
        if isinstance(value, Exception):
            raise value
        return value


@pytest.fixture
def local_amap_http_server(monkeypatch):
    class State:
        def __init__(self):
            self.client_ports = []
            self.request_times = []
            self.responses = {}
            self.delay = False
            self.request_started = threading.Event()
            self.request_active = threading.Event()
            self.request_finished = threading.Event()
            self.release = threading.Event()

    state = State()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            state.client_ports.append(self.client_address[1])
            state.request_times.append(monotonic())
            state.request_active.set()
            try:
                if state.delay:
                    state.request_started.set()
                    state.release.wait(timeout=5)
                payload = state.responses.get(
                    urlsplit(self.path).path, {"status": "1", "pois": []}
                )
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            finally:
                state.request_active.clear()
                state.request_finished.set()

        def log_message(self, *_args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    monkeypatch.setattr(
        amap_service_module,
        "AMAP_BASE_URL",
        f"http://127.0.0.1:{server.server_port}",
    )
    try:
        yield state
    finally:
        state.release.set()
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=2)


def _track_http_clients(monkeypatch):
    original_client = httpx.Client
    clients = []

    class TrackingClient(original_client):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            clients.append(self)

    monkeypatch.setattr(amap_service_module.httpx, "Client", TrackingClient)
    return clients


def _instrument_scope_pacer(monkeypatch, service, scope):
    slot_reservations = []
    wait_scope_calls = []
    client_get_times = []
    real_service_monotonic = amap_service_module.monotonic

    def record_reservation_clock():
        now = real_service_monotonic()
        # _ScopedHttpClient calls this under its Condition lock. The sample at
        # or after the deadline is the paced reservation, not server arrival.
        if (
            service._request_client.get() is scope
            and scope._next_request_at <= now
        ):
            slot_reservations.append(now)
        return now

    monkeypatch.setattr(amap_service_module, "monotonic", record_reservation_clock)
    original_wait = scope.wait_for_send_slot

    def track_wait_scope():
        wait_scope_calls.append(service._request_client.get())
        return original_wait()

    scope.wait_for_send_slot = track_wait_scope
    original_client_get = scope.client.get

    def track_client_get(*args, **kwargs):
        client_get_times.append(real_service_monotonic())
        return original_client_get(*args, **kwargs)

    scope.client.get = track_client_get
    return {
        "slot_reservations": slot_reservations,
        "wait_scope_calls": wait_scope_calls,
        "client_get_times": client_get_times,
    }


async def _wait_for_thread_event(event: threading.Event, timeout: float = 2.0) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not event.is_set() and loop.time() < deadline:
        await asyncio.sleep(0.005)
    return event.is_set()


def test_unscoped_amap_requests_keep_module_level_httpx_get(monkeypatch) -> None:
    calls = []

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"status": "1", "pois": []}

    def get(url, *, params, timeout):
        calls.append((url, params, timeout))
        return Response()

    monkeypatch.setattr(amap_service_module.httpx, "get", get)
    service = AmapService(api_key="local-test")

    assert service._request("/v3/place/text", {"keywords": "核心"}) == {
        "status": "1", "pois": []
    }
    assert calls == [(
        "https://restapi.amap.com/v3/place/text",
        {"keywords": "核心", "key": "local-test", "output": "json"},
        15.0,
    )]


@pytest.mark.asyncio
async def test_cancelled_to_thread_waiter_does_not_stop_local_http_worker() -> None:
    entered = threading.Event()
    release = threading.Event()
    active = threading.Event()
    finished = threading.Event()

    class DelayedHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            entered.set()
            active.set()
            try:
                release.wait(timeout=5)
                body = b'{"status":"1"}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            finally:
                active.clear()
                finished.set()

        def log_message(self, *_args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), DelayedHandler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    client = httpx.Client(timeout=5.0)
    request = asyncio.create_task(
        asyncio.to_thread(
            client.get, f"http://127.0.0.1:{server.server_port}/delayed"
        )
    )
    try:
        assert await _wait_for_thread_event(entered, timeout=3)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        assert active.is_set()
        assert not client.is_closed
    finally:
        release.set()
        await asyncio.wait_for(asyncio.to_thread(finished.wait, 2), timeout=3)
        client.close()
        await asyncio.to_thread(server.shutdown)
        server.server_close()
        server_thread.join(timeout=2)


@pytest.mark.asyncio
async def test_discovery_scope_reuses_real_tcp_connection_and_closes_nested_client(
    monkeypatch, local_amap_http_server
) -> None:
    clients = _track_http_clients(monkeypatch)
    provider = HotelAmapProvider(AmapService(api_key="local-test"))
    service = provider.service

    async with provider.discovery_scope() as scope:
        probe = _instrument_scope_pacer(monkeypatch, service, scope)
        async with provider.discovery_scope() as nested_scope:
            assert nested_scope is scope
            assert await provider.search_city_core("测试市", "城市核心") == []
            assert await provider.search_commercial_hubs("测试市") == []

    slot_reservations = probe["slot_reservations"]
    wait_scope_calls = probe["wait_scope_calls"]
    client_get_times = probe["client_get_times"]
    interval = amap_service_module._SCOPED_HTTP_MIN_REQUEST_INTERVAL_SECONDS
    reservation_deltas = [
        current - previous
        for previous, current in zip(slot_reservations, slot_reservations[1:])
    ]
    client_get_deltas = [
        current - previous
        for previous, current in zip(client_get_times, client_get_times[1:])
    ]
    server_arrival_deltas = [
        current - previous
        for previous, current in zip(
            local_amap_http_server.request_times,
            local_amap_http_server.request_times[1:],
        )
    ]
    timing_diagnostics = (
        f"slot_reservations={slot_reservations!r}; reservation_deltas={reservation_deltas!r}; "
        f"client_get_times={client_get_times!r}; client_get_deltas={client_get_deltas!r}; "
        f"server_arrivals={local_amap_http_server.request_times!r}; "
        f"server_arrival_deltas={server_arrival_deltas!r}; "
        f"wait_scope_count={len(wait_scope_calls)}; ports={local_amap_http_server.client_ports!r}; "
        f"scope={scope.performance_snapshot()!r}"
    )
    assert len(clients) == 1
    assert clients[0].is_closed
    assert len(local_amap_http_server.client_ports) == 2
    assert local_amap_http_server.client_ports[0] == local_amap_http_server.client_ports[1]
    assert len(wait_scope_calls) == 2, timing_diagnostics
    assert all(active_scope is scope for active_scope in wait_scope_calls), timing_diagnostics
    assert len(slot_reservations) == 2, timing_diagnostics
    assert all(
        delta >= interval or abs(delta - interval) <= 4 * ulp(interval)
        for delta in reservation_deltas
    ), timing_diagnostics
    assert len(client_get_times) == 2, timing_diagnostics
    assert len(local_amap_http_server.request_times) == 2, timing_diagnostics
    assert scope.performance_snapshot() == {
        "available": True,
        "attempts": 2,
        "methods": {"place_text": 2},
        "safe_errors": {},
    }, timing_diagnostics


@pytest.mark.asyncio
async def test_parallel_discovery_scopes_keep_separate_clients_and_pacers(monkeypatch) -> None:
    # A shared pacer would serialize these simultaneous first-send reservations.
    interval = 0.25
    monkeypatch.setattr(
        amap_service_module, "_SCOPED_HTTP_MIN_REQUEST_INTERVAL_SECONDS", interval
    )
    tracked_clients = _track_http_clients(monkeypatch)
    service = AmapService(api_key="local-test")
    provider = HotelAmapProvider(service)
    both_scopes_entered = asyncio.Event()
    scopes_entered = 0
    scope_ids = []
    scoped_clients = []
    reserved_at = []

    async def reserve_in_own_scope():
        nonlocal scopes_entered
        async with provider.discovery_scope():
            scope = service._request_client.get()
            scope_ids.append(id(scope))
            scoped_clients.append(scope.client)
            scopes_entered += 1
            if scopes_entered == 2:
                both_scopes_entered.set()
            await both_scopes_entered.wait()
            scope.wait_for_send_slot()
            reserved_at.append(scope._next_request_at - interval)

    first = asyncio.create_task(reserve_in_own_scope())
    second = asyncio.create_task(reserve_in_own_scope())
    assert await asyncio.wait_for(both_scopes_entered.wait(), timeout=5)
    assert len(scope_ids) == 2
    await asyncio.gather(first, second)
    assert len(scope_ids) == 2 and scope_ids[0] != scope_ids[1]
    assert len(tracked_clients) == 2
    assert len({id(client) for client in scoped_clients}) == 2
    assert all(client.is_closed for client in tracked_clients)
    assert len(reserved_at) == 2 and max(reserved_at) - min(reserved_at) < 0.125


def test_scoped_http_client_reserves_same_scope_slots_after_deadline_even_after_spurious_wake(
    monkeypatch,
) -> None:
    class FakeClock:
        def __init__(self, now: float) -> None:
            self.now = now

        def monotonic(self) -> float:
            return self.now

    class ControlledCondition:
        def __init__(self, clock: FakeClock) -> None:
            self.clock = clock
            self.wait_timeouts: list[float] = []
            self.spurious_wakes = 1

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def wait(self, timeout: float | None = None) -> bool:
            assert timeout is not None and timeout > 0
            self.wait_timeouts.append(timeout)
            if self.spurious_wakes:
                self.spurious_wakes -= 1
                # Simulate a condition wake before its deadline. A correct
                # waiter re-checks the clock and waits for the remainder.
                self.clock.now += min(0.125, timeout / 2)
                return False
            self.clock.now += timeout
            return True

    interval = amap_service_module._SCOPED_HTTP_MIN_REQUEST_INTERVAL_SECONDS
    clock = FakeClock(10.0)
    condition = ControlledCondition(clock)
    monkeypatch.setattr(amap_service_module, "monotonic", clock.monotonic)
    monkeypatch.setattr(amap_service_module, "Condition", lambda: condition)
    scope = amap_service_module._ScopedHttpClient(object())

    reservations = []
    for _ in range(3):
        scope.wait_for_send_slot()
        reservations.append(scope._next_request_at - interval)

    assert reservations == [10.0, 10.5, 11.0]
    assert condition.wait_timeouts == [0.5, 0.375, 0.5]
    assert all(
        current - previous >= interval - 4 * ulp(interval)
        for previous, current in zip(reservations, reservations[1:])
    )


@pytest.mark.asyncio
async def test_discovery_scope_closes_client_after_provider_error(
    monkeypatch, local_amap_http_server
) -> None:
    local_amap_http_server.responses["/v3/place/text"] = {
        "status": "0", "info": "local fixture error"
    }
    clients = _track_http_clients(monkeypatch)
    provider = HotelAmapProvider(AmapService(api_key="local-test"))

    with pytest.raises(HotelAmapError) as error:
        async with provider.discovery_scope() as scope:
            await provider.search_city_core("测试市", "城市核心")

    assert error.value.code == "amap_unavailable"
    assert len(clients) == 1 and clients[0].is_closed
    assert local_amap_http_server.request_finished.is_set()
    assert scope.performance_snapshot() == {
        "available": True,
        "attempts": 1,
        "methods": {"place_text": 1},
        "safe_errors": {"provider_error": 1},
    }


@pytest.mark.asyncio
async def test_shortlist_resolve_and_prescreen_share_one_paced_real_http_scope(
    monkeypatch, local_amap_http_server, tmp_path
) -> None:
    database, _storage, _lists, _context = setup(tmp_path)
    local_amap_http_server.responses.update({
        "/v3/place/text": {
            "status": "1",
            "pois": [{
                "id": "hotel-poi", "name": "测试酒店", "address": "测试地址",
                "location": "106.57,29.56", "type": "住宿服务;宾馆酒店",
            }],
        },
        "/v3/place/around": {
            "status": "1",
            "pois": [{
                "id": "metro-poi", "name": "地铁入口", "address": "重庆",
                "location": "106.571,29.56", "type": "交通设施;地铁站出入口",
            }],
        },
        "/v3/direction/walking": {
            "status": "1", "route": {"paths": [{"distance": "600", "duration": "60"}]},
        },
        "/v3/direction/transit/integrated": {
            "status": "1", "route": {"transits": [{"distance": "4000", "duration": "300"}]},
        },
    })
    clients = _track_http_clients(monkeypatch)
    provider = HotelAmapProvider(AmapService(api_key="local-test"))
    service = provider.service
    prescreen = HotelListAmapPrescreenProvider(
        database, HotelPropertyRepository(database), provider,
    )
    context = {
        "_city": "测试市",
        "transportation": "public_transit",
        "check_in_date": "2026-09-01",
        "_plan_json": json.dumps({"days": [{
            "date": "2026-09-01",
            "attractions": [{"location": {"longitude": 106.58, "latitude": 29.56}}],
        }]}),
    }

    async with prescreen.discovery_scope() as scope:
        probe = _instrument_scope_pacer(monkeypatch, service, scope)
        matches = await prescreen.resolve("测试酒店", context)
        assert len(matches) == 1
        metrics = await prescreen.prescreen(matches[0], context)

    slot_reservations = probe["slot_reservations"]
    wait_scope_calls = probe["wait_scope_calls"]
    client_get_times = probe["client_get_times"]
    assert metrics["route_complete"] is True
    assert metrics["metro_walk_meters"] == 600
    assert metrics["_performance"]["route_peak_concurrency"] == 2
    assert len(clients) == 1 and clients[0].is_closed
    assert len(local_amap_http_server.client_ports) == 5
    assert len(set(local_amap_http_server.client_ports)) == 1
    interval = amap_service_module._SCOPED_HTTP_MIN_REQUEST_INTERVAL_SECONDS
    reservation_deltas = [
        current - previous
        for previous, current in zip(slot_reservations, slot_reservations[1:])
    ]
    client_get_deltas = [
        current - previous
        for previous, current in zip(client_get_times, client_get_times[1:])
    ]
    server_arrival_deltas = [
        current - previous
        for previous, current in zip(
            local_amap_http_server.request_times,
            local_amap_http_server.request_times[1:],
        )
    ]
    timing_diagnostics = (
        f"slot_reservations={slot_reservations!r}; reservation_deltas={reservation_deltas!r}; "
        f"client_get_times={client_get_times!r}; client_get_deltas={client_get_deltas!r}; "
        f"server_arrivals={local_amap_http_server.request_times!r}; "
        f"server_arrival_deltas={server_arrival_deltas!r}; "
        f"wait_scope_count={len(wait_scope_calls)}; ports={local_amap_http_server.client_ports!r}; "
        f"scope={scope.performance_snapshot()!r}"
    )
    assert len(wait_scope_calls) == 5, timing_diagnostics
    assert all(active_scope is scope for active_scope in wait_scope_calls), timing_diagnostics
    assert len(slot_reservations) == 5, timing_diagnostics
    assert all(
        delta >= interval or abs(delta - interval) <= 4 * ulp(interval)
        for delta in reservation_deltas
    ), timing_diagnostics
    assert len(client_get_times) == 5, timing_diagnostics
    assert len(local_amap_http_server.request_times) == 5, timing_diagnostics
    assert scope.performance_snapshot() == {
        "available": True,
        "attempts": 5,
        "methods": {
            "place_text": 1,
            "place_around": 1,
            "route_walking": 1,
            "route_transit": 2,
        },
        "safe_errors": {},
    }


@pytest.mark.asyncio
async def test_cancelled_shortlist_route_waiting_for_scope_pace_never_sends_late_http(
    monkeypatch, local_amap_http_server, tmp_path,
) -> None:
    database, _storage, _lists, _context = setup(tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO hotel_properties(id,city,canonical_name,longitude,latitude,resolution_status,created_at,updated_at) "
            "VALUES('pace-cancel-property','重庆','节奏取消酒店',106.57,29.56,'resolved','now','now')"
        )
    local_amap_http_server.responses["/v3/direction/driving"] = {
        "status": "1", "route": {"paths": [{"distance": "5000", "duration": "120"}]},
    }
    local_amap_http_server.delay = True
    clients = _track_http_clients(monkeypatch)
    service = AmapService(api_key="local-test")
    prescreen = HotelListAmapPrescreenProvider(
        database, None, HotelAmapProvider(service),
    )
    context = {
        "_city": "重庆",
        "transportation": "taxi",
        "_plan_json": json.dumps({"days": [{
            "attractions": [{"location": {"longitude": 106.58, "latitude": 29.56}}],
        }]}),
    }
    waiting_for_pace = threading.Event()
    scope_ref = []
    original_wait = None

    async def request_inside_scope():
        nonlocal original_wait
        async with prescreen.discovery_scope() as scope:
            scope_ref.append(scope)
            original_wait = scope.wait_for_send_slot

            def observe_wait():
                if scope._next_request_at > monotonic():
                    local_amap_http_server.request_started.wait(timeout=3)
                    waiting_for_pace.set()
                return original_wait()

            scope.wait_for_send_slot = observe_wait
            return await prescreen.prescreen("pace-cancel-property", context)

    request = asyncio.create_task(request_inside_scope())
    try:
        assert await _wait_for_thread_event(waiting_for_pace, timeout=3)
        assert len(local_amap_http_server.client_ports) == 1
        assert len(clients) == 1 and not clients[0].is_closed
        request.cancel()
        local_amap_http_server.release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(request, timeout=3)
        await asyncio.sleep(0.6)
        assert len(local_amap_http_server.client_ports) == 1
        assert clients[0].is_closed
        assert scope_ref[0].performance_snapshot() == {
            "available": True,
            "attempts": 1,
            "methods": {"route_driving": 1},
            "safe_errors": {},
        }
    finally:
        local_amap_http_server.release.set()
        if not request.done():
            request.cancel()
            try:
                await request
            except asyncio.CancelledError:
                pass


@pytest.mark.asyncio
async def test_discovery_scope_waits_for_cancelled_to_thread_request_before_closing_client(
    monkeypatch, local_amap_http_server
) -> None:
    local_amap_http_server.delay = True
    clients = _track_http_clients(monkeypatch)
    provider = HotelAmapProvider(AmapService(api_key="local-test"))

    async def request_inside_scope():
        async with provider.discovery_scope():
            return await provider.search_city_core("测试市", "城市核心")

    request = asyncio.create_task(request_inside_scope())
    assert await _wait_for_thread_event(local_amap_http_server.request_started, timeout=3)
    request.cancel()
    await asyncio.sleep(0.05)
    assert not request.done()
    assert local_amap_http_server.request_active.is_set()
    assert len(clients) == 1 and not clients[0].is_closed

    local_amap_http_server.release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(request, timeout=3)
    assert local_amap_http_server.request_finished.is_set()
    assert clients[0].is_closed


@pytest.mark.asyncio
async def test_discovery_scope_drains_cancelled_thread_queued_before_request_entry(
    monkeypatch, local_amap_http_server
) -> None:
    class GatedBeforeRequestService(AmapService):
        def __init__(self):
            super().__init__(api_key="local-test")
            self.method_started = threading.Event()
            self.method_finished = threading.Event()
            self.release_method = threading.Event()

        def search_poi(self, *args, **kwargs):
            self.method_started.set()
            self.release_method.wait(timeout=5)
            try:
                return super().search_poi(*args, **kwargs)
            finally:
                self.method_finished.set()

    clients = _track_http_clients(monkeypatch)
    service = GatedBeforeRequestService()
    provider = HotelAmapProvider(service)

    async def request_inside_scope():
        async with provider.discovery_scope():
            return await provider.search_city_core("测试市", "城市核心")

    request = asyncio.create_task(request_inside_scope())
    assert await _wait_for_thread_event(service.method_started, timeout=3)
    request.cancel()
    await asyncio.sleep(0.05)
    assert not request.done()
    assert len(clients) == 1 and not clients[0].is_closed

    service.release_method.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(request, timeout=3)
    assert service.method_finished.is_set()
    assert clients[0].is_closed


@pytest.mark.asyncio
async def test_cancel_during_scope_pacing_wait_wakes_and_does_not_send(
    monkeypatch, local_amap_http_server
):
    clients = _track_http_clients(monkeypatch)
    service = AmapService(api_key="local-test")
    provider = HotelAmapProvider(service)
    waiting_for_pace = threading.Event()

    async def two_requests_in_scope():
        async with provider.discovery_scope():
            scope = service._request_client.get()
            original_wait = scope.wait_for_send_slot

            def observe_wait():
                if scope._next_request_at > monotonic():
                    waiting_for_pace.set()
                original_wait()

            scope.wait_for_send_slot = observe_wait
            await provider.search_city_core("测试市", "核心一")
            second = asyncio.create_task(provider.search_commercial_hubs("测试市"))
            await second

    request = asyncio.create_task(two_requests_in_scope())
    assert await _wait_for_thread_event(waiting_for_pace, timeout=3)
    assert len(local_amap_http_server.client_ports) == 1
    assert len(clients) == 1 and not clients[0].is_closed

    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(request, timeout=3)
    assert len(local_amap_http_server.client_ports) == 1
    assert clients[0].is_closed


@pytest.mark.asyncio
async def test_nearby_hotel_payload_is_deduplicated_by_poi_id() -> None:
    payload = {
        "pois": [
            {"id": "H1", "name": "酒店一", "address": "A", "location": "120.1,30.2"},
            {"id": "H1", "name": "重复酒店", "address": "B", "location": "120.2,30.3"},
            {"id": "", "name": "无 ID", "location": "120.3,30.4"},
        ]
    }
    provider = HotelAmapProvider(FakeAmapService({"/v3/place/around": payload}))
    hotels = await provider.nearby_hotels(Location(longitude=120, latitude=30))
    assert [(hotel.poi_id, hotel.name) for hotel in hotels] == [("H1", "酒店一")]


@pytest.mark.asyncio
async def test_coordinate_routes_preserve_actual_walking_boundary_and_transfers() -> None:
    walking = FakeAmapService(
        {
            "/v3/direction/walking": {
                "route": {"paths": [{"distance": "1000", "duration": "720"}]}
            }
        }
    )
    provider = HotelAmapProvider(walking)
    route = await provider.route(
        Location(longitude=120, latitude=30),
        Location(longitude=120.01, latitude=30.01),
        city="杭州",
        mode="walking",
    )
    assert route.distance_meters == 1000
    assert route.walking_distance_meters == 1000

    walking.payloads["/v3/direction/walking"]["route"]["paths"][0]["distance"] = "1001"
    assert (
        await provider.route(
            Location(longitude=120, latitude=30),
            Location(longitude=120.01, latitude=30.01),
            city="杭州",
            mode="walking",
        )
    ).walking_distance_meters == 1001

    transit = FakeAmapService(
        {
            "/v3/direction/transit/integrated": {
                "route": {
                    "transits": [
                        {
                            "distance": "5000",
                            "duration": "1800",
                            "walking_distance": "600",
                            "segments": [
                                {"bus": {"buslines": [{"name": "1号线"}]}},
                                {"walking": {"distance": "100"}},
                                {"bus": {"buslines": [{"name": "2号线"}]}},
                            ],
                        }
                    ]
                }
            }
        }
    )
    transit_route = await HotelAmapProvider(transit).route(
        Location(longitude=120, latitude=30),
        Location(longitude=120.01, latitude=30.01),
        city="杭州",
        mode="transit",
    )
    assert transit_route.transfer_count == 1
    assert transit_route.walking_distance_meters == 600


@pytest.mark.asyncio
async def test_missing_key_and_missing_route_degrade_without_network() -> None:
    with pytest.raises(HotelAmapError) as missing:
        await HotelAmapProvider(None).nearby_hotels(Location(longitude=120, latitude=30))
    assert missing.value.code == "amap_not_configured"

    service = FakeAmapService(
        {"/v3/direction/driving": AmapServiceError("高德地图没有返回可用路线")}
    )
    with pytest.raises(HotelAmapError) as unavailable:
        await HotelAmapProvider(service).route(
            Location(longitude=120, latitude=30),
            Location(longitude=121, latitude=31),
            city="杭州",
            mode="driving",
        )
    assert unavailable.value.code == "hotel_route_unavailable"


@pytest.mark.asyncio
async def test_commercial_supply_uses_type_union_without_keyword_filter() -> None:
    class RecordingService(AmapService):
        def __init__(self):
            self.api_key = "fake"
            self.calls = []

        def search_poi_around(self, location, **kwargs):
            self.calls.append((location, kwargs))
            return [POIInfo(
                id="mall", name="购物中心", type="购物服务;商场;购物中心",
                address="测试", location=Location(longitude=120, latitude=30),
            )]

    service = RecordingService()
    rows = await HotelAmapProvider(service).nearby_commercial_supply(
        Location(longitude=120, latitude=30), radius_meters=1800, limit=30
    )
    assert rows[0].poi_type == "购物服务;商场;购物中心"
    assert len(service.calls) == 1
    kwargs = service.calls[0][1]
    assert kwargs["keywords"] == ""
    assert kwargs["types"] == "060000|050000|100000"
    assert kwargs["radius"] == 1800
    assert kwargs["offset"] == 20


@pytest.mark.asyncio
async def test_citywide_commercial_hubs_search_is_one_bounded_typed_query() -> None:
    class RecordingTextService(AmapService):
        def __init__(self):
            self.api_key = "fake"
            self.calls = []

        def search_poi(self, keywords, city, citylimit=True):
            self.calls.append((keywords, city, citylimit))
            return [
                POIInfo(
                    id="mall", name="龙湖时代天街", type="购物服务;商场;购物中心",
                    address="测试", location=Location(longitude=106.51, latitude=29.53),
                ),
                POIInfo(
                    id="retail", name="普通便利店", type="购物服务;便利店",
                    address="测试", location=Location(longitude=106.52, latitude=29.54),
                ),
            ]

    service = RecordingTextService()
    rows = await HotelAmapProvider(service).search_commercial_hubs("重庆", limit=20)
    assert [row.poi_id for row in rows] == ["mall"]
    assert service.calls == [("购物中心", "重庆", True)]
