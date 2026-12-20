from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

from app.services.hotel_rules import (
    HotelCandidateFacts,
    HotelRuleConfig,
    evaluate_candidate,
)


RUN_AT = datetime(2026, 8, 17, tzinfo=timezone.utc)


def facts(**changes) -> HotelCandidateFacts:
    value = HotelCandidateFacts(
        property_id="p1",
        snapshot_id="s1",
        pinned=True,
        snapshot_confirmed=True,
        snapshot_expires_at=RUN_AT + timedelta(hours=1),
        context_matches=True,
        availability="available",
        property_resolved=True,
        property_city="杭州",
        trip_city="杭州",
        normalized_total_price_minor=100000,
        max_total_price_minor=100000,
        unresolved_core_issue=False,
        route_complete=True,
        transportation="public_transit",
        metro_entrance_walk_meters=1000,
        total_commute_seconds=10000,
        worst_day_commute_seconds=3000,
        total_transfer_count=2,
        area_id="a1",
        price_comparable_group="group",
        check_in_date=date(2026, 9, 1),
        opening_value="2024-09-01",
        opening_precision="day",
        opening_status="confirmed",
    )
    return replace(value, **changes)


def test_all_hard_gates_and_exact_metro_boundary() -> None:
    assert evaluate_candidate(facts(), run_created_at=RUN_AT).eligibility == "eligible"
    exceeded = evaluate_candidate(
        facts(metro_entrance_walk_meters=1001), run_created_at=RUN_AT
    )
    assert exceeded.eligibility == "ineligible"
    assert "metro_walk_exceeded" in exceeded.reasons
    assert evaluate_candidate(
        facts(transportation="taxi", metro_entrance_walk_meters=5000),
        run_created_at=RUN_AT,
    ).eligibility == "eligible"

    cases = [
        {"pinned": False},
        {"snapshot_confirmed": False},
        {"snapshot_expires_at": RUN_AT},
        {"context_matches": False},
        {"availability": "unknown"},
        {"property_resolved": False},
        {"property_city": "上海"},
        {"normalized_total_price_minor": 100001},
        {"unresolved_core_issue": True},
    ]
    for change in cases:
        assert evaluate_candidate(facts(**change), run_created_at=RUN_AT).eligibility == "ineligible"
    assert evaluate_candidate(
        facts(route_complete=False), run_created_at=RUN_AT
    ).eligibility == "route_unknown"
    assert evaluate_candidate(
        facts(normalized_total_price_minor=None), run_created_at=RUN_AT
    ).eligibility == "pending_price"


def test_newness_uses_checkin_calendar_years_and_conservative_precision() -> None:
    exact_cutoff = evaluate_candidate(facts(), run_created_at=RUN_AT)
    assert exact_cutoff.newness_tier == 0

    year_only = evaluate_candidate(
        facts(opening_value="2024", opening_precision="year"), run_created_at=RUN_AT
    )
    assert year_only.newness_tier == 1

    chain = evaluate_candidate(
        facts(
            opening_value="2023-09-01",
            brand_id="ji",
            brand_confirmed=True,
        ),
        run_created_at=RUN_AT,
    )
    assert chain.newness_tier == 0
    unverified_brand = evaluate_candidate(
        replace(chain.facts, brand_confirmed=False), run_created_at=RUN_AT
    )
    assert unverified_brand.newness_tier == 1

    leap = evaluate_candidate(
        facts(
            check_in_date=date(2028, 2, 29),
            opening_value="2026-02-28",
        ),
        run_created_at=RUN_AT,
    )
    assert leap.newness_tier == 0
    future = evaluate_candidate(
        facts(opening_value="2026-09-02"), run_created_at=RUN_AT
    )
    assert (
        future.newness_tier == 1
        and future.maturity_risk is False
        and future.opening_status == "conflict"
    )


def test_ninety_day_maturity_boundary_and_unknown_opening() -> None:
    check_in = date(2026, 9, 1)
    risk = evaluate_candidate(
        facts(opening_value=(check_in - timedelta(days=89)).isoformat()),
        run_created_at=RUN_AT,
    )
    mature = evaluate_candidate(
        facts(opening_value=(check_in - timedelta(days=90)).isoformat()),
        run_created_at=RUN_AT,
    )
    assert risk.newness_tier == 0 and risk.maturity_risk is True
    assert mature.newness_tier == 0 and mature.maturity_risk is False
    unknown = evaluate_candidate(
        facts(opening_value=None, opening_precision=None, opening_status="unknown"),
        run_created_at=RUN_AT,
    )
    assert unknown.eligibility == "eligible" and unknown.newness_tier == 1
