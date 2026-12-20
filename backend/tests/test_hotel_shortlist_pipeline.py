import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from app.db import DatabaseError
from app.models.hotels import TransportPreference
from app.models.hotel_lists import HotelShortlistReason, HotelShortlistSlot
from app.models.jobs import JobStatus, JobTargetKind, JobType
from app.api.main import create_app
from app.config import Settings
from app.repositories.hotel_shortlist_repository import ThinShortlistConflictError
from app.repositories.hotel_shortlist_repository import HotelShortlistRepository
from app.repositories.hotel_property_repository import HotelPropertyRepository
from app.repositories.job_repository import Job
from app.repositories.hotel_list_repository import HotelListError
from app.repositories.job_repository import JobRepository
from app.services.hotel_list_merge import merge_observations
from app.services.hotel_list_shortlist import HotelListShortlistPipeline, PrescreenCandidate, ShortlistEntry, build_shortlist
from app.adapters.hotel.amap import HotelAmapError, HotelAmapProvider, HotelListAmapPrescreenProvider, HotelPOI, HotelRouteFact
from app.services import amap_service as amap_service_module
from app.services.amap_service import AmapService
from app.storage.image_storage import ImageUpload
from test_hotel_list_storage import png, setup


def _candidate_batch(database, lists, context, names):
    batch = lists.create_images(
        "session", [ImageUpload(png(), "image/png")], context=context,
        source_platform="ctrip", captured_at=datetime.now(timezone.utc),
    )
    candidate_ids = []
    for index, name in enumerate(names):
        result = merge_observations([{
            "id": f"observation-{index}",
            "data": {"hotel_name": name, "first_seen_order": index},
            "asset_sequence": 0, "slice_sequence": 0, "card_order": index,
            "global_order": index, "overlap_related": False,
            "completeness": "complete",
        }])
        candidate_ids.extend(lists.save_merge_result(batch, result))
    with database.transaction() as connection:
        connection.execute("UPDATE hotel_list_batches SET status='processing' WHERE id=?", (batch,))
    return batch, candidate_ids


def test_shortlist_version_persists_five_slots_and_is_reproducible(tmp_path) -> None:
    database,_storage,lists,context=setup(tmp_path)
    batch=lists.create_images("session",[ImageUpload(png(),"image/png")],context=context,source_platform="ctrip",captured_at=datetime.now(timezone.utc))
    ids=[]
    for index in range(1,6):
        result=merge_observations([{"id":f"o{index}","data":{"hotel_name":f"酒店{index}","first_seen_order":index},"asset_sequence":0,"slice_sequence":0,"card_order":index,"global_order":index,"overlap_related":False,"completeness":"complete"}])
        cid=lists.save_merge_result(batch,result)[0]
        with database.transaction() as connection:
            connection.execute("INSERT INTO hotel_properties(id,city,canonical_name,resolution_status,created_at,updated_at) VALUES(?, '重庆', ?, 'resolved','now','now')",(f"p{index}",f"酒店{index}"))
        ids.append(HotelShortlistRepository(database).append_resolution(cid,f"p{index}"))
    candidates=[PrescreenCandidate(ids[i-1],f"p{i}",TransportPreference.PUBLIC_TRANSIT,i*100,i*100,i,500,i,10000+i*100,"a",False) for i in range(1,6)]
    first=build_shortlist(candidates); second=build_shortlist(list(reversed(candidates)))
    assert first==second and len(first)==5
    repo=HotelShortlistRepository(database)
    shortlist=repo.create_version(batch,first,kind="auto_draft",partial_acknowledged=True,config={"price_ratio":0.15})
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM hotel_shortlist_entries WHERE shortlist_version_id=?",(shortlist,)).fetchone()[0]==5


@__import__('pytest').mark.asyncio
async def test_pipeline_uses_fake_provider_facts_and_delays_ambiguous_property(tmp_path) -> None:
    database,_storage,lists,context=setup(tmp_path)
    batch=lists.create_images("session",[ImageUpload(png(),"image/png")],context=context,source_platform="ctrip",captured_at=datetime.now(timezone.utc))
    candidate_ids=[]
    for index,name in enumerate(("唯一酒店","歧义酒店")):
        result=merge_observations([{"id":f"o{index}","data":{"hotel_name":name,"first_seen_order":index},"asset_sequence":0,"slice_sequence":0,"card_order":index,"global_order":index,"overlap_related":False,"completeness":"complete"}])
        candidate_ids.extend(lists.save_merge_result(batch,result))
    with database.transaction() as connection:
        connection.execute("INSERT INTO hotel_properties(id,city,canonical_name,resolution_status,created_at,updated_at) VALUES('property','重庆','唯一酒店','resolved','now','now')")
    class FakeProvider:
        async def resolve(self,name,_context): return ["property"] if name=="唯一酒店" else ["p-a","p-b"]
        async def prescreen(self,property_id,_context): return {"total_commute_seconds":100,"worst_day_seconds":100,"transfer_count":0,"metro_walk_meters":1000,"route_complete":True,"source_refs":["fake"]}
    shortlist=await HotelListShortlistPipeline(lists,HotelShortlistRepository(database),FakeProvider(),max_external_calls=10).build(batch,partial_acknowledged=True)
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM hotel_shortlist_entries WHERE shortlist_version_id=?",(shortlist,)).fetchone()[0]==1
        assert connection.execute("SELECT COUNT(*) FROM hotel_list_issues WHERE issue_kind='property_match'").fetchone()[0]==1


@pytest.mark.asyncio
async def test_thin_pipeline_deduplicates_same_property_before_create_version(tmp_path) -> None:
    database, _storage, lists, context = setup(tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE hotel_search_sessions SET config_snapshot=? WHERE id='session'",
            ('{"thin_flow_compat":true}',),
        )
        connection.execute(
            "INSERT INTO hotel_properties(id,city,canonical_name,resolution_status,created_at,updated_at) "
            "VALUES('shared-property','重庆','同物业酒店','resolved','now','now')"
        )
    batch, _candidate_ids = _candidate_batch(database, lists, context, ["同物业酒店甲", "同物业酒店乙"])
    digest = lists.thin_names(batch)[1]
    lists.confirm_thin_names(batch, expected_digest=digest)

    class Provider:
        def __init__(self):
            self.resolve_calls = []
            self.prescreen_calls = []

        async def resolve(self, _name, _context):
            self.resolve_calls.append(_name)
            return ["shared-property"]

        async def prescreen(self, _property_id, _context):
            self.prescreen_calls.append(_property_id)
            return {
                "total_commute_seconds": 100,
                "worst_day_seconds": 100,
                "transfer_count": 0,
                "metro_walk_meters": 500,
                "route_complete": True,
                "source_refs": ["fake"],
            }

    provider = Provider()
    shortlist_id = await HotelListShortlistPipeline(
        lists, HotelShortlistRepository(database), provider, max_external_calls=20,
    ).build_thin(batch)
    assert len(provider.resolve_calls) == 2
    assert provider.prescreen_calls == ["shared-property"]
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM hotel_shortlist_versions WHERE batch_id=?", (batch,)).fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM hotel_shortlist_entries WHERE shortlist_version_id=?", (shortlist_id,)).fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM hotel_list_route_metrics WHERE batch_id=?", (batch,)).fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(DISTINCT property_id) FROM hotel_shortlist_entries WHERE shortlist_version_id=?", (shortlist_id,)).fetchone()[0] == 1


def test_create_thin_version_keeps_database_property_uniqueness_constraint(tmp_path) -> None:
    database, _storage, lists, context = setup(tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE hotel_search_sessions SET config_snapshot=? WHERE id='session'",
            ('{"thin_flow_compat":true}',),
        )
        connection.execute(
            "INSERT INTO hotel_properties(id,city,canonical_name,resolution_status,created_at,updated_at) "
            "VALUES('shared-property','重庆','同物业酒店','resolved','now','now')"
        )
    batch, candidate_ids = _candidate_batch(database, lists, context, ["同物业酒店甲", "同物业酒店乙"])
    repository = HotelShortlistRepository(database)
    resolved_ids = [repository.append_resolution(candidate_id, "shared-property") for candidate_id in candidate_ids]
    digest = lists.thin_names(batch)[1]
    lists.confirm_thin_names(batch, expected_digest=digest)
    with database.connect() as connection:
        job_id = connection.execute(
            "SELECT id FROM jobs WHERE target_id=? AND job_type='hotel_list_shortlist'", (batch,)
        ).fetchone()[0]
        trip_version_id = connection.execute(
            "SELECT trip_version_id FROM hotel_search_sessions WHERE id='session'"
        ).fetchone()[0]
    duplicate_entries = (
        ShortlistEntry(resolved_ids[0], "shared-property", HotelShortlistSlot.CORE_1, HotelShortlistReason.COMMUTE_CORE, {}),
        ShortlistEntry(resolved_ids[1], "shared-property", HotelShortlistSlot.CORE_2, HotelShortlistReason.COMMUTE_CORE, {}),
    )
    with pytest.raises(DatabaseError, match="database transaction failed"):
        repository.create_thin_version(
            batch, duplicate_entries, expected_digest=digest, expected_job_id=job_id,
            expected_trip_version_id=trip_version_id, config={"thin_flow": True},
        )
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM hotel_shortlist_versions WHERE batch_id=?", (batch,)).fetchone()[0] == 0


@pytest.mark.asyncio
async def test_thin_pipeline_limits_mixed_recall_to_three_unique_properties(tmp_path) -> None:
    database, _storage, lists, context = setup(tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE hotel_search_sessions SET config_snapshot=? WHERE id='session'",
            ('{"thin_flow_compat":true}',),
        )
        connection.executemany(
            "INSERT INTO hotel_properties(id,city,canonical_name,resolution_status,created_at,updated_at) VALUES(?, '重庆', ?, 'resolved','now','now')",
            [(f"property-{index}", f"物业{index}") for index in range(1, 4)],
        )
    names = ["物业一别名", "物业二", "物业一", "物业三", "物业二别名"]
    batch, _ = _candidate_batch(database, lists, context, names)
    digest = lists.thin_names(batch)[1]
    lists.confirm_thin_names(batch, expected_digest=digest)
    mapping = {
        "物业一别名": "property-1", "物业一": "property-1",
        "物业二": "property-2", "物业二别名": "property-2",
        "物业三": "property-3",
    }

    class Provider:
        def __init__(self):
            self.resolve_calls = []
            self.prescreen_calls = []

        async def resolve(self, name, _context):
            self.resolve_calls.append(name)
            return [mapping[name]]

        async def prescreen(self, property_id, _context):
            self.prescreen_calls.append(property_id)
            return {
                "total_commute_seconds": 100,
                "worst_day_seconds": 100,
                "transfer_count": 0,
                "metro_walk_meters": 500,
                "route_complete": True,
                "source_refs": ["fake"],
            }

    provider = Provider()
    shortlist_id = await HotelListShortlistPipeline(
        lists, HotelShortlistRepository(database), provider, max_external_calls=30,
    ).build_thin(batch)
    assert len(provider.resolve_calls) == 5
    assert provider.prescreen_calls == ["property-1", "property-2", "property-3"]
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM hotel_list_route_metrics WHERE batch_id=?", (batch,)).fetchone()[0] == 3
        assert connection.execute("SELECT COUNT(*) FROM hotel_shortlist_entries WHERE shortlist_version_id=?", (shortlist_id,)).fetchone()[0] == 3
        assert connection.execute("SELECT COUNT(DISTINCT property_id) FROM hotel_shortlist_entries WHERE shortlist_version_id=?", (shortlist_id,)).fetchone()[0] == 3


