from dataclasses import replace
from datetime import timedelta

from app.services.hotel_rules import (
    evaluate_candidate,
    select_candidate_slots,
    strict_rank,
)
from test_hotel_eligibility import RUN_AT, facts


def evaluated(property_id: str, **changes):
    return evaluate_candidate(
        facts(property_id=property_id, snapshot_id=f"s-{property_id}", **changes),
        run_created_at=RUN_AT,
    )


def test_verified_newness_precedes_all_commute_and_price_metrics() -> None:
    new_slow = evaluated("new", total_commute_seconds=20000, normalized_total_price_minor=100000)
    old_fast = evaluated(
        "old",
        total_commute_seconds=1000,
        normalized_total_price_minor=10000,
        opening_value="2020-01-01",
    )
    ranked = strict_rank([old_fast, new_slow])
    assert [item.facts.property_id for item in ranked] == ["new", "old"]


def test_transit_and_taxi_keys_and_stable_price_comparability() -> None:
    base = dict(
        total_commute_seconds=10000,
        worst_day_commute_seconds=3000,
        total_transfer_count=2,
        metro_entrance_walk_meters=500,
    )
    cheaper = evaluated("b", normalized_total_price_minor=90000, **base)
    costly = evaluated("a", normalized_total_price_minor=100000, **base)
    assert [item.facts.property_id for item in strict_rank([costly, cheaper])] == ["b", "a"]

    incomparable = evaluated(
        "c",
        normalized_total_price_minor=1,
        price_comparable_group="other",
        **base,
    )
    assert [item.facts.property_id for item in strict_rank([cheaper, incomparable])] == ["b", "c"]

    taxi_a = evaluated(
        "taxi-a",
        transportation="taxi",
        metro_entrance_walk_meters=None,
        total_commute_seconds=5000,
        worst_day_commute_seconds=2000,
        total_transfer_count=None,
    )
    taxi_b = evaluated(
        "taxi-b",
        transportation="taxi",
        metro_entrance_walk_meters=None,
        total_commute_seconds=5001,
        worst_day_commute_seconds=100,
        total_transfer_count=None,
    )
    assert strict_rank([taxi_b, taxi_a])[0].facts.property_id == "taxi-a"


def test_alternative_thresholds_are_inclusive_and_ties_are_stable() -> None:
    first = evaluated("p1", normalized_total_price_minor=100000, area_id="a1")
    second = evaluated("p2", total_commute_seconds=10001, area_id="a1")
    price_boundary = evaluated(
        "p3",
        opening_value="2020-01-01",
        normalized_total_price_minor=85000,
        total_commute_seconds=20000,
        area_id="a1",
    )
    commute_boundary = evaluated(
        "p4",
        opening_value="2020-01-01",
        total_commute_seconds=8000,
        area_id="a1",
    )
    area_boundary = evaluated(
        "p5",
        opening_value="2020-01-01",
        total_commute_seconds=11500,
        area_id="a2",
    )
    ranked = strict_rank([first, second, price_boundary, commute_boundary, area_boundary])
    selected = select_candidate_slots(ranked, accepted_area_ids={"a1", "a2"})
    assert [item.slot for item in selected] == ["strict_1", "strict_2", "alternative"]
    # All three hit exactly score 1; lower strict rank is the deterministic tie break.
    assert selected[2].facts.property_id == "p4"
    assert selected[2].alternative_dimensions == ("commute",)


def test_no_qualifying_alternative_falls_back_and_never_pads() -> None:
    ranked = strict_rank(
        [
            evaluated("p1"),
            evaluated("p2", total_commute_seconds=10001),
            evaluated("p3", total_commute_seconds=10002),
        ]
    )
    selected = select_candidate_slots(ranked, accepted_area_ids={"a1"})
    assert [item.facts.property_id for item in selected] == ["p1", "p2", "p3"]
    assert selected[2].alternative_dimensions == ()

    only_two = select_candidate_slots(ranked[:2], accepted_area_ids={"a1"})
    assert len(only_two) == 2
