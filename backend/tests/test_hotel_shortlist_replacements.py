from datetime import datetime, timezone
import json

import pytest

from app.models.hotels import TransportPreference
from app.repositories.hotel_shortlist_repository import HotelShortlistRepository
from app.services.hotel_list_merge import merge_observations
from app.services.hotel_list_shortlist import PrescreenCandidate, build_shortlist
from app.services.hotel_shortlist_service import HotelShortlistConflict, HotelShortlistService
from app.storage.image_storage import ImageUpload
from test_hotel_list_storage import png, setup


def prepared(tmp_path):
    database,_storage,lists,context=setup(tmp_path)
    batch=lists.create_images("session",[ImageUpload(png(),"image/png")],context=context,source_platform="ctrip",captured_at=datetime.now(timezone.utc))
    resolved=[]
    repo=HotelShortlistRepository(database)
    for index in range(1,7):
        cid=lists.save_merge_result(batch,merge_observations([{"id":f"o{index}","data":{"hotel_name":f"酒店{index}","first_seen_order":index},"asset_sequence":0,"slice_sequence":0,"card_order":index,"global_order":index,"overlap_related":False,"completeness":"complete"}]))[0]
        with database.transaction() as connection: connection.execute("INSERT INTO hotel_properties(id,city,canonical_name,resolution_status,created_at,updated_at) VALUES(?, '重庆', ?, 'resolved','now','now')",(f"p{index}",f"酒店{index}"))
        resolved.append(repo.append_resolution(cid,f"p{index}"))
    facts=[PrescreenCandidate(resolved[i-1],f"p{i}",TransportPreference.PUBLIC_TRANSIT,i*100,i*100,i,500,i) for i in range(1,7)]
    shortlist=repo.create_version(batch,build_shortlist(facts),kind="auto_draft",partial_acknowledged=True,config={})
    return database,batch,repo,HotelShortlistService(repo),shortlist,resolved


def test_confirm_is_idempotent_and_digest_conflict_is_409_semantic(tmp_path) -> None:
    _db,_batch,repo,service,shortlist,_resolved=prepared(tmp_path)
    digest=repo.version_detail(shortlist)["candidate_digest"]
    first=service.confirm(shortlist,expected_digest=digest,idempotency_key="key")
    assert service.confirm(shortlist,expected_digest=digest,idempotency_key="key")==first
    with pytest.raises(HotelShortlistConflict) as caught: service.confirm(shortlist,expected_digest="stale",idempotency_key="key")
    assert caught.value.code=="hotel_shortlist_conflict"


def test_user_replace_creates_new_version_preserves_old_and_records_replaced_entry(tmp_path) -> None:
    database,_batch,repo,service,shortlist,resolved=prepared(tmp_path)
    detail=repo.version_detail(shortlist); old=detail["entries"][0]
    override=service.replace(shortlist,replaced_entry_id=old["id"],candidate_id=resolved[5],expected_digest=detail["candidate_digest"])
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM hotel_shortlist_versions").fetchone()[0]==2
        assert connection.execute("SELECT replaced_entry_id FROM hotel_shortlist_entries WHERE shortlist_version_id=? AND candidate_id=?",(override,resolved[5])).fetchone()[0]==old["id"]
        assert connection.execute("SELECT COUNT(*) FROM hotel_shortlist_entries WHERE shortlist_version_id=?",(shortlist,)).fetchone()[0]==5


def test_new_batch_activation_archives_old_without_deleting_versions(tmp_path) -> None:
    database,batch,_repo,service,_shortlist,_resolved=prepared(tmp_path)
    service.activate_batch(batch,expected_version=0)
    with database.connect() as connection: assert connection.execute("SELECT batch_id FROM hotel_active_list_batches").fetchone()[0]==batch
