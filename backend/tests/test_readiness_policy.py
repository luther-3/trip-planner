from datetime import datetime, timezone

import pytest

from app.services.readiness_policy import ReadinessPolicy, sanitize_url


def _proposal(**extra):
    result = {"domain": "audit", "action_type": "reservation", "target_pointer": "/days/0/attractions/0", "target_hash": "h", "severity": "blocking", "evidence": [{"authority": "official"}]}
    result.update(extra); return result


def test_suggested_is_not_official_and_key_stable():
    proposal = _proposal(suggested_check_at="2026-01-01T00:00:00+00:00")
    ok, reason = ReadinessPolicy.validate(proposal)
    assert ok and reason is None
    normalized = ReadinessPolicy.normalize(proposal, trip_version_id="v")
    assert normalized["deadline_kind"] == "suggested"
    assert normalized["action_key"] == ReadinessPolicy.action_key("v", proposal)


def test_official_dates_require_authority_and_order():
    bad, reason = ReadinessPolicy.validate(_proposal(official_deadline="2026-01-01T00:00:00+00:00", evidence=[]))
    assert not bad and reason == "system_evidence_required"
    bad, reason = ReadinessPolicy.validate(_proposal(official_open_at="2026-02-01T00:00:00+00:00", official_deadline="2026-01-01T00:00:00+00:00"))
    assert not bad and reason == "official_open_after_deadline"


def test_url_preserves_business_query_and_redacts_sensitive_and_tracking_pairs():
    raw = (
        "https://example.com/path?scenicId=42&date=2026-11-01&slot=10%3A00"
        "&slot=11%3A00&token=secret&%74oken=encoded-secret&client_secret=x"
        "&utm_source=campaign#booking"
    )
    expected = (
        "https://example.com/path?scenicId=42&date=2026-11-01&slot=10%3A00"
        "&slot=11%3A00"
    )
    assert sanitize_url(raw) == expected
    assert ReadinessPolicy.normalize(
        _proposal(trusted_url=raw), trip_version_id="v"
    )["trusted_url"] == expected


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "ftp://example.com/file",
        "https://user:password@example.com/path?date=2026-11-01",
    ],
)
def test_url_rejects_dangerous_schemes_and_credentials(url):
    with pytest.raises(ValueError):
        sanitize_url(url)
