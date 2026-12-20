"""Pure deterministic eligibility, newness, strict ranking, and alternatives."""

from dataclasses import dataclass, replace
from datetime import date, datetime
from fractions import Fraction
from functools import cmp_to_key
from typing import Literal


TransportMode = Literal["public_transit", "taxi"]


@dataclass(frozen=True)
class HotelRuleConfig:
    metro_walk_max_meters: int = 1000
    new_window_years: int = 2
    chain_window_years: int = 3
    maturity_days: int = 90
    price_advantage: Fraction = Fraction(15, 100)
    commute_advantage: Fraction = Fraction(20, 100)
    area_slack: Fraction = Fraction(15, 100)
    brand_allowlist: frozenset[str] = frozenset(
        {
            "hanting",
            "nihao",
            "starway",
            "orange",
            "ji",
            "citigo",
            "crystal-orange",
            "intercity",
            "manxin",
        }
    )


@dataclass(frozen=True)
class HotelCandidateFacts:
    property_id: str
    snapshot_id: str | None
    pinned: bool
    snapshot_confirmed: bool
    snapshot_expires_at: datetime | None
    context_matches: bool
    availability: str
    property_resolved: bool
    property_city: str
    trip_city: str
    normalized_total_price_minor: int | None
    max_total_price_minor: int
    unresolved_core_issue: bool
    route_complete: bool
    transportation: TransportMode
    metro_entrance_walk_meters: int | None
    total_commute_seconds: int | None
    worst_day_commute_seconds: int | None
    total_transfer_count: int | None
    area_id: str | None
    price_comparable_group: str | None
    check_in_date: date
    opening_value: str | None = None
    opening_precision: str | None = None
    opening_status: str = "unknown"
    brand_id: str | None = None
    brand_confirmed: bool = False


@dataclass(frozen=True)
class EvaluatedHotelCandidate:
    facts: HotelCandidateFacts
    eligibility: str
    reasons: tuple[str, ...]
    newness_tier: int
    opening_status: str
    maturity_risk: bool
    opening_date_conservative: date | None
    strict_rank: int | None = None
    slot: str = "unselected"
    alternative_dimensions: tuple[str, ...] = ()
    alternative_score: Fraction | None = None


def _subtract_calendar_years(value: date, years: int) -> date:
    try:
        return value.replace(year=value.year - years)
    except ValueError:
        return value.replace(year=value.year - years, day=28)


def _conservative_opening(value: str | None, precision: str | None) -> date | None:
    if not value or not precision:
        return None
    try:
        if precision == "year":
            return date(int(value), 1, 1)
        if precision == "month":
            parsed = datetime.strptime(value, "%Y-%m")
            return date(parsed.year, parsed.month, 1)
        if precision == "day":
            return date.fromisoformat(value)
    except (ValueError, TypeError):
        return None
    return None


def evaluate_candidate(
    facts: HotelCandidateFacts,
    *,
    run_created_at: datetime,
    config: HotelRuleConfig = HotelRuleConfig(),
) -> EvaluatedHotelCandidate:
    reasons: list[str] = []
    if not facts.pinned or facts.snapshot_id is None:
        reasons.append("snapshot_not_pinned")
    if not facts.snapshot_confirmed:
        reasons.append("snapshot_not_confirmed")
    if facts.snapshot_expires_at is None or facts.snapshot_expires_at <= run_created_at:
        reasons.append("snapshot_expired")
    if not facts.context_matches:
        reasons.append("context_mismatch")
    if facts.availability != "available":
        reasons.append("not_available")
    if not facts.property_resolved or facts.property_city != facts.trip_city:
        reasons.append("property_unresolved")
    if facts.normalized_total_price_minor is None:
        reasons.append("price_unknown")
    elif facts.normalized_total_price_minor > facts.max_total_price_minor:
        reasons.append("over_budget")
    if facts.unresolved_core_issue:
        reasons.append("unresolved_core_issue")
    if not facts.route_complete:
        reasons.append("route_incomplete")
    if facts.transportation == "public_transit":
        if facts.metro_entrance_walk_meters is None:
            reasons.append("metro_walk_unknown")
        elif facts.metro_entrance_walk_meters > config.metro_walk_max_meters:
            reasons.append("metro_walk_exceeded")

    eligibility = "eligible"
    if "price_unknown" in reasons:
        eligibility = "pending_price"
    if "route_incomplete" in reasons or "metro_walk_unknown" in reasons:
        eligibility = "route_unknown"
    hard_failures = set(reasons) - {"price_unknown", "route_incomplete", "metro_walk_unknown"}
    if hard_failures:
        eligibility = "ineligible"

    opening = _conservative_opening(facts.opening_value, facts.opening_precision)
    verified = facts.opening_status == "confirmed" and opening is not None
    years = (
        config.chain_window_years
        if facts.brand_confirmed
        and facts.brand_id is not None
        and facts.brand_id in config.brand_allowlist
        else config.new_window_years
    )
    cutoff = _subtract_calendar_years(facts.check_in_date, years)
    is_new = verified and cutoff <= opening <= facts.check_in_date
    tier = 0 if is_new else 1
    maturity = bool(
        is_new
        and opening is not None
        and 0 <= (facts.check_in_date - opening).days < config.maturity_days
    )
    display_status = facts.opening_status
    if verified and opening is not None and opening > facts.check_in_date:
        display_status = "conflict"
    elif verified:
        display_status = "verified_new" if is_new else "verified_not_new"
    elif facts.opening_status not in {"conflict", "unknown"}:
        display_status = "unknown"
    return EvaluatedHotelCandidate(
        facts,
        eligibility,
        tuple(reasons),
        tier,
        display_status,
        maturity,
        opening,
    )


