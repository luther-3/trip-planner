from datetime import datetime, timezone
import json

import pytest

from app.models.hotels import HotelArtifactKind
from app.services.hotel_detail_service import HotelDetailError
from test_hotel_detail_links import setup_detail


def test_specific_room_evidence_is_required_and_list_price_never_enters_snapshot(tmp_path) -> None:
    database,imports,service,shortlist,candidate=setup_detail(tmp_path)
    source="酒店1 豪华大床房 可订 600元 每间每晚 税费未知"
    created=service.create_text(shortlist,candidate,source,source_platform="ctrip",captured_at=datetime.now(timezone.utc))
    def span(text):
        start=source.index(text); return {"start":start,"end":start+len(text),"exact_text":text}
    draft={"hotel_name":"酒店1","displayed_price_minor":60000,"price_scope":"per_room_per_night","tax_status":"unknown","availability":"available","room_name":"豪华大床房","source_offer_ref":None,"evidence_spans":{"hotel_name":span("酒店1"),"displayed_price_minor":span("600元"),"price_scope":span("每间每晚"),"tax_status":span("税费未知"),"availability":span("可订"),"room_name":span("豪华大床房")}}
    artifact=imports.append_artifact(created.import_id,kind=HotelArtifactKind.EXTRACTION_JSON,content_text=json.dumps({"offers":[draft]},ensure_ascii=False),provider="fake",model_id="fake",prompt_version="v1",source_hash="hash")
    offer={"draft_index":0,"include":True,"hotel_name":"酒店1","displayed_price_minor":60000,"price_scope":"per_room_per_night","tax_status":"unknown","availability":"available","source_offer_ref":None}
    with pytest.raises(HotelDetailError) as caught: service.confirm(created.import_id,expected_artifact_id=artifact,offers=[offer],idempotency_key_hash="one")
    assert caught.value.code=="hotel_detail_incomplete"
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM hotel_offer_snapshots WHERE import_id=?",(created.import_id,)).fetchone()[0]==0
        assert connection.execute("SELECT COUNT(*) FROM hotel_import_confirmations WHERE import_id=?",(created.import_id,)).fetchone()[0]==0
    offer["room_name"]="豪华大床房"
    result=service.confirm(created.import_id,expected_artifact_id=artifact,offers=[offer],idempotency_key_hash="two")
    assert len(result.snapshot_ids)==1
    with database.connect() as connection:
        snapshot=connection.execute("SELECT displayed_price_minor,room_name FROM hotel_offer_snapshots WHERE id=?",(result.snapshot_ids[0],)).fetchone()
    assert (snapshot["displayed_price_minor"],snapshot["room_name"])==(60000,"豪华大床房")


def test_conflicting_optional_source_mapping_is_atomic(tmp_path) -> None:
    database,imports,service,shortlist,candidate=setup_detail(tmp_path)
    source="酒店1 豪华大床房 可订 600元 每间每晚 税费未知";created=service.create_text(shortlist,candidate,source,source_platform="ctrip",captured_at=datetime.now(timezone.utc))
    with database.transaction() as connection:
        connection.execute("INSERT INTO hotel_properties(id,city,canonical_name,resolution_status,created_at,updated_at) VALUES('other','重庆','其他酒店','resolved','now','now')")
        connection.execute("INSERT INTO hotel_property_source_ids(id,provider,source_property_id,property_id,created_at) VALUES('bad-map','ctrip','conflict','other','now')")
    def span(text): start=source.index(text);return {"start":start,"end":start+len(text),"exact_text":text}
    draft={"hotel_name":"酒店1","displayed_price_minor":60000,"price_scope":"per_room_per_night","tax_status":"unknown","availability":"available","room_name":"豪华大床房","source_offer_ref":"conflict","evidence_spans":{k:span(v) for k,v in {"hotel_name":"酒店1","displayed_price_minor":"600元","price_scope":"每间每晚","tax_status":"税费未知","availability":"可订","room_name":"豪华大床房"}.items()}}
    artifact=imports.append_artifact(created.import_id,kind=HotelArtifactKind.EXTRACTION_JSON,content_text=json.dumps({"offers":[draft]},ensure_ascii=False),provider="fake",model_id="fake",prompt_version="v1",source_hash="hash")
    offer={"draft_index":0,"include":True,"hotel_name":"酒店1","displayed_price_minor":60000,"price_scope":"per_room_per_night","tax_status":"unknown","availability":"available","room_name":"豪华大床房","source_offer_ref":"conflict"}
    with pytest.raises(Exception): service.confirm(created.import_id,expected_artifact_id=artifact,offers=[offer],idempotency_key_hash="conflict")
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM hotel_offer_snapshots WHERE import_id=?",(created.import_id,)).fetchone()[0]==0
        assert connection.execute("SELECT COUNT(*) FROM hotel_import_confirmations WHERE import_id=?",(created.import_id,)).fetchone()[0]==0
