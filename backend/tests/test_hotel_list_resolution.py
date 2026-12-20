from datetime import datetime, timezone

from app.repositories.hotel_shortlist_repository import HotelShortlistRepository
from app.services.hotel_list_merge import merge_observations
from app.storage.image_storage import ImageUpload
from test_hotel_list_storage import png, setup


def test_resolution_appends_candidate_version_and_requires_confirmed_property(tmp_path) -> None:
    database,_storage,lists,context=setup(tmp_path)
    batch=lists.create_images("session",[ImageUpload(png(),"image/png")],context=context,source_platform="ctrip",captured_at=datetime.now(timezone.utc))
    result=merge_observations([{"id":"o","data":{"hotel_name":"山城酒店"},"asset_sequence":0,"slice_sequence":0,"card_order":0,"global_order":0,"overlap_related":False,"completeness":"complete"}])
    candidate=lists.save_merge_result(batch,result)[0]
    with database.transaction() as connection:
        connection.execute("INSERT INTO hotel_properties(id,city,canonical_name,resolution_status,created_at,updated_at) VALUES('property','重庆','山城酒店','resolved','now','now')")
    resolved=HotelShortlistRepository(database).append_resolution(candidate,"property")
    with database.connect() as connection:
        rows=connection.execute("SELECT version,property_id,resolution_status FROM hotel_list_candidates ORDER BY version").fetchall()
    assert [(r["version"],r["property_id"],r["resolution_status"]) for r in rows] == [(1,None,"unresolved"),(2,"property","resolved")]
