from datetime import date

import pytest
from pydantic import ValidationError

from app.models.hotel_lists import (
    ExtractedHotelListCard,
    HotelListCardCompleteness,
    HotelListFilterClaims,
    HotelListQueryContext,
)
from app.models.hotels import EvidenceSpan, TransportPreference


def context() -> HotelListQueryContext:
    return HotelListQueryContext(
        check_in_date=date(2026, 9, 1),
        check_out_date=date(2026, 9, 3),
        adults=2,
        children=0,
        rooms=1,
        currency="CNY",
        max_total_price_minor=200_000,
        transportation=TransportPreference.PUBLIC_TRANSIT,
        accepted_area_ids=["area-1"],
        sort_label="智能排序",
        filter_claims=HotelListFilterClaims(near_metro=True),
    )


def test_query_context_is_strict_and_dates_are_valid() -> None:
    assert context().currency == "CNY"
    with pytest.raises(ValidationError):
        HotelListQueryContext(**{**context().model_dump(), "check_out_date": date(2026, 9, 1)})
    with pytest.raises(ValidationError):
        HotelListQueryContext(**{**context().model_dump(), "unexpected": True})


def test_list_card_requires_name_evidence_but_allows_unknown_soft_signals() -> None:
    card = ExtractedHotelListCard(
        hotel_name="山城酒店",
        card_order=0,
        completeness=HotelListCardCompleteness.COMPLETE,
        evidence_spans={"hotel_name": EvidenceSpan(start=0, end=4, exact_text="山城酒店")},
    )
    assert card.visible_start_price_minor is None
    with pytest.raises(ValidationError, match="hotel_name"):
        ExtractedHotelListCard(
            hotel_name="山城酒店",
            card_order=0,
            completeness="complete",
            evidence_spans={},
        )


def test_list_starting_price_and_card_limits_are_bounded() -> None:
    with pytest.raises(ValidationError):
        ExtractedHotelListCard(
            hotel_name="山城酒店",
            visible_start_price_minor=0,
            card_order=0,
            completeness="complete",
            evidence_spans={"hotel_name": {"start": 0, "end": 4, "exact_text": "山城酒店"}},
        )
