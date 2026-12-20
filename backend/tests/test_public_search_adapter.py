import pytest

from app.adapters.audit.public_search import CallBudget, DisabledPublicSearchProvider, SearchQuery


@pytest.mark.asyncio
async def test_disabled_search_is_capability_failure_not_exception():
    result = await DisabledPublicSearchProvider().search_official_sources(SearchQuery("景点"), CallBudget(1))
    assert result.error_code == "search_not_configured"
