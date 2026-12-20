from app.models.hotels import TransportPreference
from app.services.hotel_list_shortlist import PrescreenCandidate, build_shortlist, order_thin_candidates


def candidate(index, *, commute=None, metro=500, price=None, area="a", opening=False, transport=TransportPreference.PUBLIC_TRANSIT, rating=None):
    return PrescreenCandidate(
        f"c{index}", f"p{index}", transport, commute or index * 100, commute or index * 100,
        index, metro, index, price, area, opening, True, rating,
    )


def test_three_core_ignore_price_rating_and_use_strict_commute_order() -> None:
    rows=[candidate(1,price=99999,rating="1.0"),candidate(2,price=1,rating="5.0"),candidate(3,price=2),candidate(4,price=3)]
    result=build_shortlist(rows)
    assert [entry.candidate_id for entry in result[:3]] == ["c1","c2","c3"]


def test_public_transit_1000m_boundary_and_taxi_exception() -> None:
    public=[candidate(1,metro=1000),candidate(2,metro=1001)]
    assert [e.candidate_id for e in build_shortlist(public)] == ["c1"]
    taxi=[candidate(2,metro=None,transport=TransportPreference.TAXI)]
    assert [e.candidate_id for e in build_shortlist(taxi)] == ["c2"]


def test_price_15_percent_and_area_slack_diversity_slots() -> None:
    rows=[candidate(1,commute=100,price=10000),candidate(2,commute=105,price=11000),candidate(3,commute=110,price=12000),candidate(4,commute=400,price=8500),candidate(5,commute=114,area="b"),candidate(6,commute=116,area="c",opening=True)]
    result=build_shortlist(rows)
    assert result[3].candidate_id == "c4" and result[3].reason.value == "visible_price_advantage"
    assert result[4].candidate_id == "c5" and result[4].reason.value == "different_area"


def test_fewer_than_five_and_stable_tie_use_property_id() -> None:
    a=candidate(1,commute=100); b=PrescreenCandidate(**{**a.__dict__,"candidate_id":"c0","property_id":"p0"})
    first=build_shortlist([a,b]); second=build_shortlist([b,a])
    assert first == second and len(first)==2 and first[0].property_id=="p0"


def _thin(candidate_id, *, total, worst, transfers, price, order, opening_status="unknown"):
    return PrescreenCandidate(
        candidate_id, f"property-{candidate_id}", TransportPreference.PUBLIC_TRANSIT,
        total, worst, transfers, 500, order, price,
        "area", False, True, None, None, opening_status, False,
    )


def test_thin_strategy_ordering_uses_distinct_stable_objectives() -> None:
    rows = [
        _thin("central", total=100, worst=400, transfers=2, price=12000, order=2),
        _thin("balanced", total=300, worst=100, transfers=1, price=11000, order=1),
        _thin("balanced-best", total=500, worst=100, transfers=0, price=13000, order=3),
    ]
    assert [item.candidate_id for item in order_thin_candidates(rows, "central_convenience")] == [
        "central", "balanced", "balanced-best"
    ]
    assert [item.candidate_id for item in order_thin_candidates(rows, "balanced")] == [
        "balanced-best", "balanced", "central"
    ]


def test_value_strategy_prioritizes_verified_opening_then_batch_price_not_commute() -> None:
    rows = [
        _thin("short-commute", total=100, worst=100, transfers=0, price=15000, order=0),
        _thin("cheap", total=900, worst=900, transfers=3, price=5000, order=1),
        _thin("new", total=1200, worst=1200, transfers=4, price=18000, order=2, opening_status="verified_new"),
        _thin("unknown-price", total=50, worst=50, transfers=0, price=None, order=3),
    ]
    assert [item.candidate_id for item in order_thin_candidates(rows, "value_potential")] == [
        "new", "cheap", "short-commute", "unknown-price"
    ]