def _required_metric(value: int | None) -> int:
    if value is None:
        raise ValueError("eligible candidate is missing a ranking metric")
    return value


def _primary_key(candidate: EvaluatedHotelCandidate) -> tuple[int, ...]:
    facts = candidate.facts
    if facts.transportation == "public_transit":
        return (
            candidate.newness_tier,
            _required_metric(facts.total_commute_seconds),
            _required_metric(facts.worst_day_commute_seconds),
            _required_metric(facts.total_transfer_count),
            _required_metric(facts.metro_entrance_walk_meters),
        )
    return (
        candidate.newness_tier,
        _required_metric(facts.total_commute_seconds),
        _required_metric(facts.worst_day_commute_seconds),
    )


def _compare(first: EvaluatedHotelCandidate, second: EvaluatedHotelCandidate) -> int:
    first_primary, second_primary = _primary_key(first), _primary_key(second)
    if first_primary != second_primary:
        return -1 if first_primary < second_primary else 1
    same_price_group = (
        first.facts.price_comparable_group is not None
        and first.facts.price_comparable_group == second.facts.price_comparable_group
    )
    if same_price_group:
        first_price = _required_metric(first.facts.normalized_total_price_minor)
        second_price = _required_metric(second.facts.normalized_total_price_minor)
        if first_price != second_price:
            return -1 if first_price < second_price else 1
    if first.facts.property_id == second.facts.property_id:
        return 0
    return -1 if first.facts.property_id < second.facts.property_id else 1


def strict_rank(candidates: list[EvaluatedHotelCandidate]) -> list[EvaluatedHotelCandidate]:
    eligible = [candidate for candidate in candidates if candidate.eligibility == "eligible"]
    modes = {candidate.facts.transportation for candidate in eligible}
    if len(modes) > 1:
        raise ValueError("candidates from different transport modes cannot share a ranking")
    ordered = sorted(eligible, key=cmp_to_key(_compare))
    return [replace(candidate, strict_rank=index + 1) for index, candidate in enumerate(ordered)]


def select_candidate_slots(
    ranked: list[EvaluatedHotelCandidate],
    *,
    accepted_area_ids: set[str],
    config: HotelRuleConfig = HotelRuleConfig(),
) -> list[EvaluatedHotelCandidate]:
    if not ranked:
        return []
    ordered = sorted(ranked, key=lambda candidate: candidate.strict_rank or 10**9)
    selected: list[EvaluatedHotelCandidate] = []
    if ordered:
        selected.append(replace(ordered[0], slot="strict_1"))
    if len(ordered) >= 2:
        selected.append(replace(ordered[1], slot="strict_2"))
    if len(ordered) < 3:
        return selected

    first = ordered[0]
    alternatives: list[tuple[Fraction, int, str, tuple[str, ...], EvaluatedHotelCandidate]] = []
    first_commute = _required_metric(first.facts.total_commute_seconds)
    for candidate in ordered[2:]:
        dimensions: list[str] = []
        scores: list[Fraction] = []
        if (
            first.facts.price_comparable_group is not None
            and first.facts.price_comparable_group == candidate.facts.price_comparable_group
        ):
            first_price = _required_metric(first.facts.normalized_total_price_minor)
            candidate_price = _required_metric(candidate.facts.normalized_total_price_minor)
            if first_price > 0:
                saving = Fraction(first_price - candidate_price, first_price)
                if saving >= config.price_advantage:
                    dimensions.append("price")
                    scores.append(saving / config.price_advantage)
        commute = _required_metric(candidate.facts.total_commute_seconds)
        if first_commute > 0:
            commute_saving = Fraction(first_commute - commute, first_commute)
            if commute_saving >= config.commute_advantage:
                dimensions.append("commute")
                scores.append(commute_saving / config.commute_advantage)
            area_ratio = Fraction(commute, first_commute)
            if (
                candidate.facts.area_id is not None
                and candidate.facts.area_id != first.facts.area_id
                and candidate.facts.area_id in accepted_area_ids
                and area_ratio <= 1 + config.area_slack
            ):
                dimensions.append("area")
                scores.append(1 + max(Fraction(0), (1 + config.area_slack - area_ratio) / config.area_slack))
        if scores:
            alternatives.append(
                (
                    max(scores),
                    candidate.strict_rank or 10**9,
                    candidate.facts.property_id,
                    tuple(dimensions),
                    candidate,
                )
            )
    if alternatives:
        score, _, _, dimensions, candidate = sorted(
            alternatives, key=lambda item: (-item[0], item[1], item[2])
        )[0]
        selected.append(
            replace(
                candidate,
                slot="alternative",
                alternative_dimensions=dimensions,
                alternative_score=score,
            )
        )
    else:
        selected.append(replace(ordered[2], slot="alternative"))
    return selected
