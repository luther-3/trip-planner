"""Runtime configuration and narrowly scoped AMap JSAPI proxy routes."""

from __future__ import annotations

import asyncio
import logging
import re
from urllib.parse import quote, quote_plus, urlencode

import httpx
from fastapi import APIRouter, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse


router = APIRouter(tags=["网页地图"])

SERVICE_PATH = "/_AMapService"
MAX_QUERY_BYTES = 4096
MAX_QUERY_PARAMETERS = 32
MAX_QUERY_NAME_BYTES = 64
MAX_QUERY_VALUE_BYTES = 1024
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
TOTAL_TIMEOUT_SECONDS = 10.0
UPSTREAM_TIMEOUT = httpx.Timeout(connect=3.0, read=8.0, write=3.0, pool=2.0)

_UPSTREAMS = {
    "v3/log/init": "https://restapi.amap.com/v3/log/init",
    "v4/map/styles": "https://webapi.amap.com/v4/map/styles",
}
_QUERY_NAME = re.compile(r"^[A-Za-z0-9_$~.-]{1,64}$")
_JSONP_IDENTIFIER = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*(?:\.[A-Za-z_$][A-Za-z0-9_$]*)*$")
_JSONP_PARAMETER_NAMES = {
    "callback",
    "jsonp",
    "cb",
    "jsoncallback",
    "jsonp_callback",
    "callbackfunc",
    "callback_func",
    "callbackname",
    "callback_name",
    "jsonpcallback",
    "jsonp_callback_name",
}
_JSCODE_LOG_VALUE = re.compile(
    r"(?i)(jscode[\"']?\s*(?:=|%3d|:|,)\s*[\"']?)[^&\s\"'<>{},\]\)]+"
)


class _JscodeLogFilter(logging.Filter):
    """Redact the server-only query value if an HTTP stack logs a URL."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            formatter = logging.Formatter()
            if record.exc_info:
                rendered = f"{rendered}\n{formatter.formatException(record.exc_info)}"
            if record.stack_info:
                rendered = f"{rendered}\n{record.stack_info}"
            redacted = _JSCODE_LOG_VALUE.sub(r"\1[REDACTED]", rendered)
            if redacted != rendered or record.exc_info or record.stack_info:
                record.msg = redacted
                record.args = ()
                record.exc_info = None
                record.exc_text = None
                record.stack_info = None
        except Exception:
            # Never emit an unformattable HTTP-stack record which may contain
            # the transport-only query value.
            return False
        return True


def _install_jscode_log_filters() -> None:
    # HTTPX's INFO logger sees only the sanitized client URL.  The HTTPCore
    # filters additionally cover lower-level DEBUG records from the transport.
    names = (
        "httpx",
        "httpcore",
        "httpcore.connection",
        "httpcore.http11",
        "httpcore.http2",
        "httpcore.proxy",
        "httpcore._async.connection_pool",
        "httpcore._async.http11",
        "httpcore._async.http2",
        "httpcore._sync.connection_pool",
        "httpcore._sync.http11",
        "httpcore._sync.http2",
    )
    for name in names:
        target = logging.getLogger(name)
        if not any(isinstance(item, _JscodeLogFilter) for item in target.filters):
            target.addFilter(_JscodeLogFilter())


_install_jscode_log_filters()


def _settings(request: Request):
    return request.app.state.settings


def _valid_map_credentials(request: Request) -> tuple[str, str] | None:
    settings = _settings(request)
    key = str(getattr(settings, "amap_web_js_key", "") or "").strip()
    security_code = str(getattr(settings, "amap_security_js_code", "") or "").strip()
    if not key or not security_code:
        return None
    if len(key.encode("utf-8")) > MAX_QUERY_VALUE_BYTES:
        return None
    if len(security_code.encode("utf-8")) > MAX_QUERY_VALUE_BYTES:
        return None
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in key + security_code):
        return None
    return key, security_code


@router.get("/api/map/runtime-config")
async def runtime_map_config(request: Request) -> JSONResponse:
    credentials = _valid_map_credentials(request)
    payload = {
        "configured": credentials is not None,
        "key": credentials[0] if credentials is not None else None,
        "service_path": SERVICE_PATH,
    }
    return JSONResponse(
        payload,
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


def _bounded_query(request: Request, key: str, security_code: str) -> list[tuple[str, str]]:
    raw_query = request.scope.get("query_string", b"")
    if len(raw_query) > MAX_QUERY_BYTES:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail="地图请求参数过长")

    incoming = request.query_params.multi_items()
    if len(incoming) > MAX_QUERY_PARAMETERS:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="地图请求参数无效")

    clean: list[tuple[str, str]] = []
    seen: set[str] = set()
    for name, value in incoming:
        folded = name.casefold()
        if folded in {"key", "jscode"}:
            continue
        if (
            not _QUERY_NAME.fullmatch(name)
            or len(name.encode("utf-8")) > MAX_QUERY_NAME_BYTES
            or len(value.encode("utf-8")) > MAX_QUERY_VALUE_BYTES
            or any(ord(char) < 0x20 or ord(char) == 0x7F for char in name + value)
            or folded in seen
        ):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="地图请求参数无效")
        if folded in _JSONP_PARAMETER_NAMES and not _JSONP_IDENTIFIER.fullmatch(value):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="地图请求参数无效")
        seen.add(folded)
        clean.append((name, value))

    clean.append(("key", key))
    final_size = len(urlencode(clean, doseq=False).encode("ascii"))
    final_size += len(urlencode([("jscode", security_code)]).encode("ascii")) + 1
    if final_size > MAX_QUERY_BYTES:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail="地图请求参数过长")
    return clean


class _JscodeAppendingTransport(httpx.AsyncBaseTransport):
    """Add jscode only below HTTPX's request logger, at the network boundary."""

    def __init__(self, inner: httpx.AsyncBaseTransport, security_code: str) -> None:
        self._inner = inner
        self._security_code = security_code

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        target = _UPSTREAMS.get(request.url.path.lstrip("/"))
        query_items = list(request.url.params.multi_items())
        if (
            request.method != "GET"
            or target is None
            or request.url.scheme != "https"
            or request.url.host not in {"restapi.amap.com", "webapi.amap.com"}
        ):
            raise httpx.RequestError("地图代理目标无效", request=request)

        target_url = httpx.URL(target)
        if any(name.casefold() == "jscode" for name, _ in query_items):
            raise httpx.RequestError("地图代理凭据参数无效", request=request)
        query_items.append(("jscode", self._security_code))
        outgoing_url = target_url.copy_with(query=urlencode(query_items).encode("ascii"))
        outgoing = httpx.Request(
            method="GET",
            url=outgoing_url,
            headers={"Accept": request.headers.get("accept", "*/*")},
            extensions=request.extensions.copy(),
            stream=request.stream,
        )
        return await self._inner.handle_async_request(outgoing)

    async def aclose(self) -> None:
        await self._inner.aclose()


