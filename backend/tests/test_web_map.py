from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.api.main import create_app
from app.api.routes import web_map
from app.config import Settings


WEB_KEY = "public-web-key"
SERVER_CODE = "server-only-jscode"


def _settings(tmp_path: Path, *, key: str = WEB_KEY, security_code: str = SERVER_CODE) -> Settings:
    return Settings(
        _env_file=None,
        app_env="test",
        app_access_password="test-password",
        app_data_dir=tmp_path / "data",
        amap_api_key="server-rest-key",
        amap_web_js_key=key,
        amap_security_js_code=security_code,
    )


@pytest.fixture
def authenticated_client(tmp_path: Path):
    with TestClient(create_app(_settings(tmp_path))) as client:
        response = client.post("/api/auth/login", json={"password": "test-password"})
        assert response.status_code == 200
        yield client


def test_runtime_config_requires_session_and_exposes_only_public_map_fields(tmp_path: Path) -> None:
    with TestClient(create_app(_settings(tmp_path))) as client:
        unauthorized = client.get("/api/map/runtime-config")
        assert unauthorized.status_code == 401
        assert unauthorized.headers["cache-control"] == "no-store"

        assert client.post("/api/auth/login", json={"password": "test-password"}).status_code == 200
        response = client.get("/api/map/runtime-config")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["pragma"] == "no-cache"
    assert response.json() == {
        "configured": True,
        "key": WEB_KEY,
        "service_path": "/_AMapService",
    }
    assert SERVER_CODE not in response.text
    assert "server-rest-key" not in response.text


@pytest.mark.parametrize(
    ("key", "security_code"),
    [("", SERVER_CODE), (WEB_KEY, "")],
)
def test_runtime_config_reports_partial_settings_as_locally_unconfigured(
    tmp_path: Path, key: str, security_code: str
) -> None:
    with TestClient(create_app(_settings(tmp_path, key=key, security_code=security_code))) as client:
        assert client.post("/api/auth/login", json={"password": "test-password"}).status_code == 200
        response = client.get("/api/map/runtime-config")

    assert response.status_code == 200
    assert response.json() == {
        "configured": False,
        "key": None,
        "service_path": "/_AMapService",
    }
    assert SERVER_CODE not in response.text
    assert WEB_KEY not in response.text
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    ("path", "expected_url"),
    [
        ("v3/log/init", "https://restapi.amap.com/v3/log/init"),
        ("v4/map/styles", "https://webapi.amap.com/v4/map/styles"),
    ],
)
def test_proxy_uses_only_fixed_https_targets_and_replaces_browser_credentials(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    path: str,
    expected_url: str,
) -> None:
    seen: list[httpx.Request] = []
    caplog.set_level(logging.INFO, logger="httpx")
    caplog.set_level(logging.DEBUG, logger="httpcore.http11")

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        logging.getLogger("httpx").info("HTTP Request: GET %s 200", request.url)
        logging.getLogger("httpcore.http11").debug("send request target=%s", request.url)
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(web_map, "_new_inner_transport", lambda: httpx.MockTransport(handler))
    response = authenticated_client.get(
        f"/_AMapService/{path}",
        params={
            "query": "sdk-value",
            "callback": "AMap._serviceReady",
            "_t": "cache-token",
            "_": "sdk-flag",
            "KEY": "attacker-key",
            "JSCODE": "attacker-code",
        },
        headers={
            "Authorization": "Bearer user-token",
            "Origin": "https://untrusted.example",
            "Referer": "https://untrusted.example/page",
            "X-Forwarded-For": "203.0.113.9",
        },
    )

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"ok": True}
    assert len(seen) == 1
    upstream = seen[0]
    assert str(upstream.url.copy_with(query=None)) == expected_url
    assert upstream.url.scheme == "https"
    assert upstream.url.params.get_list("key") == [WEB_KEY]
    assert upstream.url.params.get_list("jscode") == [SERVER_CODE]
    assert upstream.url.params.get_list("query") == ["sdk-value"]
    assert upstream.url.params.get_list("callback") == ["AMap._serviceReady"]
    assert upstream.url.params.get_list("_t") == ["cache-token"]
    assert upstream.url.params.get_list("_") == ["sdk-flag"]
    assert not ({"cookie", "authorization", "origin", "referer", "x-forwarded-for"} & set(upstream.headers))
    assert SERVER_CODE not in response.text
    assert SERVER_CODE not in caplog.text
    assert "[REDACTED]" in caplog.text


def test_proxy_rejects_unlisted_path_methods_and_unauthenticated_calls_without_transport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    def forbidden_transport() -> httpx.AsyncBaseTransport:
        nonlocal calls
        calls += 1
        raise AssertionError("blocked request attempted upstream transport")

    monkeypatch.setattr(web_map, "_new_inner_transport", forbidden_transport)
    with TestClient(create_app(_settings(tmp_path))) as client:
        assert client.get("/_AMapService/v3/place/text").status_code == 401
        assert client.get("/_AMapService/v3/log/init").headers["cache-control"] == "no-store"
        assert client.post("/_AMapService/v3/log/init").status_code == 405
        assert client.head("/_AMapService/v3/log/init").status_code == 405
        assert client.post("/api/auth/login", json={"password": "test-password"}).status_code == 200
        assert client.get("/_AMapService/v3/place/text").status_code == 404
        assert client.get("/_AMapService/v3/log/../init").status_code in {404, 405}
        assert client.get("/_AMapService/v3//log/init").status_code == 404
    assert calls == 0


