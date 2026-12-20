from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json

import pytest

from app.models.jobs import JobTargetKind, JobType
from app.repositories.hotel_list_repository import HotelListError
from app.repositories.hotel_shortlist_repository import HotelShortlistRepository
from app.services.hotel_list_merge import merge_observations
from app.services.hotel_list_shortlist import HotelListShortlistPipeline
from app.services.job_dispatcher import JobDispatcher
from app.workers.job_worker import JobWorker
from app.storage.image_storage import ImageUpload
from test_hotel_list_storage import png, setup


def seed_review_issue(database, batch_id, *, issue_id, candidate_id=None, status="review_required"):
    with database.transaction() as connection:
        if candidate_id:
            connection.execute(
                """INSERT INTO hotel_list_candidates(
                    id,batch_id,logical_key,version,data_json,source_observation_ids_json,
                    merge_reason_codes_json,resolution_status,status,created_at
                ) VALUES(?,?,?,1,?,'[]','[]','unresolved','usable','now')""",
                (candidate_id, batch_id, f"key-{candidate_id}", json.dumps({"hotel_name": "山城酒店"})),
            )
        connection.execute("UPDATE hotel_list_batches SET status=? WHERE id=?", (status, batch_id))
        connection.execute(
            """INSERT INTO hotel_list_issues(
                id,batch_id,issue_kind,target_kind,target_id,details_json,status,created_at,updated_at
            ) VALUES(?,?, 'truncated_card','batch',?,'{}','open','now','now')""",
            (issue_id, batch_id, batch_id),
        )


def job_count(database, batch_id):
    with database.connect() as connection:
        return connection.execute(
            "SELECT COUNT(*) FROM jobs WHERE target_id=? AND job_type='hotel_list_shortlist'",
            (batch_id,),
        ).fetchone()[0]


def test_candidate_versions_append_and_duplicate_issue_is_idempotent(tmp_path) -> None:
    database, _storage, repository, context = setup(tmp_path)
    batch_id = repository.create_images("session", [ImageUpload(png(), "image/png")], context=context, source_platform="ctrip", captured_at=datetime.now(timezone.utc))
    rows = [
        {"id":"a","data":{"hotel_name":"山城酒店","visible_start_price_minor":68000},"asset_sequence":0,"slice_sequence":0,"card_order":0,"global_order":0,"overlap_related":True,"completeness":"complete"},
        {"id":"b","data":{"hotel_name":"山城酒店","visible_start_price_minor":88000},"asset_sequence":0,"slice_sequence":1,"card_order":0,"global_order":1,"overlap_related":True,"completeness":"complete"},
    ]
    result = merge_observations(rows)
    repository.save_merge_result(batch_id, result)
    repository.save_merge_result(batch_id, result)
    with database.connect() as connection:
        assert connection.execute("SELECT MAX(version) FROM hotel_list_candidates WHERE batch_id=?", (batch_id,)).fetchone()[0] == 2
        assert connection.execute("SELECT COUNT(*) FROM hotel_list_issues WHERE issue_kind='suspected_duplicate'").fetchone()[0] == 1


def test_issue_resolution_is_compare_and_set(tmp_path) -> None:
    database, _storage, repository, context = setup(tmp_path)
    batch_id = repository.create_images("session", [ImageUpload(png(), "image/png")], context=context, source_platform="ctrip", captured_at=datetime.now(timezone.utc))
    repository.save_processing_failure(batch_id, "slice", database.connect().execute("SELECT id FROM hotel_list_slices LIMIT 1").fetchone()[0], "ocr_timeout")
    with database.connect() as connection: issue_id = connection.execute("SELECT id FROM hotel_list_issues").fetchone()[0]
    repository.resolve_issue(issue_id, {"accepted": True})
    with database.connect() as connection: assert connection.execute("SELECT status FROM hotel_list_issues WHERE id=?", (issue_id,)).fetchone()[0] == "resolved"


def test_non_final_issue_does_not_enqueue_shortlist(tmp_path) -> None:
    database, _storage, repository, context = setup(tmp_path)
    batch = repository.create_images("session", [ImageUpload(png(), "image/png")], context=context, source_platform="ctrip", captured_at=datetime.now(timezone.utc))
    seed_review_issue(database, batch, issue_id="first", candidate_id="candidate", status="review_required")
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO hotel_list_issues(id,batch_id,issue_kind,target_kind,target_id,details_json,status,created_at,updated_at) VALUES('second',?,'low_quality','batch',?,'{}','open','now','now')",
            (batch, batch),
        )
    result = repository.resolve_issue("first", {})
    assert result["batch_status"] == "review_required"
    assert result["open_issue_count"] == 1
    assert result["shortlist_job_id"] is None
    assert job_count(database, batch) == 0


