from datetime import date, datetime, timezone

import pytest
from pydantic import ValidationError

from app.models.hotels import (
    AvailabilityStatus,
    EvidenceSpan,
    ExtractedHotelOffer,
    HotelProperty,
    HotelSearchContext,
    PriceScope,
    PropertyResolutionStatus,
    TaxStatus,
    TransportPreference,
)


def test_hotel_search_context_is_strict_and_has_positive_nights() -> None:
    context = HotelSearchContext(
        check_in_date=date(2026, 9, 1),
        check_out_date=date(2026, 9, 4),
        adults=2,
        children=0,
        rooms=1,
        currency="CNY",
        max_total_price_minor=300_000,
        transportation=TransportPreference.PUBLIC_TRANSIT,
        center_preference=True,
    )
    assert context.nights == 3

    with pytest.raises(ValidationError):
        HotelSearchContext(**{**context.model_dump(), "unexpected": True})
    with pytest.raises(ValidationError):
        HotelSearchContext(
            **{
                **context.model_dump(),
                "check_out_date": context.check_in_date,
            }
        )
    with pytest.raises(ValidationError):
        HotelSearchContext(**{**context.model_dump(), "currency": "USD"})


def test_extracted_offer_requires_traceable_core_fields() -> None:
    source = "某酒店 可订 600元 每间每晚 含税"
    spans = {
        "hotel_name": EvidenceSpan(start=0, end=3, exact_text="某酒店"),
        "availability": EvidenceSpan(start=4, end=6, exact_text="可订"),
        "displayed_price_minor": EvidenceSpan(start=7, end=11, exact_text="600元"),
        "price_scope": EvidenceSpan(start=12, end=16, exact_text="每间每晚"),
        "tax_status": EvidenceSpan(start=17, end=19, exact_text="含税"),
    }
    offer = ExtractedHotelOffer(
        hotel_name="某酒店",
        displayed_price_minor=60_000,
        price_scope=PriceScope.PER_ROOM_PER_NIGHT,
        tax_status=TaxStatus.INCLUDED,
        availability=AvailabilityStatus.AVAILABLE,
        evidence_spans=spans,
    )
    assert all(source[span.start : span.end] == span.exact_text for span in spans.values())
    with pytest.raises(ValidationError):
        ExtractedHotelOffer(
            **{
                **offer.model_dump(),
                "evidence_spans": {"hotel_name": spans["hotel_name"]},
            }
        )


def test_hotel_property_coordinates_are_bounded_and_paired() -> None:
    now = datetime.now(timezone.utc)
    with pytest.raises(ValidationError):
        HotelProperty(
            id="property",
            city="杭州",
            canonical_name="某酒店",
            longitude=120.1,
            resolution_status=PropertyResolutionStatus.REVIEW_REQUIRED,
            created_at=now,
            updated_at=now,
        )
