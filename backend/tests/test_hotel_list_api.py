from datetime import date, datetime, timezone
from io import BytesIO
import json

from fastapi.testclient import TestClient
from PIL import Image

from app.api.main import create_app
from app.config import Settings
from app.models.hotel_lists import HotelListQueryContext
from app.models.hotels import HotelSearchContext, TransportPreference

ORIGIN={"Origin":"http://testserver"}


def png():
    stream=BytesIO(); Image.new("RGB",(100,200),"white").save(stream,format="PNG"); return stream.getvalue()


def settings(tmp_path, **overrides):
    values = dict(_env_file=None,app_env="test",app_access_password="secret",app_data_dir=tmp_path,hotel_enabled=True,hotel_list_enabled=False,job_worker_enabled=False,amap_api_key="fake")
    values.update(overrides)
    return Settings(**values)


def seed(client):
    context=HotelSearchContext(check_in_date=date(2026,9,1),check_out_date=date(2026,9,3),adults=2,children=0,rooms=1,currency="CNY",max_total_price_minor=200000,transportation=TransportPreference.PUBLIC_TRANSIT,center_preference=True)
    with client.app.state.database.transaction() as connection:
        connection.execute("INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) VALUES('trip',NULL,'now','now',1,'重庆','2026-09-01','2026-09-03','{}')")
        connection.execute("INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) VALUES('version','trip',1,1,'hash','重庆','2026-09-01','2026-09-03','{}','now')")
        connection.execute("UPDATE trips SET current_version_id='version' WHERE id='trip'")
        connection.execute("INSERT INTO hotel_search_sessions(id,trip_id,trip_version_id,trip_version_no,plan_hash,status,transportation,context_json,context_hash,config_snapshot,idempotency_key_hash,request_hash,created_at,updated_at) VALUES('session','trip','version',1,'hash','ready','public_transit',?,'ctx','{}','idem','req','now','now')",(context.model_dump_json(),))
    return HotelListQueryContext(**context.model_dump(exclude={"center_preference","departure"}),accepted_area_ids=[],sort_label="智能排序",filter_claims={})


def login(client): assert client.post("/api/auth/login",json={"password":"secret"},headers=ORIGIN).status_code==200


def test_oversized_list_image_returns_readable_413_without_persisting_upload(tmp_path) -> None:
    with TestClient(create_app(settings(tmp_path, hotel_image_max_bytes=1024))) as client:
        context = seed(client)
        login(client)
        client.app.state.settings.hotel_list_enabled = True
        response = client.post(
            "/api/hotel-sessions/session/list-batches/images",
            data={
                "query_context_json": context.model_dump_json(),
                "source_platform": "ctrip",
                "captured_at": datetime.now(timezone.utc).isoformat(),
            },
            files=[("files", ("large.png", b"x" * 1025, "image/png"))],
            headers=ORIGIN,
        )

        assert response.status_code == 413
        assert response.json()["detail"] == {
            "error_code": "image_too_large",
            "message": "单张图片超过大小限制",
        }
        with client.app.state.database.connect() as connection:
            assert connection.execute("SELECT COUNT(*) FROM hotel_list_batches").fetchone()[0] == 0


def test_list_api_auth_feature_same_origin_upload_refresh_and_private_asset(tmp_path) -> None:
    with TestClient(create_app(settings(tmp_path))) as client:
        context=seed(client)
        payload={"query_context_json":context.model_dump_json(),"source_platform":"ctrip","captured_at":datetime.now(timezone.utc).isoformat()}
        files=[("files",("list.png",png(),"image/png"))]
        assert client.post("/api/hotel-sessions/session/list-batches/images",data=payload,files=files,headers=ORIGIN).status_code==401
        login(client)
        assert client.post("/api/hotel-sessions/session/list-batches/images",data=payload,files=files,headers=ORIGIN).status_code==503
        client.app.state.settings.hotel_list_enabled=True
        assert client.post("/api/hotel-sessions/session/list-batches/images",data=payload,files=files).status_code==403
        created=client.post("/api/hotel-sessions/session/list-batches/images",data=payload,files=files,headers=ORIGIN)
        assert created.status_code==202
        batch=created.json()["batch_id"]
        detail=client.get(f"/api/hotel-list-batches/{batch}")
        assert detail.status_code==200 and detail.json()["asset_count"]==1
        with client.app.state.database.connect() as connection: asset=connection.execute("SELECT id FROM hotel_list_assets WHERE batch_id=?",(batch,)).fetchone()[0]
        downloaded=client.get(f"/api/hotel-list-batches/{batch}/assets/{asset}")
        assert downloaded.status_code==200 and downloaded.headers["cache-control"]=="private, no-store"
        assert str(tmp_path) not in downloaded.text


