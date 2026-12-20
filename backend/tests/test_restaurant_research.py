import json
from pathlib import Path

import pytest

from app.adapters.restaurant.amap import RestaurantAmapProvider, RestaurantPOI, RestaurantRoute
from app.db import Database
from app.models.schemas import Attraction, DayPlan, Location, TripPlan
from app.repositories.job_repository import JobRepository
from app.repositories.restaurant_repository import RestaurantRepository
from app.repositories.trip_repository import TripRepository
from app.models.jobs import JobTargetKind, JobType
from app.services.job_dispatcher import JobDispatcher
from app.services.restaurant_research import RestaurantResearchPipeline
from app.workers.job_worker import JobWorker


def _plan() -> TripPlan:
    point = Location(longitude=106.5, latitude=29.5)
    attraction = Attraction(name="景点", address="地址", location=point, visit_duration=60, description="说明")
    return TripPlan(
        city="重庆", start_date="2026-09-01", end_date="2026-09-01",
        days=[DayPlan(date="2026-09-01", day_index=0, description="行程", transportation="公共交通", accommodation="酒店", attractions=[attraction])],
        overall_suggestions="建议",
    )


def _claim(db: Database) -> None:
    with db.transaction() as c:
        c.execute("INSERT INTO knowledge_items(id,input_type,content_hash,status,created_at,updated_at) VALUES ('item','text','item','published','2026-01-01','2026-01-01')")
        c.execute("INSERT INTO knowledge_entities(id,entity_type,canonical_name,normalized_name,city,status,created_at,updated_at) VALUES ('entity','restaurant','好吃店','好吃店','重庆','active','2026-01-01','2026-01-01')")
        c.execute("INSERT INTO knowledge_artifacts(id,item_id,kind,content_text,provider,model_id,prompt_version,input_hash,version,created_at) VALUES ('artifact','item','normalized_text','推荐好吃店','local','none','v1','item',1,'2026-01-01')")
        c.execute("INSERT INTO knowledge_claims(id,entity_id,item_id,artifact_id,predicate,value_json,evidence_text,evidence_start,evidence_end,fact_type,policy_status,machine_version,created_at) VALUES ('claim','entity','item','artifact','atmosphere',?,'推荐好吃店',0,5,'soft','published',1,'2026-01-01')", (json.dumps(["安静"], ensure_ascii=False),))


class _Service:
    is_configured = True

    def __init__(self):
        self.resolve_calls = []

    def search_poi(self, keywords, city, citylimit=True):
        from app.models.schemas import POIInfo
        self.resolve_calls.append((keywords, city, citylimit))
        return [POIInfo(id="poi-good", name="好吃店", type="050000", address="餐厅地址", location=Location(longitude=106.51, latitude=29.51))]

    def plan_route_coordinates(self, origin, destination, city, route_type):
        return {"duration": 60, "distance": 1000}

    def search_poi_around(self, location, **kwargs):
        from app.models.schemas import POIInfo
        return [POIInfo(id=f"food-{i}", name=f"餐饮{i}", type="050000", address="附近", location=location) for i in range(3)]


def _run(tmp_path: Path, *, limit=30):
    db = Database(tmp_path); db.initialize()
    trips = TripRepository(db); trip_id = trips.save(_plan())
    with db.connect() as c:
        version = c.execute("SELECT * FROM trip_versions WHERE trip_id=?", (trip_id,)).fetchone()
    _claim(db)
    repo = RestaurantRepository(db)
    run_id, _ = repo.create_run(trip_id=trip_id, trip_version_id=version["id"], trip_version_no=version["version_no"], plan_hash=version["plan_hash"], idempotency_key="research")
    jobs = JobRepository(db)
    job_id, _ = jobs.enqueue(JobTargetKind.RESTAURANT_RUN, run_id, JobType.RESTAURANT_RESEARCH, max_attempts=2)
    job = jobs.lease_next("worker", lease_seconds=60)
    assert job and job.id == job_id
    return db, trips, repo, run_id, job


def test_runtime_research_persists_knowledge_identity_route_density_and_anchor(tmp_path: Path):
    db, trips, repo, run_id, job = _run(tmp_path)
    provider = RestaurantAmapProvider(_Service())
    RestaurantResearchPipeline(repo, trips, provider, max_external_calls=30).run(job)
    run = repo.get_run(run_id)
    assert run["status"] == "ready"
    assert run["summary"]["knowledge_considered"] == 1
    assert run["summary"]["knowledge_used"] == 1
    assert len(run["anchors"]) == 1 and run["anchors"][0]["candidate"]["amap_poi_id"] == "poi-good"
    assert run["areas"] and run["source_attempts"]
    with db.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM restaurant_candidate_evidence WHERE candidate_id IN (SELECT id FROM restaurant_candidates WHERE run_id=?)", (run_id,)).fetchone()[0] == 2
        assert c.execute("SELECT COUNT(*) FROM restaurant_route_metrics WHERE run_id=? AND status='complete'", (run_id,)).fetchone()[0] == 1