def _new_inner_transport() -> httpx.AsyncBaseTransport:
    return httpx.AsyncHTTPTransport(
        verify=True,
        trust_env=False,
        limits=httpx.Limits(max_connections=8, max_keepalive_connections=2),
    )


def _safe_content_type(value: str | None) -> str | None:
    if not value or len(value) > 256 or any(ord(char) < 0x20 or ord(char) > 0x7E for char in value):
        return None
    media_type = value.split(";", 1)[0].strip().casefold()
    if media_type not in {
        "application/json",
        "application/javascript",
        "application/x-javascript",
        "text/javascript",
        "text/plain",
        "application/octet-stream",
        "image/gif",
    }:
        return None
    return value


def _contains_security_code(body: bytes, security_code: str) -> bool:
    candidates = {
        security_code.encode("utf-8"),
        quote(security_code, safe="").encode("ascii"),
        quote_plus(security_code, safe="").encode("ascii"),
    }
    return any(candidate and candidate in body for candidate in candidates)


async def _read_bounded_response(response: httpx.Response, security_code: str) -> bytes:
    content_length = response.headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) > MAX_RESPONSE_BYTES:
                raise ValueError("response too large")
        except ValueError:
            raise ValueError("response too large") from None

    body = bytearray()
    async for chunk in response.aiter_bytes():
        if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
            raise ValueError("response too large")
        body.extend(chunk)
    result = bytes(body)
    if _contains_security_code(result, security_code):
        raise ValueError("response contained a protected value")
    return result


@router.get(f"{SERVICE_PATH}/{{path:path}}")
async def proxy_amap_service(path: str, request: Request) -> Response:
    if request.method != "GET":
        raise HTTPException(status_code=status.HTTP_405_METHOD_NOT_ALLOWED, detail="地图代理仅接受GET")
    target = _UPSTREAMS.get(path)
    if target is None or path != path.strip("/") or "\\" in path or "//" in path:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="地图服务路径不可用")

    content_length = request.headers.get("content-length")
    transfer_encoding = request.headers.get("transfer-encoding")
    if (content_length not in (None, "0")) or transfer_encoding:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="地图代理仅接受无请求体的GET")

    credentials = _valid_map_credentials(request)
    if credentials is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="网页地图服务未配置")
    key, security_code = credentials
    params = _bounded_query(request, key, security_code)

    transport = _JscodeAppendingTransport(_new_inner_transport(), security_code)
    try:
        async with asyncio.timeout(TOTAL_TIMEOUT_SECONDS):
            async with httpx.AsyncClient(
                transport=transport,
                trust_env=False,
                follow_redirects=False,
                timeout=UPSTREAM_TIMEOUT,
            ) as client:
                async with client.stream(
                    "GET",
                    target,
                    params=params,
                    headers={"Accept": "application/json, text/plain, */*"},
                ) as upstream:
                    if 300 <= upstream.status_code < 400:
                        raise ValueError("redirect refused")
                    if upstream.status_code >= 400:
                        raise ValueError("upstream returned an error status")
                    body = await _read_bounded_response(upstream, security_code)
                    content_type = _safe_content_type(upstream.headers.get("content-type"))
                    if body and content_type is None:
                        raise ValueError("unsupported response type")
                    response_headers = {"Cache-Control": "no-store", "Pragma": "no-cache"}
                    if content_type is not None:
                        response_headers["Content-Type"] = content_type
                    return Response(
                        content=body,
                        status_code=upstream.status_code,
                        headers=response_headers,
                    )
    except HTTPException:
        raise
    except (httpx.HTTPError, TimeoutError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="高德地图服务暂不可用",
        ) from None
