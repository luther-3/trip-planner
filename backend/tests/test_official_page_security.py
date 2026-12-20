import httpx
import pytest

from app.adapters.audit.official_page import SafeOfficialPageProvider
from app.adapters.audit.official_fact_extract import extract_hotel_official_facts


def public_dns(*args, **kwargs):
    return [(None, None, None, None, ("93.184.216.34", 0))]


@pytest.mark.asyncio
async def test_safe_reader_rejects_private_target_before_request():
    called = False
    async def handler(_request):
        nonlocal called; called = True
        return httpx.Response(200, text="secret", headers={"content-type": "text/plain"})
    provider = SafeOfficialPageProvider(transport=httpx.MockTransport(handler), resolve_host=lambda *_a, **_k: [(None,None,None,None,("127.0.0.1",0))])
    result = await provider.fetch("http://internal.example/a")
    assert result.error_code == "ssrf_rejected" and not called


@pytest.mark.asyncio
async def test_reader_limits_content_and_does_not_send_auth_headers():
    seen = {}
    async def handler(request):
        seen.update(request.headers)
        return httpx.Response(200, content=b"x" * 20, headers={"content-type": "text/plain"})
    provider = SafeOfficialPageProvider(max_bytes=10, transport=httpx.MockTransport(handler), resolve_host=public_dns)
    result = await provider.fetch("https://example.com/a?token=secret#fragment")
    assert result.error_code == "response_too_large"
    assert "authorization" not in seen and "cookie" not in seen and "referer" not in seen


@pytest.mark.asyncio
async def test_reader_preserves_business_query_and_removes_fragment_before_request():
    seen_url = None

    async def handler(request):
        nonlocal seen_url
        seen_url = str(request.url)
        return httpx.Response(200, text="酒店页面", headers={"content-type": "text/plain"})

    provider = SafeOfficialPageProvider(
        transport=httpx.MockTransport(handler), resolve_host=public_dns
    )
    result = await provider.fetch("https://example.com/ticket?id=123&date=2026-10-04#details")
    assert result.url == "https://example.com/ticket?id=123&date=2026-10-04"
    assert seen_url == "https://example.com/ticket?id=123&date=2026-10-04"


@pytest.mark.asyncio
async def test_redirect_target_with_query_is_revalidated_and_preserved():
    requested = []

    async def handler(request):
        requested.append(str(request.url))
        if request.url.path == "/start":
            return httpx.Response(302, headers={"location": "/ticket?id=123&date=2026-10-04#section"})
        return httpx.Response(200, text="指定票种页面", headers={"content-type": "text/plain"})

    provider = SafeOfficialPageProvider(
        transport=httpx.MockTransport(handler), resolve_host=public_dns
    )
    result = await provider.fetch("https://example.com/start")

    assert result.url == "https://example.com/ticket?id=123&date=2026-10-04"
    assert requested == [
        "https://example.com/start",
        "https://example.com/ticket?id=123&date=2026-10-04",
    ]


def test_hotel_official_extract_requires_entity_and_rejects_renovation_date():
    page = type(
        "Page",
        (),
        {
            "text": (
                "<html><body>全季酒店（西湖店） 开业时间：2024年 "
                "2025年装修 品牌：全季</body></html>"
            )
        },
    )()
    facts = extract_hotel_official_facts(page, property_name="全季酒店（西湖店）")
    assert {(fact.field.value, fact.value) for fact in facts} == {
        ("opening_date", "2024"),
        ("brand_id", "全季"),
    }
    assert all(fact.entity_matched for fact in facts)