def test_final_issue_sets_processing_and_enqueues_once(tmp_path) -> None:
    database, _storage, repository, context = setup(tmp_path)
    batch = repository.create_images("session", [ImageUpload(png(), "image/png")], context=context, source_platform="ctrip", captured_at=datetime.now(timezone.utc))
    seed_review_issue(database, batch, issue_id="only", candidate_id="candidate", status="review_required")
    result = repository.resolve_issue("only", {})
    assert result["batch_status"] == "processing"
    assert result["open_issue_count"] == 0
    assert result["usable_candidate_count"] == 1
    assert result["shortlist_job_created"] is True
    assert result["shortlist_job_id"]
    assert job_count(database, batch) == 1
    assert HotelShortlistRepository(database).latest(batch) is None


def test_partial_batch_still_requires_partial_ack_and_never_enqueues(tmp_path) -> None:
    database, _storage, repository, context = setup(tmp_path)
    batch = repository.create_images("session", [ImageUpload(png(), "image/png")], context=context, source_platform="ctrip", captured_at=datetime.now(timezone.utc))
    seed_review_issue(database, batch, issue_id="only", candidate_id="candidate", status="partial")
    result = repository.resolve_issue("only", {})
    assert result["batch_status"] == "partial"
    assert job_count(database, batch) == 0


def test_final_issue_with_no_usable_candidate_does_not_enqueue_empty_shortlist(tmp_path) -> None:
    database, _storage, repository, context = setup(tmp_path)
    batch = repository.create_images("session", [ImageUpload(png(), "image/png")], context=context, source_platform="ctrip", captured_at=datetime.now(timezone.utc))
    seed_review_issue(database, batch, issue_id="only", status="review_required")
    result = repository.resolve_issue("only", {})
    assert result["batch_status"] == "failed"
    assert result["usable_candidate_count"] == 0
    assert result["shortlist_job_id"] is None
    assert job_count(database, batch) == 0


def test_confirmed_archived_and_recycled_batches_do_not_regress(tmp_path) -> None:
    for terminal in ("confirmed", "archived", "recycled"):
        database, _storage, repository, context = setup(tmp_path / terminal)
        batch = repository.create_images("session", [ImageUpload(png(), "image/png")], context=context, source_platform="ctrip", captured_at=datetime.now(timezone.utc))
        seed_review_issue(database, batch, issue_id="only", candidate_id="candidate", status=terminal)
        result = repository.resolve_issue("only", {})
        assert result["batch_status"] == terminal
        assert job_count(database, batch) == 0


def test_concurrent_last_issue_closures_create_one_active_shortlist_job(tmp_path) -> None:
    database, _storage, repository, context = setup(tmp_path)
    batch = repository.create_images("session", [ImageUpload(png(), "image/png")], context=context, source_platform="ctrip", captured_at=datetime.now(timezone.utc))
    seed_review_issue(database, batch, issue_id="first", candidate_id="candidate", status="review_required")
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO hotel_list_issues(id,batch_id,issue_kind,target_kind,target_id,details_json,status,created_at,updated_at) VALUES('second',?,'low_quality','batch',?,'{}','open','now','now')",
            (batch, batch),
        )

    def close(issue_id):
        return repository.resolve_issue(issue_id, {})

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(close, ("first", "second")))
    assert sorted(result["open_issue_count"] for result in results) == [0, 1]
    assert sum(result["shortlist_job_created"] for result in results) == 1
    assert job_count(database, batch) == 1


def test_existing_active_shortlist_job_is_reused_without_duplicate(tmp_path) -> None:
    database, _storage, repository, context = setup(tmp_path)
    batch = repository.create_images("session", [ImageUpload(png(), "image/png")], context=context, source_platform="ctrip", captured_at=datetime.now(timezone.utc))
    seed_review_issue(database, batch, issue_id="only", candidate_id="candidate", status="review_required")
    with database.transaction() as connection:
        repository.jobs.enqueue_in_connection(connection, JobTargetKind.HOTEL_LIST_BATCH, batch, JobType.HOTEL_LIST_SHORTLIST, max_attempts=2)
    result = repository.resolve_issue("only", {})
    assert result["batch_status"] == "processing"
    assert result["shortlist_job_created"] is False
    assert result["shortlist_job_id"]
    assert job_count(database, batch) == 1