@pytest.mark.asyncio
async def test_thin_property_dedupe_uses_recall_order_even_if_provider_input_is_reversed(tmp_path, monkeypatch) -> None:
    database, _storage, lists, context = setup(tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE hotel_search_sessions SET config_snapshot=? WHERE id='session'",
            ('{"thin_flow_compat":true}',),
        )
        connection.execute(
            "INSERT INTO hotel_properties(id,city,canonical_name,resolution_status,created_at,updated_at) VALUES('shared-property','重庆','同物业酒店','resolved','now','now')"
        )
    batch, _ = _candidate_batch(database, lists, context, ["先出现的别名", "后出现的别名"])
    digest = lists.thin_names(batch)[1]
    lists.confirm_thin_names(batch, expected_digest=digest)
    shortlist_repo = HotelShortlistRepository(database)
    rows = shortlist_repo.latest_candidates(batch)
    monkeypatch.setattr(shortlist_repo, "latest_candidates", lambda _batch_id: list(reversed(rows)))

    class Provider:
        async def resolve(self, _name, _context):
            return ["shared-property"]

        async def prescreen(self, _property_id, _context):
            return {
                "total_commute_seconds": 100,
                "worst_day_seconds": 100,
                "transfer_count": 0,
                "metro_walk_meters": 500,
                "route_complete": True,
                "source_refs": ["fake"],
            }

    shortlist_id = await HotelListShortlistPipeline(
        lists, shortlist_repo, Provider(), max_external_calls=20,
    ).build_thin(batch)
    detail = shortlist_repo.version_detail(shortlist_id)
    assert [entry["candidate_summary"]["hotel_name"] for entry in detail["entries"]] == ["先出现的别名"]


@pytest.mark.asyncio
async def test_thin_property_dedupe_does_not_retry_alias_after_empty_prescreen(tmp_path) -> None:
    database, _storage, lists, context = setup(tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE hotel_search_sessions SET config_snapshot=? WHERE id='session'",
            ('{"thin_flow_compat":true}',),
        )
        connection.execute(
            "INSERT INTO hotel_properties(id,city,canonical_name,resolution_status,created_at,updated_at) VALUES('shared-property','重庆','同物业酒店','resolved','now','now')"
        )
    batch, _ = _candidate_batch(database, lists, context, ["同物业酒店甲", "同物业酒店乙"])
    digest = lists.thin_names(batch)[1]
    lists.confirm_thin_names(batch, expected_digest=digest)

    class Provider:
        def __init__(self):
            self.prescreen_calls = 0

        async def resolve(self, _name, _context):
            return ["shared-property"]

        async def prescreen(self, _property_id, _context):
            self.prescreen_calls += 1
            return None

    provider = Provider()
    result = await HotelListShortlistPipeline(
        lists, HotelShortlistRepository(database), provider, max_external_calls=20,
    ).build_thin(batch)
    assert result is None
    assert provider.prescreen_calls == 1
    with database.connect() as connection:
        row = connection.execute("SELECT status,failure_code FROM hotel_list_batches WHERE id=?", (batch,)).fetchone()
        assert tuple(row) == ("failed", "hotel_shortlist_no_eligible_candidates")


def test_legacy_build_shortlist_keeps_candidate_level_selection_behavior() -> None:
    candidates = [
        PrescreenCandidate("candidate-a", "shared-property", TransportPreference.PUBLIC_TRANSIT, 100, 100, 0, 500, 0),
        PrescreenCandidate("candidate-b", "shared-property", TransportPreference.PUBLIC_TRANSIT, 200, 200, 0, 500, 1),
    ]
    entries = build_shortlist(candidates)
    assert [entry.candidate_id for entry in entries] == ["candidate-a", "candidate-b"]


@__import__('pytest').mark.asyncio
async def test_unresolved_properties_defer_without_empty_version_and_resolution_requeues_once(tmp_path) -> None:
    database, _storage, lists, context = setup(tmp_path)
    batch, candidate_ids = _candidate_batch(database, lists, context, [f"酒店{index}" for index in range(5)])
    with database.transaction() as connection:
        connection.executemany(
            "INSERT INTO hotel_properties(id,city,canonical_name,resolution_status,created_at,updated_at) VALUES(?, '重庆', ?, 'resolved','now','now')",
            [(f"p{index}", f"酒店{index}") for index in range(5)]
            + [(f"other{index}", f"其他{index}") for index in range(5)],
        )

    class AmbiguousProvider:
        async def resolve(self, name, _context):
            index = name[-1]
            return [f"p{index}", f"other{index}"]

        async def prescreen(self, _property_id, _context):
            raise AssertionError("ambiguous properties must not be prescreened")

    shortlist_repo = HotelShortlistRepository(database)
    result = await HotelListShortlistPipeline(lists, shortlist_repo, AmbiguousProvider()).build(
        batch, partial_acknowledged=False,
    )
    assert result == "review_required"
    with database.connect() as connection:
        assert connection.execute("SELECT status FROM hotel_list_batches WHERE id=?", (batch,)).fetchone()[0] == "review_required"
        assert connection.execute("SELECT COUNT(*) FROM hotel_shortlist_versions WHERE batch_id=?", (batch,)).fetchone()[0] == 0
        issues = connection.execute(
            "SELECT id,target_id FROM hotel_list_issues WHERE batch_id=? AND issue_kind='property_match' AND status='open' ORDER BY target_id",
            (batch,),
        ).fetchall()
    assert len(issues) == 5

    for issue in issues:
        lists.resolve_issue(issue["id"], {}, property_id=f"p{candidate_ids.index(issue['target_id'])}")

    with database.connect() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM jobs WHERE target_id=? AND job_type='hotel_list_shortlist'",
            (batch,),
        ).fetchone()[0] == 1
        assert connection.execute("SELECT status FROM hotel_list_batches WHERE id=?", (batch,)).fetchone()[0] == "processing"

    class PrescreenProvider:
        async def resolve(self, _name, _context):
            raise AssertionError("resolved candidates must not be resolved again")

        async def prescreen(self, property_id, _context):
            index = int(property_id[1:])
            return {
                "total_commute_seconds": 100 + index,
                "worst_day_seconds": 100 + index,
                "transfer_count": 0,
                "metro_walk_meters": 500,
                "route_complete": True,
                "source_refs": ["fake"],
            }

    shortlist_id = await HotelListShortlistPipeline(lists, shortlist_repo, PrescreenProvider()).build(
        batch, partial_acknowledged=False,
    )
    assert shortlist_id not in {"review_required", "failed"}
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM hotel_shortlist_entries WHERE shortlist_version_id=?", (shortlist_id,)).fetchone()[0] >= 1
        assert connection.execute("SELECT COUNT(*) FROM hotel_shortlist_versions WHERE batch_id=?", (batch,)).fetchone()[0] == 1
        assert connection.execute("SELECT status FROM hotel_list_batches WHERE id=?", (batch,)).fetchone()[0] == "shortlist_ready"


@__import__('pytest').mark.asyncio
async def test_excluded_property_candidate_is_not_researched_or_reissued(tmp_path) -> None:
    database, _storage, lists, context = setup(tmp_path)
    batch, candidate_ids = _candidate_batch(database, lists, context, ["无法确认酒店", "有效酒店"])
    with database.transaction() as connection:
        connection.execute("INSERT INTO hotel_properties(id,city,canonical_name,resolution_status,created_at,updated_at) VALUES('property-valid','重庆','有效酒店','resolved','now','now')")
    valid_id = HotelShortlistRepository(database).append_resolution(candidate_ids[1], "property-valid")
    lists.create_issue(batch, "property_match", "candidate", candidate_ids[0], {"match_count": 0, "property_options": []})
    issue_id = database.connect().execute("SELECT id FROM hotel_list_issues WHERE batch_id=? AND issue_kind='property_match'", (batch,)).fetchone()[0]
    result = lists.resolve_issue(issue_id, {}, dismissed=True)
    assert result["issue_status"] == "dismissed"
    assert result["batch_status"] == "processing"
    with database.connect() as connection:
        latest = connection.execute("SELECT resolution_status,status FROM hotel_list_candidates WHERE batch_id=? AND json_extract(data_json,'$.hotel_name')=? ORDER BY version DESC LIMIT 1", (batch, "无法确认酒店")).fetchone()
        assert tuple(latest) == ("rejected", "excluded")
        assert connection.execute("SELECT COUNT(*) FROM jobs WHERE target_id=? AND job_type='hotel_list_shortlist'", (batch,)).fetchone()[0] == 1

    class Provider:
        async def resolve(self, _name, _context):
            raise AssertionError("excluded candidates must not be researched again")

        async def prescreen(self, property_id, _context):
            assert property_id == "property-valid"
            return {"total_commute_seconds": 100, "worst_day_seconds": 100, "transfer_count": 0, "metro_walk_meters": 500, "route_complete": True, "source_refs": ["fake"]}

    shortlist_id = await HotelListShortlistPipeline(lists, HotelShortlistRepository(database), Provider()).build(batch, partial_acknowledged=False)
    assert shortlist_id not in {"review_required", "failed"}
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM hotel_list_issues WHERE batch_id=? AND issue_kind='property_match' AND status='open'", (batch,)).fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM jobs WHERE target_id=? AND job_type='hotel_list_shortlist'", (batch,)).fetchone()[0] == 1