def test_slice_image_is_authenticated_batch_bound_and_private_png(tmp_path) -> None:
    with TestClient(create_app(settings(tmp_path))) as client:
        context = seed(client)
        client.app.state.settings.hotel_list_enabled = True
        payload = {"query_context_json": context.model_dump_json(), "source_platform": "ctrip", "captured_at": datetime.now(timezone.utc).isoformat()}
        unauthenticated = client.get("/api/hotel-list-batches/missing/slices/missing/image")
        assert unauthenticated.status_code == 401
        login(client)
        created = client.post(
            "/api/hotel-sessions/session/list-batches/images",
            data=payload,
            files=[("files", ("list.png", png(), "image/png"))],
            headers=ORIGIN,
        )
        batch = created.json()["batch_id"]
        with client.app.state.database.connect() as connection:
            slice_id = connection.execute("SELECT id FROM hotel_list_slices WHERE batch_id=?", (batch,)).fetchone()[0]
        image = client.get(f"/api/hotel-list-batches/{batch}/slices/{slice_id}/image")
        assert image.status_code == 200
        assert image.headers["content-type"] == "image/png"
        assert image.headers["cache-control"] == "private, no-store"
        assert image.content.startswith(b"\x89PNG\r\n\x1a\n")
        mismatch = client.get(f"/api/hotel-list-batches/not-this-batch/slices/{slice_id}/image")
        assert mismatch.status_code == 404
        assert str(tmp_path) not in mismatch.text


def test_batch_detail_projects_slice_location_and_deduplicated_names_without_mutating_details(tmp_path) -> None:
    with TestClient(create_app(settings(tmp_path))) as client:
        context = seed(client); login(client); client.app.state.settings.hotel_list_enabled = True
        batch = client.post(
            "/api/hotel-sessions/session/list-batches/images",
            data={"query_context_json": context.model_dump_json(), "source_platform": "ctrip", "captured_at": datetime.now(timezone.utc).isoformat()},
            files=[("files", ("list.png", png(), "image/png"))], headers=ORIGIN,
        ).json()["batch_id"]
        with client.app.state.database.transaction() as connection:
            slice_id = connection.execute("SELECT id FROM hotel_list_slices WHERE batch_id=?", (batch,)).fetchone()[0]
            artifact_id = "artifact-for-detail"
            connection.execute(
                "INSERT INTO hotel_list_artifacts(id,batch_id,slice_id,kind,version,content_text,provider,model_id,prompt_version,source_hash,created_at) VALUES(?,?,?,'card_extraction_json',1,'{}','test','test','test','hash','now')",
                (artifact_id, batch, slice_id),
            )
            for index, name in enumerate(("重庆饭店", "重庆饭店", "山城酒店")):
                connection.execute(
                    "INSERT INTO hotel_list_card_observations(id,batch_id,slice_id,artifact_id,card_order,data_json,evidence_json,completeness,observation_hash,created_at) VALUES(?,?,?,?,?,?,?,'bottom_cut',?,'now')",
                    (f"observation-{index}", batch, slice_id, artifact_id, index, json.dumps({"hotel_name": name}), "{}", f"hash-{index}"),
                )
            connection.execute(
                "INSERT INTO hotel_list_issues(id,batch_id,issue_kind,target_kind,target_id,details_json,status,created_at,updated_at) VALUES('detail-issue',?,'truncated_card','slice',?,'{\"completeness\":\"bottom_cut\"}','open','now','now')",
                (batch, slice_id),
            )
        detail = client.get(f"/api/hotel-list-batches/{batch}").json()
        issue = next(item for item in detail["issues"] if item["id"] == "detail-issue")
        assert json.loads(issue["details_json"]) == {"completeness": "bottom_cut"}
        assert issue["target_kind"] == "slice" and issue["target_id"] == slice_id
        assert issue["source_slice"]["slice_id"] == slice_id
        assert issue["source_slice"]["asset_sequence"] == 0
        assert issue["source_slice"]["slice_sequence"] == 0
        assert issue["source_slice"]["pixel_width"] == 100
        assert issue["source_slice"]["candidate_names"] == ["重庆饭店", "山城酒店"]