def test_property_resolution_and_issue_close_share_one_transaction(tmp_path) -> None:
    database, _storage, repository, context = setup(tmp_path)
    batch = repository.create_images("session", [ImageUpload(png(), "image/png")], context=context, source_platform="ctrip", captured_at=datetime.now(timezone.utc))
    seed_review_issue(database, batch, issue_id="property-issue", candidate_id="candidate", status="review_required")
    with database.transaction() as connection:
        connection.execute(
            "UPDATE hotel_list_issues SET issue_kind='property_match',target_kind='candidate',target_id='candidate' WHERE id='property-issue'"
        )
        connection.execute(
            "INSERT INTO hotel_properties(id,city,canonical_name,resolution_status,created_at,updated_at) VALUES('property','重庆','山城酒店','resolved','now','now')"
        )
    result = repository.resolve_issue("property-issue", {}, property_id="property")
    assert result["candidate_version_id"]
    assert result["batch_status"] == "processing"
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM hotel_list_candidates WHERE batch_id=?", (batch,)).fetchone()[0] == 2
        assert connection.execute("SELECT status FROM hotel_list_issues WHERE id='property-issue'").fetchone()[0] == "resolved"

    database2, _storage2, repository2, context2 = setup(tmp_path / "invalid")
    batch2 = repository2.create_images("session", [ImageUpload(png(), "image/png")], context=context2, source_platform="ctrip", captured_at=datetime.now(timezone.utc))
    seed_review_issue(database2, batch2, issue_id="property-issue", candidate_id="candidate", status="review_required")
    with database2.transaction() as connection:
        connection.execute("UPDATE hotel_list_issues SET issue_kind='property_match',target_kind='candidate',target_id='candidate' WHERE id='property-issue'")
    with pytest.raises(HotelListError, match="尚未解析"):
        repository2.resolve_issue("property-issue", {}, property_id="not-resolved")
    with database2.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM hotel_list_candidates WHERE batch_id=?", (batch2,)).fetchone()[0] == 1
        assert connection.execute("SELECT status FROM hotel_list_issues WHERE id='property-issue'").fetchone()[0] == "open"


@pytest.mark.asyncio
async def test_queued_shortlist_worker_moves_processing_to_ready_only_after_version(tmp_path) -> None:
    database, _storage, repository, context = setup(tmp_path)
    batch = repository.create_images("session", [ImageUpload(png(), "image/png")], context=context, source_platform="ctrip", captured_at=datetime.now(timezone.utc))
    seed_review_issue(database, batch, issue_id="only", candidate_id="candidate", status="review_required")
    with database.transaction() as connection:
        connection.execute("UPDATE jobs SET status='succeeded' WHERE target_id=? AND job_type='hotel_list_process'", (batch,))
        connection.execute("INSERT INTO hotel_properties(id,city,canonical_name,resolution_status,created_at,updated_at) VALUES('property','重庆','山城酒店','resolved','now','now')")
    result = repository.resolve_issue("only", {})
    assert result["batch_status"] == "processing"
    assert HotelShortlistRepository(database).latest(batch) is None

    class FakeProvider:
        async def resolve(self, _name, _context): return ["property"]
        async def prescreen(self, _property_id, _context):
            return {"total_commute_seconds": 100, "worst_day_seconds": 100, "transfer_count": 0, "metro_walk_meters": 500, "route_complete": True, "source_refs": ["fake"]}

    pipeline = HotelListShortlistPipeline(repository, HotelShortlistRepository(database), FakeProvider())
    dispatcher = JobDispatcher()

    async def handler(job):
        await pipeline.build(job.target_id, partial_acknowledged=False)

    dispatcher.register(JobType.HOTEL_LIST_SHORTLIST, handler)
    worker = JobWorker(repository.jobs, dispatcher, poll_seconds=0.01, lease_seconds=60)
    assert await worker.run_once() is True
    shortlist = HotelShortlistRepository(database).latest(batch)
    assert shortlist is not None
    with database.connect() as connection:
        assert connection.execute("SELECT status FROM hotel_list_batches WHERE id=?", (batch,)).fetchone()[0] == "shortlist_ready"
        assert connection.execute("SELECT status FROM jobs WHERE target_id=? AND job_type='hotel_list_shortlist'", (batch,)).fetchone()[0] == "succeeded"


def test_shortlist_failure_is_visible_and_never_claims_ready(tmp_path) -> None:
    database, _storage, repository, context = setup(tmp_path)
    batch = repository.create_images("session", [ImageUpload(png(), "image/png")], context=context, source_platform="ctrip", captured_at=datetime.now(timezone.utc))
    seed_review_issue(database, batch, issue_id="only", candidate_id="candidate", status="review_required")
    repository.resolve_issue("only", {})
    assert repository.mark_shortlist_failure(batch, "amap_unavailable", "高德不可用") is True
    with database.connect() as connection:
        row = connection.execute("SELECT status,failure_code FROM hotel_list_batches WHERE id=?", (batch,)).fetchone()
        assert (row["status"], row["failure_code"]) == ("failed", "amap_unavailable")
    assert HotelShortlistRepository(database).latest(batch) is None