@__import__('pytest').mark.asyncio
async def test_thin_pipeline_hard_gates_metro_walk_and_keeps_unknown_out_of_issues(tmp_path) -> None:
    database, _storage, lists, context = setup(tmp_path)
    with database.transaction() as connection:
        connection.execute("UPDATE hotel_search_sessions SET config_snapshot=? WHERE id='session'", ('{"thin_flow_compat":true}',))
    batch, candidate_ids = _candidate_batch(database, lists, context, ["近地铁酒店", "远地铁酒店", "解析失败酒店"])
    with database.transaction() as connection:
        connection.executemany(
            "INSERT INTO hotel_properties(id,city,canonical_name,resolution_status,created_at,updated_at) VALUES(?, '重庆', ?, 'resolved','now','now')",
            [("p-near", "近地铁酒店"), ("p-far", "远地铁酒店")],
        )
    # Confirm through the thin repository path so the shared job and digest
    # are part of the fixture rather than bypassed by the test.
    digest = lists.thin_names(batch)[1]
    lists.confirm_thin_names(batch, expected_digest=digest)
    class Provider:
        async def resolve(self, name, _context):
            return {"近地铁酒店": ["p-near"], "远地铁酒店": ["p-far"], "解析失败酒店": []}[name]
        async def prescreen(self, property_id, _context):
            return {
                "total_commute_seconds": 300 if property_id == "p-near" else 100,
                "worst_day_seconds": 300 if property_id == "p-near" else 100,
                "transfer_count": 1,
                "metro_walk_meters": 500 if property_id == "p-near" else 1001,
                "route_complete": True, "source_refs": ["fake"],
            }
    shortlist = await HotelListShortlistPipeline(lists, HotelShortlistRepository(database), Provider()).build_thin(batch)
    assert shortlist
    detail = HotelShortlistRepository(database).version_detail(shortlist)
    assert [item["candidate_summary"]["hotel_name"] for item in detail["entries"]] == ["近地铁酒店"]
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM hotel_list_issues WHERE batch_id=?", (batch,)).fetchone()[0] == 0
        assert connection.execute("SELECT status FROM hotel_list_batches WHERE id=?", (batch,)).fetchone()[0] == "shortlist_ready"


@__import__('pytest').mark.asyncio
async def test_thin_confirmation_reuses_success_and_requeues_failed_job(tmp_path) -> None:
    database, _storage, lists, context = setup(tmp_path)
    with database.transaction() as connection:
        connection.execute("UPDATE hotel_search_sessions SET config_snapshot=? WHERE id='session'", ('{"thin_flow_compat":true}',))
    batch, _ = _candidate_batch(database, lists, context, ["酒店甲"])
    digest = lists.thin_names(batch)[1]
    first, reused = lists.confirm_thin_names(batch, expected_digest=digest)
    assert first == digest and reused is False
    with database.transaction() as connection:
        job = connection.execute("SELECT id FROM jobs WHERE target_id=? AND job_type='hotel_list_shortlist'", (batch,)).fetchone()
        connection.execute("UPDATE jobs SET status='failed',error_code='provider_failed' WHERE id=?", (job["id"],))
    second, reused = lists.confirm_thin_names(batch, expected_digest=digest)
    assert second == digest and reused is False
    with database.connect() as connection:
        jobs = connection.execute("SELECT status FROM jobs WHERE target_id=? AND job_type='hotel_list_shortlist' ORDER BY created_at", (batch,)).fetchall()
    assert [row["status"] for row in jobs] == ["failed", "queued"]