def test_partial_ack_is_persisted_and_enqueues_shared_shortlist_job(tmp_path) -> None:
    with TestClient(create_app(settings(tmp_path))) as client:
        context=seed(client); login(client); client.app.state.settings.hotel_list_enabled=True
        created=client.post("/api/hotel-sessions/session/list-batches/images",data={"query_context_json":context.model_dump_json(),"source_platform":"ctrip","captured_at":datetime.now(timezone.utc).isoformat()},files=[("files",("list.png",png(),"image/png"))],headers=ORIGIN).json()
        batch=created["batch_id"]
        with client.app.state.database.transaction() as connection:
            connection.execute("UPDATE hotel_list_batches SET status='partial' WHERE id=?",(batch,))
            connection.execute("UPDATE jobs SET status='succeeded' WHERE target_id=? AND job_type='hotel_list_process'",(batch,))
            for index in range(5):
                connection.execute("INSERT INTO hotel_list_candidates(id,batch_id,logical_key,version,data_json,source_observation_ids_json,merge_reason_codes_json,resolution_status,status,created_at) VALUES(?,?,?,1,?,'[]','[]','unresolved','usable','now')",(f"c{index}",batch,f"k{index}",json.dumps({"hotel_name":f"酒店{index}"})))
        digest=client.get(f"/api/hotel-list-batches/{batch}").json()["coverage_digest"]
        response=client.post(f"/api/hotel-list-batches/{batch}/accept-partial",json={"expected_digest":digest},headers=ORIGIN)
        assert response.status_code==200
        repeat=client.post(f"/api/hotel-list-batches/{batch}/accept-partial",json={"expected_digest":digest},headers=ORIGIN)
        assert repeat.status_code==200 and repeat.json()["created"] is False
        with client.app.state.database.connect() as connection:
            assert connection.execute("SELECT COUNT(*) FROM jobs WHERE target_id=? AND job_type='hotel_list_shortlist'",(batch,)).fetchone()[0]==1


def test_partial_ack_rejects_stale_issue_digest_and_fewer_than_five(tmp_path) -> None:
    with TestClient(create_app(settings(tmp_path))) as client:
        context=seed(client);login(client);client.app.state.settings.hotel_list_enabled=True
        batch=client.post("/api/hotel-sessions/session/list-batches/images",data={"query_context_json":context.model_dump_json(),"source_platform":"ctrip","captured_at":datetime.now(timezone.utc).isoformat()},files=[("files",("list.png",png(),"image/png"))],headers=ORIGIN).json()["batch_id"]
        with client.app.state.database.transaction() as connection:
            connection.execute("UPDATE hotel_list_batches SET status='partial' WHERE id=?",(batch,))
            connection.execute("UPDATE jobs SET status='succeeded' WHERE target_id=?",(batch,))
        digest=client.get(f"/api/hotel-list-batches/{batch}").json()["coverage_digest"]
        assert client.post(f"/api/hotel-list-batches/{batch}/accept-partial",json={"expected_digest":digest},headers=ORIGIN).status_code==409
        with client.app.state.database.transaction() as connection:
            for index in range(5): connection.execute("INSERT INTO hotel_list_candidates(id,batch_id,logical_key,version,data_json,source_observation_ids_json,merge_reason_codes_json,resolution_status,status,created_at) VALUES(?,?,?,1,?,'[]','[]','unresolved','usable','now')",(f"x{index}",batch,f"xk{index}",json.dumps({"hotel_name":f"酒店{index}"})))
        current=client.get(f"/api/hotel-list-batches/{batch}").json()["coverage_digest"]
        with client.app.state.hotel_list_repository.database.transaction() as connection:
            connection.execute("INSERT INTO hotel_list_issues(id,batch_id,issue_kind,target_kind,target_id,details_json,status,created_at,updated_at) VALUES('new-issue',?,'low_quality','batch',?,'{}','open','now','now')",(batch,batch))
        assert client.post(f"/api/hotel-list-batches/{batch}/accept-partial",json={"expected_digest":current},headers=ORIGIN).status_code==409


def test_retry_reuses_key_rejects_other_key_and_reprocesses_saved_slice(tmp_path) -> None:
    with TestClient(create_app(settings(tmp_path))) as client:
        context=seed(client); login(client); client.app.state.settings.hotel_list_enabled=True
        batch=client.post(
            "/api/hotel-sessions/session/list-batches/images",
            data={"query_context_json":context.model_dump_json(),"source_platform":"ctrip","captured_at":datetime.now(timezone.utc).isoformat()},
            files=[("files",("list.png",png(),"image/png"))], headers=ORIGIN,
        ).json()["batch_id"]
        with client.app.state.database.transaction() as connection:
            slice_id=connection.execute("SELECT id FROM hotel_list_slices WHERE batch_id=?",(batch,)).fetchone()[0]
            connection.execute("UPDATE jobs SET status='succeeded' WHERE target_id=?",(batch,))
        client.app.state.hotel_list_repository.save_processing_failure(batch,"slice",slice_id,"ocr_timeout")
        client.app.state.hotel_list_repository.finish_processing(batch)
        missing=client.post(f"/api/hotel-list-batches/{batch}/retry",headers=ORIGIN)
        assert missing.status_code==400
        first=client.post(f"/api/hotel-list-batches/{batch}/retry",headers={**ORIGIN,"Idempotency-Key":"retry-key-1"})
        assert first.status_code==202 and first.json()["reused"] is False
        repeat=client.post(f"/api/hotel-list-batches/{batch}/retry",headers={**ORIGIN,"Idempotency-Key":"retry-key-1"})
        assert repeat.status_code==202 and repeat.json()["reused"] is True
        conflict=client.post(f"/api/hotel-list-batches/{batch}/retry",headers={**ORIGIN,"Idempotency-Key":"retry-key-2"})
        assert conflict.status_code==409 and conflict.json()["detail"]["error_code"]=="idempotency_conflict"


