"""Bounded, unauthenticated official-page reader with SSRF protection."""

from dataclasses import dataclass
from hashlib import sha256
import asyncio
import ipaddress
import socket
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

from ...models.audit import SourceAttemptStatus
from .base import SourceFailure


class UnsafeURL(ValueError):
    pass


@dataclass(frozen=True)
class OfficialPageResult:
    url: str
    content_type: str
    text: str
    content_hash: str
    title: str | None = None


def _safe_ip(value: str) -> bool:
    address = ipaddress.ip_address(value)
    return address.is_global and not (address.is_private or address.is_loopback or address.is_link_local or address.is_multicast or address.is_reserved or address.is_unspecified)


class SafeOfficialPageProvider:
    def __init__(self, *, timeout_seconds: float = 15, max_bytes: int = 2 * 1024 * 1024,
                 max_redirects: int = 3, transport: httpx.AsyncBaseTransport | None = None,
                 resolve_host=None) -> None:
        self.timeout_seconds = timeout_seconds
        self.max_bytes = max_bytes
        self.max_redirects = max_redirects
        self.transport = transport
        self.resolve_host = resolve_host or socket.getaddrinfo

    def validate_url(self, url: str) -> str:
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or parts.username or parts.password or not parts.hostname:
            raise UnsafeURL("unsupported or credential-bearing URL")
        host = parts.hostname
        try:
            resolved = self.resolve_host(host, parts.port or (443 if parts.scheme == "https" else 80), type=socket.SOCK_STREAM)
        except TypeError:
            resolved = self.resolve_host(host)
        except OSError as exc:
            raise UnsafeURL("DNS resolution failed") from exc
        addresses: list[str] = []
        for entry in resolved:
            sockaddr = entry[4] if len(entry) > 4 else entry
            addresses.append(str(sockaddr[0] if isinstance(sockaddr, tuple) else sockaddr))
        if not addresses or any(not _safe_ip(address) for address in addresses):
            raise UnsafeURL("target resolves to a non-public address")
        # Query parameters often select the actual business page (hotel, ticket,
        # date, announcement, etc.).  Strip only fragments, which are never sent
        # to the server; every redirected URL still passes this same validation.
        return urlunsplit((parts.scheme, parts.netloc, parts.path or "/", parts.query, ""))

    async def fetch(self, url: str) -> OfficialPageResult | SourceFailure:
        current = url
        try:
            async with httpx.AsyncClient(timeout=self.timeout_seconds, follow_redirects=False,
                                         transport=self.transport, headers={"User-Agent": "TripPlannerAudit/1.0", "Accept": "text/html,text/plain,application/json"}) as client:
                for _ in range(self.max_redirects + 1):
                    current = self.validate_url(current)
                    response = await client.get(current)
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if not location:
                            return SourceFailure(SourceAttemptStatus.REJECTED, "redirect_missing_location", "重定向缺少目标", False)
                        current = urljoin(current, location)
                        continue
                    if response.status_code >= 400:
                        retryable = response.status_code == 429 or response.status_code >= 500
                        return SourceFailure(SourceAttemptStatus.RATE_LIMITED if response.status_code == 429 else SourceAttemptStatus.FAILED, f"http_{response.status_code}", "官方页面请求失败", retryable)
                    content_type = response.headers.get("content-type", "").split(";", 1)[0].lower()
                    if content_type not in {"text/html", "text/plain", "application/json"}:
                        return SourceFailure(SourceAttemptStatus.REJECTED, "content_type_rejected", "官方页面内容类型不受支持", False)
                    body = response.content
                    if len(body) > self.max_bytes:
                        return SourceFailure(SourceAttemptStatus.REJECTED, "response_too_large", "官方页面响应过大", False)
                    text = body.decode(response.encoding or "utf-8", errors="replace")
                    return OfficialPageResult(current, content_type, text, sha256(body).hexdigest())
                return SourceFailure(SourceAttemptStatus.REJECTED, "redirect_limit", "官方页面重定向次数过多", False)
        except UnsafeURL as exc:
            return SourceFailure(SourceAttemptStatus.REJECTED, "ssrf_rejected", str(exc), False)
        except (httpx.TimeoutException, TimeoutError):
            return SourceFailure(SourceAttemptStatus.TIMEOUT, "timeout", "官方页面请求超时", True)
        except httpx.HTTPError:
            return SourceFailure(SourceAttemptStatus.FAILED, "network_error", "官方页面网络请求失败", True)