def test_expired_running_run_resumes_and_old_attempt_cannot_publish(tmp_path: Path):
    from datetime import datetime, timedelta, timezone

    from app.models.jobs import JobStatus

    db, trips, repo, run_id, old_job = _run(tmp_path)
    old_guard = (old_job.id, old_job.lease_owner, old_job.attempt_count)
    assert repo.mark_running(run_id, lease_guard=old_guard)

    # Simulate process death after the run transitioned to running.
    with db.transaction() as connection:
        connection.execute(
            "UPDATE jobs SET lease_expires_at=? WHERE id=?",
            ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), old_job.id),
        )
    jobs = JobRepository(db)
    assert jobs.recover_expired() == 1
    # Deliberately reuse the owner string: attempt_count alone must still
    # fence the old task.
    recovered = jobs.lease_next(old_job.lease_owner, lease_seconds=60)
    assert recovered is not None and recovered.id == old_job.id
    assert recovered.attempt_count == old_job.attempt_count + 1
    assert recovered.lease_owner == old_job.lease_owner
    assert jobs.request_cancel(
        old_job.id, owner=old_job.lease_owner, attempt_count=old_job.attempt_count,
    ) is False

    # The stale attempt cannot rewrite the still-running run or publish data.
    pipeline = RestaurantResearchPipeline(
        repo, trips, RestaurantAmapProvider(_Service()), max_external_calls=30,
    )
    pipeline.run(old_job)
    assert repo.get_run(run_id)["status"] == "running"
    assert repo.save_status(
        run_id, status="failed", summary={"reason": "stale"},
        error_code="stale_attempt", lease_guard=old_guard,
    ) is False
    assert repo.save_result(
        run_id, candidates=[], route_metrics=[], anchors=[], areas=[], source_attempts=[],
        status="partial", lease_guard=old_guard,
    ) is False
    assert repo.mark_running(
        run_id, lease_guard=(recovered.id, "different-owner", recovered.attempt_count),
    ) is False

    # A valid new owner may resume the running run and publish exactly once.
    pipeline.run(recovered)
    assert repo.get_run(run_id)["status"] == "ready"
    assert jobs.succeed(
        recovered.id, recovered.lease_owner, attempt_count=recovered.attempt_count,
    )
    assert jobs.succeed(
        old_job.id, old_job.lease_owner, attempt_count=old_job.attempt_count,
    ) is False
    with db.connect() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM restaurant_candidates WHERE run_id=?", (run_id,),
        ).fetchone()[0] == 1
        assert connection.execute("SELECT status FROM jobs WHERE id=?", (old_job.id,)).fetchone()[0] == JobStatus.SUCCEEDED.value


@pytest.mark.asyncio
async def test_job_worker_recovers_expired_running_restaurant_run_end_to_end(tmp_path: Path):
    from datetime import datetime, timedelta, timezone

    db, trips, repo, run_id, old_job = _run(tmp_path)
    assert repo.mark_running(
        run_id, lease_guard=(old_job.id, old_job.lease_owner, old_job.attempt_count),
    )
    with db.transaction() as connection:
        connection.execute(
            "UPDATE jobs SET lease_expires_at=? WHERE id=?",
            ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), old_job.id),
        )

    pipeline = RestaurantResearchPipeline(
        repo, trips, RestaurantAmapProvider(_Service()), max_external_calls=30,
    )
    worker = JobWorker(
        JobRepository(db),
        JobDispatcher({JobType.RESTAURANT_RESEARCH: pipeline.process}),
        poll_seconds=1, lease_seconds=60,
    )
    assert await worker.run_once()
    assert repo.get_run(run_id)["status"] == "ready"
    with db.connect() as connection:
        job = connection.execute("SELECT status,attempt_count FROM jobs WHERE id=?", (old_job.id,)).fetchone()
        candidate_count = connection.execute(
            "SELECT COUNT(*) FROM restaurant_candidates WHERE run_id=?", (run_id,),
        ).fetchone()[0]
    assert tuple(job) == ("succeeded", 2)
    assert candidate_count == 1


def test_ambiguous_identity_is_visible_and_never_becomes_anchor(tmp_path: Path):
    class Ambiguous(_Service):
        def search_poi(self, keywords, city, citylimit=True):
            rows = super().search_poi(keywords, city, citylimit)
            # Two distinct POI ids with the same strict normalized name must
            # remain ambiguous; a single exact name plus fuzzy branches is a
            # valid unique identity under the adapter contract.
            return rows + [rows[0].model_copy(update={"id": "poi-other", "name": "好吃店"})]

    db, trips, repo, run_id, job = _run(tmp_path)
    RestaurantResearchPipeline(repo, trips, RestaurantAmapProvider(Ambiguous()), max_external_calls=30).run(job)
    run = repo.get_run(run_id)
    assert run["status"] == "partial" and not run["anchors"]
    candidate = run["issues"][0]
    assert candidate["target_kind"] == "property_match"
    assert "amap_name_ambiguous" in run["summary"]["issues"]


def test_unconfigured_provider_finishes_explicit_partial_without_placeholder(tmp_path: Path):
    db, trips, repo, run_id, job = _run(tmp_path)
    RestaurantResearchPipeline(repo, trips, RestaurantAmapProvider(None), max_external_calls=30).run(job)
    run = repo.get_run(run_id)
    assert run["status"] == "partial"
    assert run["summary"]["anchors"] == 0
    assert run["summary"]["knowledge_considered"] == 1
    assert run["source_attempts"]
    assert all(item["status"] == "not_configured" for item in run["source_attempts"] if item["purpose"] == "resolve")