def test_resolve_issue_api_returns_batch_transition_and_shortlist_job(tmp_path) -> None:
    with TestClient(create_app(settings(tmp_path))) as client:
        context = seed(client); login(client); client.app.state.settings.hotel_list_enabled = True
        batch = client.post(
            "/api/hotel-sessions/session/list-batches/images",
            data={"query_context_json": context.model_dump_json(), "source_platform": "ctrip", "captured_at": datetime.now(timezone.utc).isoformat()},
            files=[("files", ("list.png", png(), "image/png"))], headers=ORIGIN,
        ).json()["batch_id"]
        with client.app.state.database.transaction() as connection:
            connection.execute("UPDATE hotel_list_batches SET status='review_required' WHERE id=?", (batch,))
            connection.execute(
                "INSERT INTO hotel_list_candidates(id,batch_id,logical_key,version,data_json,source_observation_ids_json,merge_reason_codes_json,resolution_status,status,created_at) VALUES('candidate',?,?,1,?,'[]','[]','unresolved','usable','now')",
                (batch, "key-candidate", json.dumps({"hotel_name": "山城酒店"})),
            )
            connection.execute(
                "INSERT INTO hotel_list_issues(id,batch_id,issue_kind,target_kind,target_id,details_json,status,created_at,updated_at) VALUES('issue',?,'truncated_card','batch',?,'{}','open','now','now')",
                (batch, batch),
            )
        response = client.post("/api/hotel-list-issues/issue/resolve", json={"resolution": {}, "dismissed": False}, headers=ORIGIN)
        assert response.status_code == 200
        payload = response.json()
        assert payload["issue_status"] == "resolved"
        assert payload["batch_status"] == "processing"
        assert payload["open_issue_count"] == 0
        assert payload["shortlist_job_created"] is True
        assert payload["shortlist_job_id"]


def test_property_issue_can_be_excluded_when_no_match_is_available(tmp_path) -> None:
    with TestClient(create_app(settings(tmp_path))) as client:
        context = seed(client); login(client); client.app.state.settings.hotel_list_enabled = True
        batch = client.post(
            "/api/hotel-sessions/session/list-batches/images",
            data={"query_context_json": context.model_dump_json(), "source_platform": "ctrip", "captured_at": datetime.now(timezone.utc).isoformat()},
            files=[("files", ("list.png", png(), "image/png"))], headers=ORIGIN,
        ).json()["batch_id"]
        with client.app.state.database.transaction() as connection:
            connection.execute("UPDATE hotel_list_batches SET status='review_required' WHERE id=?", (batch,))
            connection.execute(
                "INSERT INTO hotel_list_candidates(id,batch_id,logical_key,version,data_json,source_observation_ids_json,merge_reason_codes_json,resolution_status,status,created_at) VALUES('candidate',?,?,1,?,'[]','[]','unresolved','usable','now')",
                (batch, "key-candidate", json.dumps({"hotel_name": "无法确认酒店"})),
            )
            connection.execute(
                "INSERT INTO hotel_list_issues(id,batch_id,issue_kind,target_kind,target_id,details_json,status,created_at,updated_at) VALUES('property-issue',?,'property_match','candidate','candidate','{\"property_options\":[]}','open','now','now')",
                (batch,),
            )
        response = client.post("/api/hotel-list-issues/property-issue/resolve", json={"resolution": {}, "dismissed": True}, headers=ORIGIN)
        assert response.status_code == 200
        payload = response.json()
        assert payload["issue_status"] == "dismissed"
        assert payload["candidate_version_id"]
        assert payload["batch_status"] == "failed"
        with client.app.state.database.connect() as connection:
            row = connection.execute(
                "SELECT version,resolution_status,status,property_id FROM hotel_list_candidates WHERE batch_id=? AND logical_key=? ORDER BY version DESC LIMIT 1",
                (batch, "key-candidate"),
            ).fetchone()
            assert tuple(row) == (2, "rejected", "excluded", None)
        conflict = client.post(
            "/api/hotel-list-issues/property-issue/resolve",
            json={"resolution": {}, "dismissed": True, "property_id": "property"}, headers=ORIGIN,
        )
        assert conflict.status_code == 409
