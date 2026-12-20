from datetime import datetime, timezone

from app.repositories.hotel_import_repository import HotelImportRepository
from app.services.hotel_detail_service import HotelDetailService
from app.services.hotel_shortlist_service import HotelShortlistService
from app.services.hotel_shortlist_service import HotelShortlistConflict
from app.repositories.hotel_shortlist_repository import HotelShortlistRepository
import pytest
from app.storage.hotel_storage import HotelStorage
from test_hotel_shortlist_replacements import prepared


def setup_detail(tmp_path):
    database,_batch,shortlists,_service,shortlist,resolved=prepared(tmp_path)
    detail=shortlists.version_detail(shortlist)
    HotelShortlistService(shortlists).confirm(shortlist,expected_digest=detail["candidate_digest"],idempotency_key="confirm")
    storage=HotelStorage(tmp_path,max_bytes=1_000_000,max_count=3,max_pixels=1_000_000,quota_bytes=10_000_000)
    imports=HotelImportRepository(database,storage)
    return database,imports,HotelDetailService(imports,shortlists),shortlist,resolved[0]


def test_linked_detail_import_is_recoverable_and_bound_to_candidate(tmp_path) -> None:
    database,_imports,service,shortlist,candidate=setup_detail(tmp_path)
    created=service.create_text(shortlist,candidate,"酒店1 豪华大床房 可订 600元 每间每晚 税费未知",source_platform="ctrip",captured_at=datetime.now(timezone.utc))
    with database.connect() as connection:
        link=connection.execute("SELECT shortlist_version_id,candidate_id FROM hotel_detail_links WHERE import_id=?",(created.import_id,)).fetchone()
    assert (link["shortlist_version_id"],link["candidate_id"])==(shortlist,candidate)


def test_linked_detail_candidate_cannot_be_auto_replaced_without_second_confirmation(tmp_path) -> None:
    database,_imports,service,shortlist,candidate=setup_detail(tmp_path)
    service.create_text(shortlist,candidate,"酒店1 豪华大床房 可订 600元",source_platform="ctrip",captured_at=datetime.now(timezone.utc))
    repository=HotelShortlistRepository(database); detail=repository.version_detail(shortlist)
    old=next(row for row in detail["entries"] if row["candidate_id"]==candidate)
    with database.connect() as connection:
        replacement=connection.execute("""SELECT c.id FROM hotel_list_candidates c WHERE c.batch_id=? AND c.resolution_status='resolved' AND c.status='usable' AND c.id NOT IN (SELECT candidate_id FROM hotel_shortlist_entries WHERE shortlist_version_id=?) ORDER BY c.version DESC LIMIT 1""",(detail["batch_id"],shortlist)).fetchone()[0]
    with pytest.raises(HotelShortlistConflict) as caught:
        HotelShortlistService(repository).replace(shortlist,replaced_entry_id=old["id"],candidate_id=replacement,expected_digest=detail["candidate_digest"])
    assert caught.value.code=="hotel_shortlist_protected_detail"


def test_linked_detail_platform_must_match_batch_for_meituan_and_fliggy(tmp_path) -> None:
    database,_imports,service,shortlist,candidate=setup_detail(tmp_path)
    with database.transaction() as connection:
        connection.execute("UPDATE hotel_list_batches SET source_platform='meituan' WHERE id=(SELECT batch_id FROM hotel_shortlist_versions WHERE id=?)",(shortlist,))
    created=service.create_text(shortlist,candidate,"详情",source_platform="meituan",captured_at=datetime.now(timezone.utc))
    assert created.import_id
    with pytest.raises(Exception) as caught:
        service.create_text(shortlist,candidate,"另一详情",source_platform="fliggy",captured_at=datetime.now(timezone.utc))
    assert getattr(caught.value,"code",None)=="hotel_detail_context_mismatch"
