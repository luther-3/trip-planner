from app.services.hotel_shortlist_service import HotelShortlistConflict, HotelShortlistService
from test_hotel_shortlist_pipeline import test_shortlist_version_persists_five_slots_and_is_reproducible


def test_placeholder_documents_version_contract():
    assert HotelShortlistConflict("hotel_shortlist_conflict","x").code == "hotel_shortlist_conflict"