def test_thin_confirmation_repairs_same_digest_issue_candidates_once(tmp_path) -> None:
    database, _storage, lists, context = setup(tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE hotel_search_sessions SET config_snapshot=? WHERE id='session'",
            ('{"thin_flow_compat":true}',),
        )
    batch, candidate_ids = _candidate_batch(database, lists, context, ["历史问题酒店"])
    digest = lists.thin_names(batch)[1]
    lists.confirm_thin_names(batch, expected_digest=digest)
    with database.transaction() as connection:
        first_job = connection.execute(
            "SELECT id FROM jobs WHERE target_id=? AND job_type='hotel_list_shortlist'",
            (batch,),
        ).fetchone()["id"]
        connection.execute(
            "UPDATE jobs SET status='failed',error_code='provider_failed' WHERE id=?",
            (first_job,),
        )
        current = connection.execute(
            "SELECT * FROM hotel_list_candidates WHERE id=?", (candidate_ids[0],)
        ).fetchone()
        version = connection.execute(
            "SELECT MAX(version)+1 FROM hotel_list_candidates WHERE batch_id=? AND logical_key=?",
            (batch, current["logical_key"]),
        ).fetchone()[0]
        # Reproduce the historical state: the digest and failed run exist,
        # but the latest candidate is still marked issue.
        connection.execute(
            """INSERT INTO hotel_list_candidates(
                       id,batch_id,logical_key,version,data_json,
                       source_observation_ids_json,merge_reason_codes_json,
                       property_id,resolution_status,status,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "historical-issue", batch, current["logical_key"], version,
                current["data_json"], current["source_observation_ids_json"],
                current["merge_reason_codes_json"], current["property_id"],
                current["resolution_status"], "issue", "now",
            ),
        )
    with database.connect() as connection:
        candidate_versions_before = connection.execute(
            "SELECT COUNT(*) FROM hotel_list_candidates WHERE batch_id=?", (batch,)
        ).fetchone()[0]
    digest_again, reused = lists.confirm_thin_names(batch, expected_digest=digest)
    assert digest_again == digest and reused is False
    with database.connect() as connection:
        latest = connection.execute(
            """SELECT status,merge_reason_codes_json,data_json,
                             source_observation_ids_json,property_id
                 FROM hotel_list_candidates
                WHERE batch_id=? AND logical_key=?
                ORDER BY version DESC LIMIT 1""",
            (batch, current["logical_key"]),
        ).fetchone()
        assert latest["status"] == "usable"
        assert "thin_name_confirmed" in json.loads(latest["merge_reason_codes_json"])
        assert latest["data_json"] == current["data_json"]
        assert latest["source_observation_ids_json"] == current["source_observation_ids_json"]
        assert latest["property_id"] == current["property_id"]
        assert connection.execute(
            "SELECT COUNT(*) FROM jobs WHERE target_id=? AND job_type='hotel_list_shortlist'",
            (batch,),
        ).fetchone()[0] == 2
        candidate_versions_after = connection.execute(
            "SELECT COUNT(*) FROM hotel_list_candidates WHERE batch_id=?", (batch,)
        ).fetchone()[0]
    assert candidate_versions_after == candidate_versions_before + 1

    # The new queued job and usable latest version make a same-digest replay a
    # true no-write replay.
    digest_replay, reused_replay = lists.confirm_thin_names(batch, expected_digest=digest)
    assert digest_replay == digest and reused_replay is True
    with database.connect() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM hotel_list_candidates WHERE batch_id=?", (batch,)
        ).fetchone()[0] == candidate_versions_after
        assert connection.execute(
            "SELECT COUNT(*) FROM jobs WHERE target_id=? AND job_type='hotel_list_shortlist'",
            (batch,),
        ).fetchone()[0] == 2


@pytest.mark.asyncio
async def test_thin_confirmation_promotes_issue_names_to_fake_provider_shortlist(tmp_path) -> None:
    database, _storage, lists, context = setup(tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE hotel_search_sessions SET config_snapshot=? WHERE id='session'",
            ('{"thin_flow_compat":true}',),
        )
        connection.executemany(
            """INSERT INTO hotel_properties(
                       id,city,canonical_name,resolution_status,created_at,updated_at)
                VALUES(?, '重庆', ?, 'resolved','now','now')""",
            [(f"thin-property-{index}", f"薄流程问题酒店{index}") for index in range(6)],
        )
    batch = lists.create_images(
        "session", [ImageUpload(png(), "image/png")], context=context,
        source_platform="ctrip", captured_at=datetime.now(timezone.utc),
    )
    for index in range(6):
        result = merge_observations([{
            "id": f"thin-issue-observation-{index}",
            "data": {"hotel_name": f"薄流程问题酒店{index}"},
            "asset_sequence": 0, "slice_sequence": 0, "card_order": index,
            "global_order": index, "overlap_related": False,
            "completeness": "uncertain",
        }])
        lists.save_merge_result(batch, result)
    digest = lists.thin_names(batch)[1]
    lists.confirm_thin_names(batch, expected_digest=digest)
    with database.connect() as connection:
        assert connection.execute(
            """SELECT COUNT(*) FROM hotel_list_candidates c
                WHERE c.batch_id=? AND c.status='usable'
                  AND c.version=(SELECT MAX(x.version) FROM hotel_list_candidates x
                                  WHERE x.batch_id=c.batch_id AND x.logical_key=c.logical_key)""",
            (batch,),
        ).fetchone()[0] == 6

    class Provider:
        def __init__(self):
            self.resolve_calls = []
            self.prescreen_calls = []

        async def resolve(self, name, _context):
            self.resolve_calls.append(name)
            return [f"thin-property-{name[-1]}"]

        async def prescreen(self, property_id, _context):
            self.prescreen_calls.append(property_id)
            return {
                "total_commute_seconds": 100,
                "worst_day_seconds": 100,
                "transfer_count": 0,
                "metro_walk_meters": 500,
                "route_complete": True,
                "source_refs": ["fake"],
            }

    provider = Provider()
    shortlist_id = await HotelListShortlistPipeline(
        lists, HotelShortlistRepository(database), provider, max_external_calls=100,
    ).build_thin(batch)
    assert shortlist_id
    assert len(provider.resolve_calls) == len(provider.prescreen_calls) == 6
    assert len(HotelShortlistRepository(database).version_detail(shortlist_id)["entries"]) == 5


@pytest.mark.asyncio
async def test_thin_recovery_resolves_all_confirmed_names_before_prescreen(tmp_path) -> None:
    database, _storage, lists, context = setup(tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE hotel_search_sessions SET config_snapshot=? WHERE id='session'",
            ('{"thin_flow_compat":true}',),
        )
        connection.executemany(
            "INSERT INTO hotel_properties(id,city,canonical_name,resolution_status,created_at,updated_at) VALUES(?, '重庆', ?, 'resolved','now','now')",
            [(f"recovery-property-{index}", f"恢复酒店{index}") for index in range(24)],
        )
    batch, candidate_ids = _candidate_batch(database, lists, context, [f"恢复酒店{index}" for index in range(24)])
    shortlist_repository = HotelShortlistRepository(database)
    for index in range(5):
        shortlist_repository.append_resolution(candidate_ids[index], f"recovery-property-{index}")
    digest = lists.thin_names(batch)[1]
    lists.confirm_thin_names(batch, expected_digest=digest)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE jobs SET status='succeeded' WHERE target_id=? AND job_type='hotel_list_shortlist'",
            (batch,),
        )
    retry_digest, retry_job, reused = lists.retry_thin_enrichment(
        batch, expected_digest=digest, idempotency_key_hash="a" * 64,
    )
    assert (retry_digest, reused) == (digest, False)

    class Provider:
        def __init__(self):
            self.resolve_calls = []
            self.prescreen_calls = []

        async def resolve(self, name, _context):
            self.resolve_calls.append(name)
            return [f"recovery-property-{name.removeprefix('恢复酒店')}"]

        async def prescreen(self, property_id, _context):
            self.prescreen_calls.append(property_id)
            return {
                "total_commute_seconds": 100,
                "worst_day_seconds": 100,
                "transfer_count": 0,
                "metro_walk_meters": 500,
                "route_complete": True,
                "source_refs": ["fake"],
            }

    provider = Provider()
    shortlist_id = await HotelListShortlistPipeline(
        lists, shortlist_repository, provider, max_external_calls=300,
    ).build_thin(batch, job_id=retry_job)
    assert shortlist_id
    assert len(provider.resolve_calls) == 24
    with database.connect() as connection:
        config = json.loads(connection.execute(
            "SELECT config_snapshot FROM hotel_shortlist_versions WHERE id=?", (shortlist_id,)
        ).fetchone()[0])
    assert config["funnel"]["resolve_input"] == 24
    assert config["funnel"]["resolve_attempted"] == 24
    assert config["funnel"]["unique_properties"] == 24
    assert config["funnel"]["selected"] == 5


@pytest.mark.asyncio
async def test_thin_recovery_retry_is_idempotent_and_supersedes_history(tmp_path) -> None:
    database, _storage, lists, context = setup(tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE hotel_search_sessions SET config_snapshot=? WHERE id='session'",
            ('{"thin_flow_compat":true}',),
        )
        connection.execute(
            "INSERT INTO hotel_properties(id,city,canonical_name,resolution_status,created_at,updated_at) VALUES('recovery-property','重庆','恢复历史酒店','resolved','now','now')"
        )
    batch, _ = _candidate_batch(database, lists, context, ["恢复历史酒店"])
    digest = lists.thin_names(batch)[1]
    lists.confirm_thin_names(batch, expected_digest=digest)

    class Provider:
        async def resolve(self, _name, _context):
            return ["recovery-property"]

        async def prescreen(self, _property_id, _context):
            return {
                "total_commute_seconds": 100,
                "worst_day_seconds": 100,
                "transfer_count": 0,
                "metro_walk_meters": 500,
                "route_complete": True,
                "source_refs": ["fake"],
            }

    pipeline = HotelListShortlistPipeline(lists, HotelShortlistRepository(database), Provider())
    with database.connect() as connection:
        old_job = connection.execute(
            "SELECT id FROM jobs WHERE target_id=? AND job_type='hotel_list_shortlist'", (batch,)
        ).fetchone()[0]
    old_version = await pipeline.build_thin(batch, job_id=old_job)
    with database.transaction() as connection:
        connection.execute("UPDATE jobs SET status='succeeded' WHERE id=?", (old_job,))
    _, retry_job, reused = lists.retry_thin_enrichment(
        batch, expected_digest=digest, idempotency_key_hash="b" * 64,
    )
    _, retry_replay_job, replayed = lists.retry_thin_enrichment(
        batch, expected_digest=digest, idempotency_key_hash="b" * 64,
    )
    assert (retry_job, retry_replay_job, reused, replayed) == (retry_job, retry_job, False, True)
    new_version = await pipeline.build_thin(batch, job_id=retry_job)
    with database.connect() as connection:
        versions = connection.execute(
            "SELECT id,supersedes_id FROM hotel_shortlist_versions WHERE batch_id=? ORDER BY version",
            (batch,),
        ).fetchall()
        assert connection.execute(
            "SELECT COUNT(*) FROM jobs WHERE target_id=? AND job_type='hotel_list_shortlist'", (batch,)
        ).fetchone()[0] == 2
    assert [tuple(row) for row in versions] == [(old_version, None), (new_version, old_version)]


@pytest.mark.asyncio
async def test_thin_recovery_exposes_shortage_funnel_and_protects_final_choice(tmp_path) -> None:
    database, _storage, lists, context = setup(tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE hotel_search_sessions SET config_snapshot=? WHERE id='session'",
            ('{"thin_flow_compat":true}',),
        )
        connection.execute(
            "INSERT INTO hotel_properties(id,city,canonical_name,resolution_status,created_at,updated_at) VALUES('recovery-property','重庆','远地铁酒店','resolved','now','now')"
        )
    batch, candidate_ids = _candidate_batch(database, lists, context, ["远地铁酒店"])
    digest = lists.thin_names(batch)[1]
    lists.confirm_thin_names(batch, expected_digest=digest)
    _, retry_job, _ = lists.retry_thin_enrichment(
        batch, expected_digest=digest, idempotency_key_hash="c" * 64,
    )

    class Provider:
        async def resolve(self, _name, _context):
            return ["recovery-property"]

        async def prescreen(self, _property_id, _context):
            return {
                "total_commute_seconds": 100,
                "worst_day_seconds": 100,
                "transfer_count": 0,
                "metro_walk_meters": 1001,
                "route_complete": True,
                "source_refs": ["fake"],
            }

    assert await HotelListShortlistPipeline(
        lists, HotelShortlistRepository(database), Provider(), max_external_calls=20,
    ).build_thin(batch, job_id=retry_job) is None
    with database.connect() as connection:
        failure = connection.execute(
            "SELECT failure_message FROM hotel_list_batches WHERE id=?", (batch,)
        ).fetchone()[0]
    funnel = json.loads(failure)["funnel"]
    assert funnel["selected"] == 0
    assert funnel["metro_gate_rejected"] == 1
    assert any(reason["code"] == "metro_over_1km" for reason in funnel["reasons"])

    with database.transaction() as connection:
        connection.execute(
            'INSERT INTO hotel_shortlist_versions(id,batch_id,version,kind,candidate_digest,config_snapshot,partial_acknowledged,created_at) VALUES(\'final-version\',? ,1,\'auto_draft\',\'digest\',\'{"thin_flow":true}\',0,\'now\')',
            (batch,),
        )
        connection.execute(
            "INSERT INTO hotel_shortlist_confirmations(id,shortlist_version_id,idempotency_key_hash,request_hash,actor,created_at,selected_candidate_id) VALUES('final-confirm','final-version','k','r','local_user','now',?)",
            (candidate_ids[0],),
        )
    with pytest.raises(HotelListError) as error:
        lists.retry_thin_enrichment(
            batch, expected_digest=digest, idempotency_key_hash="d" * 64,
        )
    assert error.value.code == "thin_enrichment_finalized"


@pytest.mark.asyncio
async def test_thin_retry_with_old_shortlist_persists_zero_eligible_funnel(tmp_path) -> None:
    database, _storage, lists, context = setup(tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE hotel_search_sessions SET config_snapshot=? WHERE id='session'",
            ('{"thin_flow_compat":true}',),
        )
        connection.execute(
            "INSERT INTO hotel_properties(id,city,canonical_name,resolution_status,created_at,updated_at) VALUES('old-property','重庆','旧短名单酒店','resolved','now','now')"
        )
    batch, candidate_ids = _candidate_batch(database, lists, context, ["旧短名单酒店"])
    digest = lists.thin_names(batch)[1]
    lists.confirm_thin_names(batch, expected_digest=digest)
    shortlist_repository = HotelShortlistRepository(database)

    class PassProvider:
        async def resolve(self, _name, _context):
            return ["old-property"]

        async def prescreen(self, _property_id, _context):
            return {
                "total_commute_seconds": 100,
                "worst_day_seconds": 100,
                "transfer_count": 0,
                "metro_walk_meters": 500,
                "route_complete": True,
                "source_refs": ["fake"],
            }

    pipeline = HotelListShortlistPipeline(lists, shortlist_repository, PassProvider())
    with database.connect() as connection:
        old_job = connection.execute(
            "SELECT id FROM jobs WHERE target_id=? AND job_type='hotel_list_shortlist'", (batch,)
        ).fetchone()[0]
    old_version = await pipeline.build_thin(batch, job_id=old_job)
    with database.transaction() as connection:
        connection.execute("UPDATE jobs SET status='succeeded' WHERE id=?", (old_job,))
    _, retry_job, reused = lists.retry_thin_enrichment(
        batch, expected_digest=digest, idempotency_key_hash="old-shortlist-retry".encode().hex().ljust(64, "0"),
    )
    assert reused is False

    class ZeroEligibleProvider:
        async def resolve(self, _name, _context):
            return ["old-property"]

        async def prescreen(self, _property_id, _context):
            return {
                "total_commute_seconds": 100,
                "worst_day_seconds": 100,
                "transfer_count": 0,
                "metro_walk_meters": 1001,
                "route_complete": True,
                "source_refs": ["fake"],
            }

    assert await HotelListShortlistPipeline(
        lists, shortlist_repository, ZeroEligibleProvider(), max_external_calls=20,
    ).build_thin(batch, job_id=retry_job) is None
    with database.connect() as connection:
        batch_row = connection.execute(
            "SELECT status,failure_code,failure_message FROM hotel_list_batches WHERE id=?", (batch,)
        ).fetchone()
        versions = connection.execute(
            "SELECT id FROM hotel_shortlist_versions WHERE batch_id=? ORDER BY version", (batch,)
        ).fetchall()
    assert batch_row["status"] == "failed"
    assert batch_row["failure_code"] == "hotel_shortlist_no_eligible_candidates"
    funnel = json.loads(batch_row["failure_message"])["funnel"]
    assert funnel["selected"] == 0 and funnel["metro_gate_rejected"] == 1
    assert [row["id"] for row in versions] == [old_version]


def test_thin_edit_cancels_leased_enrichment_and_new_confirmation_gets_new_job(tmp_path) -> None:
    database, _storage, lists, context = setup(tmp_path)
    with database.transaction() as connection:
        connection.execute("UPDATE hotel_search_sessions SET config_snapshot=? WHERE id='session'", ('{"thin_flow_compat":true}',))
    batch, _ = _candidate_batch(database, lists, context, ["酒店甲"])
    digest = lists.thin_names(batch)[1]
    lists.confirm_thin_names(batch, expected_digest=digest)
    with database.transaction() as connection:
        job = connection.execute("SELECT id FROM jobs WHERE target_id=? AND job_type='hotel_list_shortlist'", (batch,)).fetchone()
        connection.execute("UPDATE jobs SET status='leased',lease_owner='old',cancel_requested=0 WHERE id=?", (job["id"],))
    edited, edited_digest = lists.edit_thin_names(batch, ["酒店乙"], expected_digest=digest)
    assert edited[0]["name"] == "酒店乙"
    lists.confirm_thin_names(batch, expected_digest=edited_digest)
    with database.connect() as connection:
        jobs = connection.execute("SELECT id,status,cancel_requested FROM jobs WHERE target_id=? AND job_type='hotel_list_shortlist' ORDER BY created_at", (batch,)).fetchall()
    assert len(jobs) == 2
    assert jobs[0]["status"] == "leased" and jobs[0]["cancel_requested"] == 1
    assert jobs[1]["status"] == "queued" and jobs[1]["cancel_requested"] == 0


@__import__('pytest').mark.asyncio
async def test_old_leased_thin_job_cannot_publish_after_new_result(tmp_path) -> None:
    database, _storage, lists, context = setup(tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE hotel_search_sessions SET config_snapshot=? WHERE id='session'",
            ('{"thin_flow_compat":true}',),
        )
        connection.execute(
            "INSERT INTO hotel_properties(id,city,canonical_name,resolution_status,created_at,updated_at) "
            "VALUES('property','重庆','酒店乙','resolved','now','now')"
        )
    batch, _ = _candidate_batch(database, lists, context, ["酒店甲"])
    old_digest = lists.thin_names(batch)[1]
    lists.confirm_thin_names(batch, expected_digest=old_digest)
    with database.transaction() as connection:
        old_job = connection.execute(
            "SELECT id,attempt_count,status FROM jobs WHERE target_id=? AND job_type='hotel_list_shortlist'",
            (batch,),
        ).fetchone()
        assert old_job["status"] == "queued"
        old_attempt_count = old_job["attempt_count"] + 1
        lease_expires_at = (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat()
        changed = connection.execute(
            "UPDATE jobs SET status='leased',attempt_count=?,lease_owner='old-worker',"
            "lease_expires_at=?,cancel_requested=0 WHERE id=? AND status='queued'",
            (old_attempt_count, lease_expires_at, old_job["id"]),
        )
        assert changed.rowcount == 1
        old_job_id = old_job["id"]

    names, new_digest = lists.edit_thin_names(batch, ["酒店乙"], expected_digest=old_digest)
    assert names[0]["name"] == "酒店乙"
    lists.confirm_thin_names(batch, expected_digest=new_digest)
    with database.connect() as connection:
        new_job = connection.execute(
            "SELECT id,status,cancel_requested FROM jobs WHERE target_id=? AND job_type='hotel_list_shortlist' "
            "AND id<>?", (batch, old_job_id),
        ).fetchone()
    assert new_job["status"] == "queued" and new_job["cancel_requested"] == 0

    class Provider:
        async def resolve(self, name, _context):
            return ["property"] if name == "酒店乙" else []

        async def prescreen(self, _property_id, _context):
            return {
                "total_commute_seconds": 100,
                "worst_day_seconds": 100,
                "transfer_count": 0,
                "metro_walk_meters": 500,
                "route_complete": True,
                "source_refs": ["fake"],
            }

    pipeline = HotelListShortlistPipeline(
        lists, HotelShortlistRepository(database), Provider(), max_external_calls=20,
    )
    new_version = await pipeline.build_thin(batch, job_id=new_job["id"])
    with __import__('pytest').raises(HotelListError) as stale:
        await pipeline.build_thin(batch, job_id=old_job_id)
    assert stale.value.code == "thin_enrichment_stale"
    assert JobRepository(database).fail(
        old_job_id, "old-worker", code=stale.value.code, message=str(stale.value), retryable=False,
        attempt_count=old_attempt_count,
    ).value == "cancelled"

    with database.connect() as connection:
        batch_row = connection.execute(
            "SELECT status,enrichment_job_id FROM hotel_list_batches WHERE id=?", (batch,)
        ).fetchone()
        jobs = connection.execute(
            "SELECT id,status,cancel_requested FROM jobs WHERE target_id=? AND job_type='hotel_list_shortlist' "
            "ORDER BY created_at", (batch,),
        ).fetchall()
        versions = connection.execute(
            "SELECT id FROM hotel_shortlist_versions WHERE batch_id=?", (batch,)
        ).fetchall()
    assert batch_row["status"] == "shortlist_ready"
    assert batch_row["enrichment_job_id"] == new_job["id"]
    assert versions[0]["id"] == new_version
    assert tuple(jobs[0]) == (old_job_id, "cancelled", 1)
    assert tuple(jobs[1]) == (new_job["id"], "queued", 0)


@pytest.mark.asyncio
async def test_shortlist_handler_does_not_mark_batch_failure_for_stale_job(tmp_path, monkeypatch) -> None:
    database = setup(tmp_path)[0]
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) "
            "VALUES('trip-handler','version-handler','now','now',1,'重庆','2026-09-01','2026-09-03',?)",
            (json.dumps({"days": []}),),
        )
        connection.execute(
            "INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) "
            "VALUES('version-handler','trip-handler',1,1,'hash','重庆','2026-09-01','2026-09-03',?,'now')",
            (json.dumps({"days": []}),),
        )
        connection.execute(
            "INSERT INTO hotel_search_sessions(id,trip_id,trip_version_id,trip_version_no,plan_hash,status,transportation,context_json,context_hash,config_snapshot,idempotency_key_hash,request_hash,created_at,updated_at) "
            "VALUES('session-handler','trip-handler','version-handler',1,'hash','ready','public_transit','{}','ctx',?,'idem','req','now','now')",
            ('{"thin_flow_compat":true}',),
        )
        connection.execute(
            "INSERT INTO hotel_list_batches(id,session_id,purpose,source_platform,status,query_context_json,query_context_hash,filter_claims_json,sort_label,content_hash,captured_at,created_at,updated_at) "
            "VALUES('batch-handler','session-handler','main','ctrip','processing','{}','ctx','{}','智能排序','content','now','now','now')"
        )
    settings = Settings(
        _env_file=None, app_env="test", app_access_password="password", app_data_dir=tmp_path,
        hotel_enabled=True, hotel_list_enabled=True, hotel_thin_flow_enabled=True,
        hotel_enable_image_upload=True, job_worker_enabled=True, amap_api_key="amap",
        ocr_base_url="http://ocr", ocr_api_key="ocr", ocr_model_id="vision",
        extraction_base_url="http://extract", extraction_api_key="extract", extraction_model_id="text",
    )
    app = create_app(settings)
    with TestClient(app):
        handler = app.state.job_worker.dispatcher.handlers[JobType.HOTEL_LIST_SHORTLIST]
        pipeline = dict(zip(handler.__code__.co_freevars, (cell.cell_contents for cell in handler.__closure__)))[
            "hotel_list_shortlist_pipeline"
        ]

        async def stale(_batch_id, *, job_id=None):
            raise HotelListError("thin_enrichment_stale", "old job")

        monkeypatch.setattr(pipeline, "build_thin", stale)
        mark_failure_calls = []
        original_mark_failure = app.state.hotel_list_repository.mark_shortlist_failure

        def mark_failure(*args, **kwargs):
            mark_failure_calls.append((args, kwargs))
            return original_mark_failure(*args, **kwargs)

        monkeypatch.setattr(app.state.hotel_list_repository, "mark_shortlist_failure", mark_failure)
        job = Job(
            id="old-job", target_kind=JobTargetKind.HOTEL_LIST_BATCH, target_id="batch-handler",
            job_type=JobType.HOTEL_LIST_SHORTLIST, status=JobStatus.LEASED,
            attempt_count=1, max_attempts=2, lease_owner="old-worker", lease_expires_at=None,
            cancel_requested=True,
        )
        with pytest.raises(Exception) as error:
            await handler(job)
        assert getattr(error.value, "code", None) == "thin_enrichment_stale"
        assert mark_failure_calls == []
    with database.connect() as connection:
        assert connection.execute("SELECT status FROM hotel_list_batches WHERE id='batch-handler'").fetchone()[0] == "processing"


@pytest.mark.asyncio
async def test_shortlist_handler_marks_batch_failed_when_thin_publish_hits_database_error(tmp_path, monkeypatch) -> None:
    database, _storage, lists, context = setup(tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE hotel_search_sessions SET config_snapshot=? WHERE id='session'",
            ('{"thin_flow_compat":true}',),
        )
    batch, _ = _candidate_batch(database, lists, context, ["数据库失败酒店"])
    with database.transaction() as connection:
        connection.execute(
            "UPDATE jobs SET status='succeeded' WHERE target_id=? AND job_type='hotel_list_process'",
            (batch,),
        )
    settings = Settings(
        _env_file=None, app_env="test", app_access_password="password", app_data_dir=tmp_path,
        hotel_enabled=True, hotel_list_enabled=True, hotel_thin_flow_enabled=True,
        hotel_enable_image_upload=True, job_worker_enabled=True, amap_api_key="amap",
        ocr_base_url="http://ocr", ocr_api_key="ocr", ocr_model_id="vision",
        extraction_base_url="http://extract", extraction_api_key="extract", extraction_model_id="text",
    )
    app = create_app(settings)
    with TestClient(app):
        handler = app.state.job_worker.dispatcher.handlers[JobType.HOTEL_LIST_SHORTLIST]
        pipeline = dict(zip(handler.__code__.co_freevars, (cell.cell_contents for cell in handler.__closure__)))[
            "hotel_list_shortlist_pipeline"
        ]

        async def database_failure(_batch_id, *, job_id=None):
            raise DatabaseError("database transaction failed")

        monkeypatch.setattr(pipeline, "build_thin", database_failure)
        job = Job(
            id="database-failure-job", target_kind=JobTargetKind.HOTEL_LIST_BATCH, target_id=batch,
            job_type=JobType.HOTEL_LIST_SHORTLIST, status=JobStatus.LEASED,
            attempt_count=1, max_attempts=1, lease_owner="test-worker", lease_expires_at=None,
            cancel_requested=False,
        )
        with pytest.raises(DatabaseError, match="database transaction failed"):
            await handler(job)
    with database.connect() as connection:
        batch_row = connection.execute(
            "SELECT status,failure_code FROM hotel_list_batches WHERE id=?", (batch,)
        ).fetchone()
    assert tuple(batch_row) == ("failed", "hotel_list_shortlist_failed")


def test_thin_version_rechecks_pointers_inside_write_transaction(tmp_path) -> None:
    database, _storage, lists, context = setup(tmp_path)
    with database.transaction() as connection:
        connection.execute("UPDATE hotel_search_sessions SET config_snapshot=? WHERE id='session'", ('{"thin_flow_compat":true}',))
    batch, candidate_ids = _candidate_batch(database, lists, context, ["酒店甲"])
    digest = lists.thin_names(batch)[1]
    lists.confirm_thin_names(batch, expected_digest=digest)
    with database.connect() as connection:
        job = connection.execute("SELECT id FROM jobs WHERE target_id=? AND job_type='hotel_list_shortlist'", (batch,)).fetchone()
        version = connection.execute("SELECT trip_version_id FROM hotel_search_sessions WHERE id='session'").fetchone()[0]
    entry = ShortlistEntry(candidate_ids[0], "missing-property", HotelShortlistSlot.CORE_1, HotelShortlistReason.COMMUTE_CORE, {})
    import pytest
    with pytest.raises(ThinShortlistConflictError):
        HotelShortlistRepository(database).create_thin_version(
            batch, (entry,), expected_digest=digest, expected_job_id=job["id"],
            expected_trip_version_id="stale-version", config={"thin_flow": True},
        )
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM hotel_shortlist_versions WHERE batch_id=?", (batch,)).fetchone()[0] == 0


@__import__('pytest').mark.asyncio
async def test_thin_pipeline_does_not_start_when_conservative_multiday_budget_is_insufficient(tmp_path) -> None:
    database, _storage, lists, context = setup(tmp_path)
    with database.transaction() as connection:
        connection.execute("UPDATE hotel_search_sessions SET config_snapshot=? WHERE id='session'", ('{"thin_flow_compat":true}',))
    batch, _ = _candidate_batch(database, lists, context, ["酒店甲"])
    digest = lists.thin_names(batch)[1]
    lists.confirm_thin_names(batch, expected_digest=digest)
    class Provider:
        calls = 0
        async def resolve(self, _name, _context):
            self.calls += 1
            return ["property"]
        async def prescreen(self, _property_id, _context):
            self.calls += 1
            return {"total_commute_seconds": 1, "worst_day_seconds": 1, "transfer_count": 0, "metro_walk_meters": 1, "route_complete": True}
    provider = Provider()
    result = await HotelListShortlistPipeline(lists, HotelShortlistRepository(database), provider, max_external_calls=1).build_thin(batch)
    assert result is None and provider.calls == 0
    with database.connect() as connection:
        row = connection.execute("SELECT status,failure_code FROM hotel_list_batches WHERE id=?", (batch,)).fetchone()
    assert tuple(row) == ("failed", "thin_enrichment_budget_exhausted")

@__import__('pytest').mark.asyncio
async def test_empty_prescreen_without_open_issues_fails_without_version(tmp_path) -> None:
    database, _storage, lists, context = setup(tmp_path)
    batch, candidate_ids = _candidate_batch(database, lists, context, ["已解析酒店"])
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO hotel_properties(id,city,canonical_name,resolution_status,created_at,updated_at) VALUES('property','重庆','已解析酒店','resolved','now','now')"
        )
    HotelShortlistRepository(database).append_resolution(candidate_ids[0], "property")

    class EmptyProvider:
        async def resolve(self, _name, _context):
            raise AssertionError("candidate is already resolved")

        async def prescreen(self, _property_id, _context):
            return None

    result = await HotelListShortlistPipeline(lists, HotelShortlistRepository(database), EmptyProvider()).build(
        batch, partial_acknowledged=False,
    )
    assert result == "failed"
    with database.connect() as connection:
        row = connection.execute("SELECT status,failure_code FROM hotel_list_batches WHERE id=?", (batch,)).fetchone()
        assert (row["status"], row["failure_code"]) == ("failed", "hotel_shortlist_no_eligible_candidates")
        assert connection.execute("SELECT COUNT(*) FROM hotel_shortlist_versions WHERE batch_id=?", (batch,)).fetchone()[0] == 0


def test_empty_shortlist_version_is_rejected(tmp_path) -> None:
    database, _storage, lists, context = setup(tmp_path)
    batch = lists.create_images(
        "session", [ImageUpload(png(), "image/png")], context=context,
        source_platform="ctrip", captured_at=datetime.now(timezone.utc),
    )
    import pytest
    with pytest.raises(ValueError, match="cannot be empty"):
        HotelShortlistRepository(database).create_version(
            batch, tuple(), kind="auto_draft", partial_acknowledged=False, config={},
        )


def test_amap_name_matching_handles_separators_but_rejects_branch_conflicts() -> None:
    assert HotelListAmapPrescreenProvider.match_score("品牌·山城酒店（解放碑店）","品牌山城酒店(解放碑店)")==100
    assert HotelListAmapPrescreenProvider.match_score("品牌山城酒店（解放碑店）","品牌山城酒店（观音桥店）")==0
    assert HotelListAmapPrescreenProvider.match_score("品牌山城酒店","品牌山城酒店店")>=90


class _RecordingPrescreenProvider:
    def __init__(self, *, transit_unavailable: bool = False, walking_distance: int = 800):
        self.transit_unavailable = transit_unavailable
        self.walking_distance = walking_distance
        self.metro_calls = 0
        self.route_modes = []

    async def nearby_metro_entrances(self, _location, **_kwargs):
        self.metro_calls += 1
        return [HotelPOI("metro", "地铁口", "重庆", 106.57, 29.56)]

    async def route(self, _origin, _destination, *, city, mode):
        del city
        self.route_modes.append(mode)
        if mode == "transit" and self.transit_unavailable:
            raise HotelAmapError("hotel_route_unavailable", "fake route unavailable", retryable=False)
        distance = self.walking_distance if mode == "walking" else 5000
        return HotelRouteFact(
            distance_meters=distance,
            duration_seconds=600,
            walking_distance_meters=distance if mode == "walking" else 0,
            transfer_count=1 if mode == "transit" else 0,
            mode=mode,
        )


def _prescreen_context(transportation: str) -> dict:
    return {
        "_city": "重庆",
        "transportation": transportation,
        "_plan_json": json.dumps({
            "days": [{
                "attractions": [{"location": {"longitude": 106.58, "latitude": 29.56}}],
            }],
        }),
    }


@pytest.mark.asyncio
async def test_thin_pipeline_uses_one_optional_scope_and_records_legacy_and_safe_performance(tmp_path) -> None:
    database, _storage, lists, context = setup(tmp_path)
    plan = {
        "days": [{
            "date": "2026-09-01",
            "attractions": [
                {"location": {"longitude": 106.58, "latitude": 29.56}},
                {"location": {"longitude": 106.59, "latitude": 29.56}},
            ],
        }],
    }
    with database.transaction() as connection:
        connection.execute(
            "UPDATE hotel_search_sessions SET config_snapshot=? WHERE id='session'",
            ('{"thin_flow_compat":true}',),
        )
        connection.execute("UPDATE trips SET plan_json=? WHERE id='trip'", (json.dumps(plan),))
        connection.execute("UPDATE trip_versions SET plan_json=? WHERE id='version'", (json.dumps(plan),))
        connection.execute(
            "INSERT INTO hotel_properties(id,city,canonical_name,resolution_status,created_at,updated_at) "
            "VALUES('scope-property','重庆','同scope酒店','resolved','now','now')"
        )
    batch, _candidate_ids = _candidate_batch(database, lists, context, ["同scope酒店"])
    digest = lists.thin_names(batch)[1]
    lists.confirm_thin_names(batch, expected_digest=digest)

    class ScopedProvider:
        def __init__(self):
            self.events = []
            self.in_scope = False

        @asynccontextmanager
        async def discovery_scope(self):
            assert not self.in_scope
            self.in_scope = True
            self.events.append("scope_enter")
            try:
                yield object()
            finally:
                self.in_scope = False
                self.events.append("scope_exit")

        async def resolve(self, _name, _context):
            assert self.in_scope
            self.events.append("resolve")
            return ["scope-property"]

        async def prescreen(self, _property_id, _context):
            assert self.in_scope
            self.events.append("prescreen")
            return {
                "total_commute_seconds": 600,
                "worst_day_seconds": 600,
                "transfer_count": 1,
                "metro_walk_meters": 500,
                "route_complete": True,
                "source_refs": ["fake"],
                # The compatibility budget remains the old conservative logical
                # count; physical HTTP attempts are recorded independently.
                "external_calls": 9,
            }

    provider = ScopedProvider()
    shortlist_id = await HotelListShortlistPipeline(
        lists, HotelShortlistRepository(database), provider,
        max_external_calls=20,
    ).build_thin(batch)

    assert shortlist_id
    assert provider.events == ["scope_enter", "resolve", "prescreen", "scope_exit"]
    with database.connect() as connection:
        config = json.loads(connection.execute(
            "SELECT config_snapshot FROM hotel_shortlist_versions WHERE id=?", (shortlist_id,)
        ).fetchone()[0])
    assert config["external_calls"] == 10
    assert config["external_calls_semantics"] == "legacy_conservative_logical"
    performance = config["performance"]
    assert performance["schema_version"] == 1
    assert set(performance["stage_wall_ms"]) == {"total", "resolve", "prescreen"}
    assert all(isinstance(value, int) and value >= 0 for value in performance["stage_wall_ms"].values())
    assert performance["methods"] == {"resolve": 1, "prescreen": 1}
    assert performance["http"]["available"] is False
    assert performance["http"]["attempts"] is None
    assert performance["http"]["safe_errors"] == {}
    assert performance["provider_safe_errors"] == {}
    assert performance["cache"] == {"hit": 0, "join": 0}
    assert performance["route_peak_concurrency"] is None
    serialized = json.dumps(performance, ensure_ascii=False).casefold()
    assert not any(secret in serialized for secret in ("api_key", "token", "authorization", "password"))


@pytest.mark.asyncio
async def test_amap_prescreen_default_two_bounded_routes_merge_by_day_and_direction(tmp_path) -> None:
    database, _storage, _lists, _context = setup(tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO hotel_properties(id,city,canonical_name,longitude,latitude,resolution_status,created_at,updated_at) "
            "VALUES('parallel-property','重庆','并发测试酒店',106.57,29.56,'resolved','now','now')"
        )

    class DelayedRoutes:
        def __init__(self):
            self.active = 0
            self.peak = 0
            self.calls = []

        async def nearby_metro_entrances(self, _location, **_kwargs):
            return [
                HotelPOI(f"metro-{index}", "地铁口", "重庆", longitude, 29.56)
                for index, longitude in enumerate((106.571, 106.572, 106.573))
            ]

        async def route(self, origin, destination, *, city, mode):
            assert city == "重庆"
            self.active += 1
            self.peak = max(self.peak, self.active)
            self.calls.append((round(origin.longitude, 3), round(destination.longitude, 3), mode))
            try:
                if mode == "walking":
                    distances = {106.571: 500, 106.572: 300, 106.573: 400}
                    await asyncio.sleep({106.571: 0.025, 106.572: 0.001, 106.573: 0.012}[round(destination.longitude, 3)])
                    distance = distances[round(destination.longitude, 3)]
                    return HotelRouteFact(distance, 1, distance, 0, mode)
                route_durations = {
                    (106.57, 106.58): (100, 1),
                    (106.59, 106.57): (200, 2),
                    (106.57, 106.6): (300, 3),
                    (106.61, 106.57): (400, 4),
                }
                pair = (round(origin.longitude, 2), round(destination.longitude, 2))
                duration, transfers = route_durations[pair]
                # Deliberately finish in a different order from the source day/direction order.
                await asyncio.sleep({100: 0.025, 200: 0.001, 300: 0.012, 400: 0.002}[duration])
                return HotelRouteFact(5000, duration, 0, transfers, mode)
            finally:
                self.active -= 1

    route_provider = DelayedRoutes()
    plan = {
        "days": [
            {"date": "2026-09-01", "attractions": [
                {"location": {"longitude": 106.58, "latitude": 29.56}},
                {"location": {"longitude": 106.59, "latitude": 29.56}},
            ]},
            {"date": "2026-09-02", "attractions": [
                {"location": {"longitude": 106.6, "latitude": 29.56}},
                {"location": {"longitude": 106.61, "latitude": 29.56}},
            ]},
        ],
    }
    result = await HotelListAmapPrescreenProvider(database, None, route_provider).prescreen(
        "parallel-property", _prescreen_context("public_transit") | {"_plan_json": json.dumps(plan)}
    )

    assert result["route_complete"] is True
    assert result["metro_walk_meters"] == 300
    assert result["total_commute_seconds"] == 1000
    assert result["worst_day_seconds"] == 700
    assert result["transfer_count"] == 10
    assert route_provider.peak == 2
    assert len(route_provider.calls) == 7


@pytest.mark.asyncio
async def test_amap_prescreen_rejects_non_integer_or_out_of_range_route_concurrency(tmp_path) -> None:
    database, _storage, _lists, _context = setup(tmp_path)
    with pytest.raises(ValueError):
        HotelListAmapPrescreenProvider(database, None, _RecordingPrescreenProvider(), route_concurrency=True)
    for invalid in (1.0, 0, 5):
        with pytest.raises(ValueError):
            HotelListAmapPrescreenProvider(database, None, _RecordingPrescreenProvider(), route_concurrency=invalid)


@pytest.mark.asyncio
async def test_amap_prescreen_exact_cache_keeps_direction_mode_and_date_in_key(tmp_path) -> None:
    database, _storage, _lists, _context = setup(tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO hotel_properties(id,city,canonical_name,longitude,latitude,resolution_status,created_at,updated_at) "
            "VALUES('cache-property','重庆','缓存测试酒店',106.57,29.56,'resolved','now','now')"
        )

    class RepeatedExactRoutes:
        def __init__(self):
            self.calls = []

        async def nearby_metro_entrances(self, _location, **_kwargs):
            # Different POI ids but identical complete route input: this exact
            # in-flight query may join, without merging reversed or transit routes.
            return [
                HotelPOI("metro-a", "地铁口甲", "重庆", 106.58, 29.56),
                HotelPOI("metro-b", "地铁口乙", "重庆", 106.58, 29.56),
            ]

        async def route(self, origin, destination, *, city, mode):
            key = (city, mode, round(origin.longitude, 3), round(destination.longitude, 3))
            self.calls.append(key)
            await asyncio.sleep(0.01)
            if mode == "walking":
                return HotelRouteFact(400, 40, 400, 0, mode)
            duration = 100 if origin.longitude < destination.longitude else 200
            return HotelRouteFact(5000, duration, 0, 1, mode)

    route_provider = RepeatedExactRoutes()
    repeated_day = {
        "attractions": [
            {"location": {"longitude": 106.58, "latitude": 29.56}},
            {"location": {"longitude": 106.59, "latitude": 29.56}},
        ],
    }
    plan = {"days": [
        repeated_day | {"date": "2026-09-01"},
        repeated_day | {"date": "2026-09-02"},
    ]}
    result = await HotelListAmapPrescreenProvider(database, None, route_provider).prescreen(
        "cache-property", _prescreen_context("public_transit") | {"_plan_json": json.dumps(plan)}
    )

    assert result["route_complete"] is True
    assert result["total_commute_seconds"] == 600
    assert result["worst_day_seconds"] == 300
    assert len(route_provider.calls) == 5
    assert route_provider.calls.count(("重庆", "walking", 106.57, 106.58)) == 1
    assert route_provider.calls.count(("重庆", "transit", 106.57, 106.58)) == 2
    assert route_provider.calls.count(("重庆", "transit", 106.59, 106.57)) == 2
    assert result["_performance"]["cache"]["join"] >= 1


@pytest.mark.asyncio
async def test_amap_prescreen_cancels_all_sibling_route_tasks_on_failure_or_cancel(tmp_path) -> None:
    database, _storage, _lists, _context = setup(tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO hotel_properties(id,city,canonical_name,longitude,latitude,resolution_status,created_at,updated_at) "
            "VALUES('cancel-property','重庆','取消测试酒店',106.57,29.56,'resolved','now','now')"
        )

    class BlockingRoutes:
        def __init__(self, *, fail_first=False):
            self.fail_first = fail_first
            self.started = asyncio.Event()
            self.active = 0
            self.peak = 0
            self.calls = []

        async def nearby_metro_entrances(self, _location, **_kwargs):
            return []

        async def route(self, origin, destination, *, city, mode):
            self.active += 1
            self.peak = max(self.peak, self.active)
            key = (round(origin.longitude, 3), round(destination.longitude, 3), mode)
            self.calls.append(key)
            self.started.set()
            try:
                if self.fail_first and len(self.calls) == 1:
                    await asyncio.sleep(0)
                    raise HotelAmapError("amap_unavailable", "safe fake failure", retryable=True)
                if self.fail_first:
                    await asyncio.sleep(0.01)
                    return HotelRouteFact(5000, 100, 0, 0, mode)
                await asyncio.Event().wait()
            finally:
                self.active -= 1

    plan = {"days": [
        {"date": "2026-09-01", "attractions": [
            {"location": {"longitude": 106.58, "latitude": 29.56}},
            {"location": {"longitude": 106.59, "latitude": 29.56}},
        ]},
        {"date": "2026-09-02", "attractions": [
            {"location": {"longitude": 106.6, "latitude": 29.56}},
            {"location": {"longitude": 106.61, "latitude": 29.56}},
        ]},
    ]}
    context = _prescreen_context("taxi") | {"_plan_json": json.dumps(plan)}

    failing_provider = BlockingRoutes(fail_first=True)
    failed_result = await asyncio.wait_for(
        HotelListAmapPrescreenProvider(database, None, failing_provider).prescreen(
            "cancel-property", context,
        ),
        timeout=2,
    )
    assert failed_result is None
    assert failing_provider.peak == 2
    assert failing_provider.active == 0
    assert len(failing_provider.calls) == 2

    cancelled_provider = BlockingRoutes()
    request = asyncio.create_task(
        HotelListAmapPrescreenProvider(database, None, cancelled_provider).prescreen(
            "cancel-property", context,
        )
    )
    await asyncio.wait_for(cancelled_provider.started.wait(), timeout=2)
    await asyncio.sleep(0)
    assert cancelled_provider.active == 2
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(request, timeout=2)
    assert cancelled_provider.active == 0



@pytest.mark.asyncio
async def test_amap_prescreen_maps_public_transit_to_transit_and_keeps_metro_gate(tmp_path):
    database, _storage, _lists, _context = setup(tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO hotel_properties(id,city,canonical_name,longitude,latitude,resolution_status,created_at,updated_at) VALUES('property','重庆','测试酒店',106.57,29.56,'resolved','now','now')"
        )
    provider = _RecordingPrescreenProvider()
    prescreen = HotelListAmapPrescreenProvider(database, None, provider)
    result = await prescreen.prescreen("property", _prescreen_context("public_transit"))
    assert result["route_complete"] is True
    assert result["metro_walk_meters"] == 800
    assert provider.metro_calls == 1
    assert provider.route_modes == ["walking", "transit", "transit"]


@pytest.mark.asyncio
async def test_amap_prescreen_keeps_short_transit_unavailable_walking_fallback(tmp_path):
    database, _storage, _lists, _context = setup(tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO hotel_properties(id,city,canonical_name,longitude,latitude,resolution_status,created_at,updated_at) VALUES('property','重庆','测试酒店',106.57,29.56,'resolved','now','now')"
        )
    provider = _RecordingPrescreenProvider(transit_unavailable=True, walking_distance=2000)
    result = await HotelListAmapPrescreenProvider(database, None, provider).prescreen(
        "property", _prescreen_context("public_transit")
    )
    assert result["route_complete"] is True
    assert provider.route_modes.count("walking") == 3
    assert provider.route_modes.count("transit") == 2


@pytest.mark.asyncio
async def test_amap_prescreen_maps_taxi_to_driving_and_skips_metro_gate(tmp_path):
    database, _storage, _lists, _context = setup(tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE hotel_search_sessions SET transportation='taxi' WHERE id='session'"
        )
        connection.execute(
            "INSERT INTO hotel_properties(id,city,canonical_name,longitude,latitude,resolution_status,created_at,updated_at) VALUES('property','重庆','测试酒店',106.57,29.56,'resolved','now','now')"
        )
    provider = _RecordingPrescreenProvider()
    with database.connect() as connection:
        transportation = connection.execute(
            "SELECT transportation FROM hotel_search_sessions WHERE id='session'"
        ).fetchone()[0]
    result = await HotelListAmapPrescreenProvider(database, None, provider).prescreen(
        "property", _prescreen_context(transportation)
    )
    assert result["route_complete"] is True
    assert result["metro_walk_meters"] is None
    assert provider.metro_calls == 0
    assert provider.route_modes == ["driving", "driving"]


@pytest.mark.asyncio
async def test_real_amap_adapter_keeps_routes_serial_outside_scope_and_bounded_inside(tmp_path) -> None:
    database, _storage, _lists, _context = setup(tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO hotel_properties(id,city,canonical_name,longitude,latitude,resolution_status,created_at,updated_at) "
            "VALUES('scope-boundary-property','重庆','scope边界酒店',106.57,29.56,'resolved','now','now')"
        )
    amap = HotelAmapProvider(AmapService(api_key="local-test"))
    active = 0
    global_peak = 0

    async def nearby(_location, *, limit=20):
        assert limit == 3
        return [
            HotelPOI("m1", "地铁口甲", "重庆", 106.571, 29.56),
            HotelPOI("m2", "地铁口乙", "重庆", 106.572, 29.56),
        ]

    async def route(_origin, _destination, *, city, mode):
        nonlocal active, global_peak
        assert city == "重庆"
        active += 1
        global_peak = max(global_peak, active)
        try:
            await asyncio.sleep(0.02)
            distance = 500 if mode == "walking" else 5000
            return HotelRouteFact(distance, 60, distance if mode == "walking" else 0, 0, mode)
        finally:
            active -= 1

    amap.nearby_metro_entrances = nearby
    amap.route = route
    prescreen = HotelListAmapPrescreenProvider(database, None, amap)
    context = _prescreen_context("public_transit")

    outside = await prescreen.prescreen("scope-boundary-property", context)
    assert outside["_performance"]["route_peak_concurrency"] == 1
    assert global_peak == 1

    global_peak = 0
    async with prescreen.discovery_scope() as scope:
        inside = await prescreen.prescreen("scope-boundary-property", context)
    assert inside["_performance"]["route_peak_concurrency"] == 2
    assert global_peak == 2
    assert scope.performance_snapshot()["attempts"] == 0


@pytest.mark.asyncio
async def test_exact_route_cache_and_performance_are_isolated_between_parallel_prescreens(tmp_path) -> None:
    database, _storage, _lists, _context = setup(tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO hotel_properties(id,city,canonical_name,longitude,latitude,resolution_status,created_at,updated_at) "
            "VALUES('parallel-cache-property','重庆','并行缓存酒店',106.57,29.56,'resolved','now','now')"
        )

    class ParallelRoutes:
        def __init__(self):
            self.calls = []
            self.active = 0
            self.peak = 0

        async def nearby_metro_entrances(self, _location, **_kwargs):
            return [
                HotelPOI("m1", "地铁口甲", "重庆", 106.58, 29.56),
                HotelPOI("m2", "地铁口乙", "重庆", 106.58, 29.56),
            ]

        async def route(self, origin, destination, *, city, mode):
            self.active += 1
            self.peak = max(self.peak, self.active)
            self.calls.append((city, mode, origin.longitude, destination.longitude))
            try:
                await asyncio.sleep(0.02)
                distance = 500 if mode == "walking" else 5000
                return HotelRouteFact(distance, 60, distance if mode == "walking" else 0, 0, mode)
            finally:
                self.active -= 1

    route_provider = ParallelRoutes()
    adapter = HotelListAmapPrescreenProvider(database, None, route_provider)
    context = _prescreen_context("public_transit") | {"_plan_json": json.dumps({"days": [{
        "date": "2026-09-01",
        "attractions": [{"location": {"longitude": 106.58, "latitude": 29.56}}],
    }]})}
    results = await asyncio.gather(*[
        adapter.prescreen("parallel-cache-property", context)
        for _ in range(2)
    ])

    assert len(route_provider.calls) == 6
    assert route_provider.peak == 4
    assert all(result["_performance"]["cache"]["join"] == 1 for result in results)
    assert all(result["_performance"]["route_peak_concurrency"] == 2 for result in results)


@pytest.mark.asyncio
async def test_amap_prescreen_rejects_walking_fallback_over_two_kilometers(tmp_path) -> None:
    database, _storage, _lists, _context = setup(tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO hotel_properties(id,city,canonical_name,longitude,latitude,resolution_status,created_at,updated_at) "
            "VALUES('long-walk-property','重庆','步行边界酒店',106.57,29.56,'resolved','now','now')"
        )
    provider = _RecordingPrescreenProvider(transit_unavailable=True, walking_distance=2001)
    result = await HotelListAmapPrescreenProvider(database, None, provider).prescreen(
        "long-walk-property", _prescreen_context("public_transit")
    )
    assert result is None


@pytest.mark.asyncio
async def test_thin_pipeline_waits_for_failed_hotels_real_sibling_http_before_next_hotel(
    tmp_path, monkeypatch,
) -> None:
    database, _storage, lists, context = setup(tmp_path)
    plan = {"days": [{
        "date": "2026-09-01",
        "attractions": [
            {"location": {"longitude": 106.7, "latitude": 29.56}},
            {"location": {"longitude": 106.7, "latitude": 29.56}},
        ],
    }]}
    with database.transaction() as connection:
        connection.execute(
            "UPDATE hotel_search_sessions SET config_snapshot=? WHERE id='session'",
            ('{"thin_flow_compat":true}',),
        )
        connection.execute("UPDATE trips SET plan_json=? WHERE id='trip'", (json.dumps(plan),))
        connection.execute("UPDATE trip_versions SET plan_json=? WHERE id='version'", (json.dumps(plan),))
        connection.executemany(
            "INSERT INTO hotel_properties(id,city,canonical_name,longitude,latitude,resolution_status,created_at,updated_at) "
            "VALUES(?, '重庆', ?, ?, 29.56, 'resolved', 'now', 'now')",
            [
                ("http-property-a", "A酒店", 106.57),
                ("http-property-b", "B酒店", 106.7),
            ],
        )
    batch, candidate_ids = _candidate_batch(database, lists, context, ["A酒店", "B酒店"])
    shortlist_repository = HotelShortlistRepository(database)
    shortlist_repository.append_resolution(candidate_ids[0], "http-property-a")
    shortlist_repository.append_resolution(candidate_ids[1], "http-property-b")
    digest = lists.thin_names(batch)[1]
    lists.confirm_thin_names(batch, expected_digest=digest)

    class State:
        def __init__(self):
            self.requests = []
            self.lock = threading.Lock()
            self.a_inbound_started = threading.Event()
            self.release_a_inbound = threading.Event()
            self.active = 0
            self.peak_active = 0
            self.client_ports = []

    state = State()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            parsed = urlsplit(self.path)
            query = parse_qs(parsed.query)
            with state.lock:
                state.requests.append((parsed.path, query))
                state.client_ports.append(self.client_address[1])
                state.active += 1
                state.peak_active = max(state.peak_active, state.active)
            try:
                if parsed.path == "/v3/place/around":
                    location = query.get("location", [""])[0]
                    metro_longitude = "106.571" if location.startswith("106.57,") else "106.701"
                    payload = {"status": "1", "pois": [{
                        "id": f"metro-{metro_longitude}", "name": "地铁入口",
                        "address": "重庆", "location": f"{metro_longitude},29.56",
                        "type": "交通设施;地铁站出入口",
                    }]}
                elif parsed.path == "/v3/direction/walking":
                    origin = query.get("origin", [""])[0]
                    destination = query.get("destination", [""])[0]
                    distance = "2501" if (origin, destination) == ("106.57,29.56", "106.7,29.56") else "500"
                    payload = {"status": "1", "route": {"paths": [{"distance": distance, "duration": "60"}]}}
                elif parsed.path == "/v3/direction/transit/integrated":
                    origin = query.get("origin", [""])[0]
                    destination = query.get("destination", [""])[0]
                    if (origin, destination) == ("106.57,29.56", "106.7,29.56"):
                        # A's outbound transit is a real HTTP success with no route;
                        # its permitted walking fallback will exceed 2 km.
                        payload = {"status": "1", "route": {"transits": []}}
                    else:
                        if (origin, destination) == ("106.7,29.56", "106.57,29.56"):
                            state.a_inbound_started.set()
                            state.release_a_inbound.wait(timeout=10)
                        payload = {"status": "1", "route": {"transits": [{
                            "distance": "4000", "duration": "120", "walking_distance": "400",
                        }]}}
                else:
                    payload = {"status": "1", "pois": []}
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            finally:
                with state.lock:
                    state.active -= 1

        def log_message(self, *_args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    monkeypatch.setattr(
        amap_service_module,
        "AMAP_BASE_URL",
        f"http://127.0.0.1:{server.server_port}",
    )
    service = AmapService(api_key="local-test")
    provider = HotelListAmapPrescreenProvider(
        database, HotelPropertyRepository(database), HotelAmapProvider(service),
    )
    task = asyncio.create_task(HotelListShortlistPipeline(
        lists, shortlist_repository, provider, max_external_calls=300,
    ).build_thin(batch))

    try:
        assert await asyncio.wait_for(
            asyncio.to_thread(state.a_inbound_started.wait, 4), timeout=5,
        )
        await asyncio.sleep(0.1)
        with state.lock:
            before_release = list(state.requests)
        assert not any(
            path == "/v3/place/around"
            and query.get("location", [""])[0].startswith("106.7,")
            for path, query in before_release
        )
        assert not task.done()

        state.release_a_inbound.set()
        shortlist_id = await asyncio.wait_for(task, timeout=15)
    finally:
        state.release_a_inbound.set()
        if not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        await asyncio.to_thread(server.shutdown)
        server.server_close()
        server_thread.join(timeout=2)

    assert shortlist_id
    detail = shortlist_repository.version_detail(shortlist_id)
    assert [entry["candidate_summary"]["hotel_name"] for entry in detail["entries"]] == ["B酒店"]
    with state.lock:
        requests = list(state.requests)
        all_ports = list(state.client_ports)
        peak_active = state.peak_active
    assert peak_active <= 2
    assert any(
        path == "/v3/place/around"
        and query.get("location", [""])[0].startswith("106.7,")
        for path, query in requests
    )
    with database.connect() as connection:
        config = json.loads(connection.execute(
            "SELECT config_snapshot FROM hotel_shortlist_versions WHERE id=?", (shortlist_id,)
        ).fetchone()[0])
    performance = config["performance"]
    assert performance["http"]["available"] is True
    assert performance["http"]["attempts"] == len(requests) == 8
    assert performance["http"]["methods"] == {
        "place_around": 2,
        "route_walking": 3,
        "route_transit": 3,
    }
    assert performance["route_peak_concurrency"] == 2
    assert performance["cache"]["join"] == 1
    assert performance["provider_safe_errors"] == {"hotel_route_unavailable": 1}
    assert config["external_calls_semantics"] == "legacy_conservative_logical"
    assert config["external_calls"] == 5
