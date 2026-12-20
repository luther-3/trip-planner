import pytest

from app.repositories.ticket_evidence_repository import (
    TicketEvidenceError,
    TicketEvidenceRepository,
    TicketIdentityGate,
    contains_sensitive_identifier,
    sanitize_ticket_url,
)


def test_identity_gate_requires_exact_trip_pointer_and_name():
    plan = {"days": [{"attractions": [{"name": "故宫", "address": "北京"}]}]}
    assert TicketIdentityGate.check(plan, target_pointer="/days/0/attractions/0", target_label="故宫") == (True, None)
    assert TicketIdentityGate.check(plan, target_pointer="/days/0/attractions/1", target_label="故宫")[0] is False
    assert TicketIdentityGate.check(plan, target_pointer="/days/0/attractions/0", target_label="故宫博物院")[1] == "target_label_mismatch"


def test_urls_are_cleaned_and_sensitive_text_rejected():
    raw = (
        "https://example.com/tickets?scenicId=42&date=2026-11-01&slot=10%3A00"
        "&slot=11%3A00&token=secret&%74oken=encoded-secret&utm_campaign=spring#top"
    )
    assert sanitize_ticket_url(raw) == (
        "https://example.com/tickets?scenicId=42&date=2026-11-01&slot=10%3A00"
        "&slot=11%3A00"
    )
    with pytest.raises(TicketEvidenceError):
        sanitize_ticket_url("http://127.0.0.1/private")
    with pytest.raises(TicketEvidenceError):
        sanitize_ticket_url("http://localhost/private")
    with pytest.raises(ValueError):
        sanitize_ticket_url("https://user:password@example.com/book?date=2026-11-01")
    with pytest.raises(ValueError):
        sanitize_ticket_url("javascript:alert(1)")
    assert contains_sensitive_identifier("请准备 11010519491231002X")
    assert contains_sensitive_identifier("passport G12345678")


def test_collect_requires_existing_ticket_run(tmp_path):
    from app.db import Database
    db = Database(tmp_path)
    db.initialize()
    with pytest.raises(TicketEvidenceError, match="ticket_run_not_found"):
        TicketEvidenceRepository(db).collect(run_id="missing", target_pointer="/days/0/attractions/0", target_label="故宫")


def test_evidence_ttl_is_preserved_and_freshness_is_deterministic():
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    evidence = TicketEvidenceRepository._evidence("official", "official", "ref", "https://official.example", "Museum", {"requirement": "required"}, now.isoformat(), "Museum需预约", valid_until=(now + timedelta(days=7)).isoformat(), now=now)
    assert evidence["valid_until"] is not None and evidence["is_stale"] is False
    restarted = TicketEvidenceRepository._evidence("official", "official", "ref", "https://official.example", "Museum", {"requirement": "required"}, now.isoformat(), "Museum需预约", valid_until=evidence["valid_until"], now=now)
    assert restarted["valid_until"] == evidence["valid_until"] and restarted["is_stale"] is False