@pytest.mark.parametrize(
    "query",
    [
        {"x" * 65: "value"},
        {"name": "v" * (web_map.MAX_QUERY_VALUE_BYTES + 1)},
        {"name": "first", "NAME": "second"},
        {"line\nbreak": "bad"},
        {"callback": "alert(1)"},
        {"jsonp": "safe);evil()"},
    ],
)
def test_proxy_rejects_ambiguous_or_oversized_scalar_query(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    query: dict[str, str],
) -> None:
    monkeypatch.setattr(
        web_map,
        "_new_inner_transport",
        lambda: (_ for _ in ()).throw(AssertionError("invalid query attempted upstream")),
    )
    response = authenticated_client.get("/_AMapService/v3/log/init", params=query)
    assert response.status_code in {400, 413, 422}


def test_proxy_rejects_redirects_and_does_not_forward_location_or_upstream_body(
    authenticated_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            302,
            headers={"Location": f"https://attacker.example/?jscode={SERVER_CODE}"},
            text=f"redirected {SERVER_CODE}",
        )

    monkeypatch.setattr(web_map, "_new_inner_transport", lambda: httpx.MockTransport(handler))
    response = authenticated_client.get("/_AMapService/v3/log/init")

    assert response.status_code == 502
    assert "location" not in response.headers
    assert SERVER_CODE not in response.text


@pytest.mark.parametrize("status_code", [400, 403, 500, 503])
def test_proxy_does_not_forward_upstream_error_bodies(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
) -> None:
    async def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json={"detail": f"provider failure {SERVER_CODE}"})

    monkeypatch.setattr(web_map, "_new_inner_transport", lambda: httpx.MockTransport(handler))
    response = authenticated_client.get("/_AMapService/v3/log/init")

    assert response.status_code == 502
    assert response.json() == {"detail": "高德地图服务暂不可用"}
    assert SERVER_CODE not in response.text


@pytest.mark.parametrize(
    ("body", "content_type"),
    [
        (SERVER_CODE.encode("utf-8"), "application/json"),
        (b"<html>not a map response</html>", "text/html"),
    ],
)
def test_proxy_refuses_echoed_server_code_and_unsupported_success_types(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    body: bytes,
    content_type: str,
) -> None:
    async def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body, headers={"Content-Type": content_type})

    monkeypatch.setattr(web_map, "_new_inner_transport", lambda: httpx.MockTransport(handler))
    response = authenticated_client.get("/_AMapService/v3/log/init")

    assert response.status_code == 502
    assert SERVER_CODE not in response.text


def test_proxy_bounds_response_and_sanitizes_transport_failures_and_logs(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def oversized(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * (web_map.MAX_RESPONSE_BYTES + 1), headers={"content-type": "application/json"})

    monkeypatch.setattr(web_map, "_new_inner_transport", lambda: httpx.MockTransport(oversized))
    caplog.set_level(logging.DEBUG, logger="httpx")
    caplog.set_level(logging.DEBUG, logger="httpcore")
    too_large = authenticated_client.get("/_AMapService/v3/log/init")
    assert too_large.status_code == 502
    assert SERVER_CODE not in too_large.text

    async def failure(request: httpx.Request) -> httpx.Response:
        try:
            raise RuntimeError(f"failure for {request.url}")
        except RuntimeError:
            logging.getLogger("httpx").exception("upstream transport failed")
        raise httpx.ConnectError(f"failure at {request.url}", request=request)

    monkeypatch.setattr(web_map, "_new_inner_transport", lambda: httpx.MockTransport(failure))
    failed = authenticated_client.get("/_AMapService/v3/log/init")
    assert failed.status_code == 502
    assert failed.json() == {"detail": "高德地图服务暂不可用"}
    assert SERVER_CODE not in failed.text
    assert SERVER_CODE not in caplog.text


def test_proxy_caps_total_query_and_refuses_requests_when_credentials_are_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    def forbidden_transport() -> httpx.AsyncBaseTransport:
        nonlocal calls
        calls += 1
        raise AssertionError("unconfigured map request attempted upstream")

    monkeypatch.setattr(web_map, "_new_inner_transport", forbidden_transport)
    with TestClient(create_app(_settings(tmp_path, security_code=""))) as client:
        assert client.post("/api/auth/login", json={"password": "test-password"}).status_code == 200
        unconfigured = client.get("/_AMapService/v3/log/init")
        assert unconfigured.status_code == 503
        assert unconfigured.headers["cache-control"] == "no-store"
    with TestClient(create_app(_settings(tmp_path))) as client:
        assert client.post("/api/auth/login", json={"password": "test-password"}).status_code == 200
        too_long = client.get(
            "/_AMapService/v3/log/init?"
            + "&".join(f"p{index}=" + ("x" * 100) for index in range(40))
        )
        assert too_long.status_code in {400, 413}
        total_query_too_long = client.get(
            "/_AMapService/v3/log/init?"
            + "&".join(f"p{index}=" + ("x" * 900) for index in range(5))
        )
        assert total_query_too_long.status_code == 413
    assert calls == 0


def test_proxy_enforces_a_total_deadline_and_rejects_request_bodies(
    authenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def slow(_: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.05)
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(web_map, "TOTAL_TIMEOUT_SECONDS", 0.001)
    monkeypatch.setattr(web_map, "_new_inner_transport", lambda: httpx.MockTransport(slow))
    timed_out = authenticated_client.get("/_AMapService/v3/log/init")
    assert timed_out.status_code == 502
    assert SERVER_CODE not in timed_out.text

    body_request = authenticated_client.request(
        "GET", "/_AMapService/v3/log/init", content=b"unexpected body"
    )
    assert body_request.status_code == 400
