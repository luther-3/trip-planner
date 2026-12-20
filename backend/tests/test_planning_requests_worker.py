import asyncio
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import threading
import time

import pytest

from app.agents.trip_planner_agent import TripPlanningError
from app.db import Database
from app.models.jobs import JobStatus, JobTargetKind, JobType
from app.models.planning import (
    PlanningKnowledgeContext,
    PlanningProviderResult,
    PlanningResult,
    PlanningRunStatus,
    ProviderBudget,
    ProviderStatus,
)
from app.models.schemas import Attraction, DayPlan, Location, TripPlan, TripRequest
from app.repositories.job_repository import JobRepository
from app.repositories import planning_request_repository as planning_request_repository_module
from app.repositories.planning_repository import PlanningRunRepository
from app.repositories.planning_request_repository import PlanningRequestRepository
from app.repositories.server_identity_repository import ServerIdentityRepository
from app.repositories.trip_repository import TripRepository
from app.services.job_dispatcher import JobDispatcher
from app.services.planning_request_handler import PlanningRequestHandler
from app.workers.job_worker import JobWorker
from app.models.planning_request import PlanningRequestLeaseLost


_NOW = "2026-10-24T00:00:00+00:00"


def _request() -> TripRequest:
    return TripRequest(
        city="杭州",
        start_date="2026-11-01",
        end_date="2026-11-02",
        travel_days=2,
        transportation="公共交通",
        accommodation="经济型酒店",
        preferences=["历史文化"],
        free_text_input="只在后台执行期间暂存",
    )


def _plan(request: TripRequest) -> TripPlan:
    start = datetime.fromisoformat(request.start_date).date()
    days = [
        DayPlan(
            date=(start + timedelta(days=index)).isoformat(),
            day_index=index,
            description="隔离Fake行程",
            transportation=request.transportation,
            accommodation=request.accommodation,
            attractions=[
                Attraction(
                    name=f"Fake景点{index + 1}",
                    address="Fake地址",
                    location=Location(longitude=120.1 + index, latitude=30.2),
                    visit_duration=60,
                    description="本地Fake结果，不调用Provider",
                    poi_id=f"fake-poi-{index + 1}",
                )
            ],
        )
        for index in range(request.travel_days)
    ]
    return TripPlan(
        city=request.city,
        start_date=request.start_date,
        end_date=request.end_date,
        days=days,
        overall_suggestions="Fake规划建议",
    )


def _source(status: ProviderStatus = ProviderStatus.SUCCESS) -> PlanningProviderResult[list]:
    return PlanningProviderResult(
        provider="local_fake",
        purpose="attractions",
        status=status,
        data=[],
        source_ref="fake://attractions",
        captured_at=_NOW,
        budget=ProviderBudget(limit=2, used=1),
        error_code="attractions_unavailable" if status == ProviderStatus.FAILED else None,
    )


class FakePlanner:
    def __init__(self, *, failure: bool = False, after_call=None) -> None:
        self.calls: list[str] = []
        self.failure = failure
        self.after_call = after_call
        self.planning_repository = None

    def plan_trip_with_metadata(self, request: TripRequest, *, run_id: str) -> PlanningResult:
        self.calls.append(run_id)
        knowledge = PlanningKnowledgeContext.from_claims(city=request.city)
        if self.planning_repository is not None:
            self.planning_repository.record_knowledge_snapshot(run_id, knowledge.to_snapshot())
        if self.after_call is not None:
            self.after_call()
        if self.failure:
            raise TripPlanningError(
                "可信景点服务不可用，未保存行程",
                code="attractions_unavailable",
                run_id=run_id,
                sources=(_source(ProviderStatus.FAILED),),
                call_budget=5,
                calls_used=1,
            )
        return PlanningResult(
            plan=_plan(request),
            run_id=run_id,
            status=PlanningRunStatus.SUCCESS,
            sources=(_source(),),
            call_budget=5,
            calls_used=1,
            knowledge_context=knowledge,
        )


class FakeRestaurantEnsurer:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.trip_ids: list[str] = []

    def ensure_current(self, trip_id: str):
        self.trip_ids.append(trip_id)
        if self.fail:
            raise RuntimeError("fake restaurant enqueue failure")


def _stack(
    data_dir: Path,
    *,
    planner: FakePlanner | None = None,
    restaurant_ensurer: FakeRestaurantEnsurer | None = None,
):
    database = Database(data_dir)
    database.initialize()
    server_id = ServerIdentityRepository(database).get_or_create()
    jobs = JobRepository(database)
    requests = PlanningRequestRepository(database, server_id=server_id)
    trips = TripRepository(database)
    planner = planner or FakePlanner()
    handler = PlanningRequestHandler(
        requests,
        trips,
        lambda: planner,
        call_budget=5,
        restaurant_ensurer=restaurant_ensurer,
    )
    dispatcher = JobDispatcher({JobType.TRIP_PLAN: handler.process})
    worker = JobWorker(jobs, dispatcher, poll_seconds=0.01, lease_seconds=30)
    return database, jobs, requests, trips, planner, worker


def _run_once(worker: JobWorker) -> bool:
    return asyncio.run(worker.run_once())


def _job(database: Database, job_id: str):
    with closing(database.connect()) as connection:
        row = connection.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return dict(row) if row else None


def _trip_counts(database: Database) -> tuple[int, int]:
    with closing(database.connect()) as connection:
        return (
            connection.execute("SELECT COUNT(*) FROM trips").fetchone()[0],
            connection.execute("SELECT COUNT(*) FROM trip_versions").fetchone()[0],
        )


def test_shared_worker_executes_duplicate_key_once_and_publishes_atomically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ensurer = FakeRestaurantEnsurer()
    database, jobs, requests, trips, planner, worker = _stack(
        tmp_path, restaurant_ensurer=ensurer
    )
    first, first_reused = requests.create("planning-worker-key", _request())
    replay, replayed = requests.create("planning-worker-key", _request())
    assert first_reused is False and replayed is True
    assert first.request_id == replay.request_id and first.job_id == replay.job_id

    ordinary_succeed = jobs.succeed
    succeed_results: list[bool] = []

    def observe_succeed(*args, **kwargs):
        result = ordinary_succeed(*args, **kwargs)
        succeed_results.append(result)
        return result

    monkeypatch.setattr(jobs, "succeed", observe_succeed)
    assert _run_once(worker) is True

    request = requests.get(first.request_id)
    job = _job(database, first.job_id)
    assert request is not None and job is not None
    assert planner.calls and len(planner.calls) == 1
    assert job["target_kind"] == JobTargetKind.PLANNING_REQUEST.value
    assert job["job_type"] == JobType.TRIP_PLAN.value
    assert job["status"] == JobStatus.SUCCEEDED.value
    assert job["max_attempts"] == 1
    assert request.status.value == "succeeded"
    assert request.result_available is True
    assert request.trip_id is not None and request.trip_version_id is not None
    assert request.version_no == 1
    assert request.error_code is None
    assert succeed_results == [False]
    assert len(ensurer.trip_ids) == 1 and ensurer.trip_ids[0] == request.trip_id
    assert _trip_counts(database) == (1, 1)

    with closing(database.connect()) as connection:
        stored_request = connection.execute(
            "SELECT * FROM planning_requests WHERE id=?", (request.request_id,)
        ).fetchone()
        version = connection.execute(
            "SELECT created_by_job_id,planning_run_id FROM trip_versions WHERE id=?",
            (request.trip_version_id,),
        ).fetchone()
        run = connection.execute(
            "SELECT status,trip_id,trip_version_id FROM planning_runs WHERE id=?",
            (request.planning_run_id,),
        ).fetchone()
        source_count = connection.execute(
            "SELECT COUNT(*) FROM planning_source_attempts WHERE planning_run_id=?",
            (request.planning_run_id,),
        ).fetchone()[0]
        assert stored_request["private_request_json"] is None
        assert stored_request["trip_id"] == request.trip_id
        assert stored_request["trip_version_id"] == request.trip_version_id
        assert tuple(version) == (request.job_id, request.planning_run_id)
        assert tuple(run) == ("success", request.trip_id, request.trip_version_id)
        assert source_count == 1
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


def test_planner_failure_finishes_run_request_and_shared_job_without_trip(
    tmp_path: Path,
) -> None:
    database, _jobs, requests, _trips, planner, worker = _stack(
        tmp_path, planner=FakePlanner(failure=True)
    )
    created, _ = requests.create("planning-worker-failure", _request())

    assert _run_once(worker) is True

    request = requests.get(created.request_id)
    job = _job(database, created.job_id)
    assert request is not None and job is not None
    assert len(planner.calls) == 1
    assert job["status"] == "failed"
    assert request.status.value == "failed"
    assert request.error_code == "attractions_unavailable"
    assert request.result_available is False
    assert _trip_counts(database) == (0, 0)
    with closing(database.connect()) as connection:
        run = connection.execute(
            "SELECT status,error_code,finished_at FROM planning_runs WHERE id=?",
            (request.planning_run_id,),
        ).fetchone()
        assert run["status"] == "failed"
        assert run["error_code"] == "attractions_unavailable"
        assert run["finished_at"] is not None
        assert connection.execute(
            "SELECT private_request_json FROM planning_requests WHERE id=?", (request.request_id,)
        ).fetchone()[0] is None
        source = connection.execute(
            "SELECT provider,purpose,status,error_code FROM planning_source_attempts WHERE planning_run_id=?",
            (request.planning_run_id,),
        ).fetchone()
        assert tuple(source) == (
            "local_fake", "attractions", "failed", "attractions_unavailable"
        )
        assert "fake provider" not in (job["error_message"] or "")


def test_final_publish_exception_rolls_back_trip_then_records_safe_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database, _jobs, requests, trips, planner, worker = _stack(tmp_path)
    created, _ = requests.create("planning-worker-publish-fault", _request())
    real_save = trips.save_in_connection

    def insert_then_fail(connection, plan, **kwargs):
        real_save(connection, plan, **kwargs)
        raise RuntimeError("injected final publish failure with sensitive body")

    monkeypatch.setattr(trips, "save_in_connection", insert_then_fail)
    assert _run_once(worker) is True

    request = requests.get(created.request_id)
    job = _job(database, created.job_id)
    assert request is not None and job is not None
    assert len(planner.calls) == 1
    assert _trip_counts(database) == (0, 0)
    assert job["status"] == "failed"
    assert job["error_code"] == "planning_persistence_failed"
    assert "sensitive body" not in (job["error_message"] or "")
    assert request.status.value == "failed"
    assert request.error_code == "planning_persistence_failed"
    assert request.result_available is False
    with closing(database.connect()) as connection:
        run = connection.execute(
            "SELECT status,error_code FROM planning_runs WHERE id=?",
            (request.planning_run_id,),
        ).fetchone()
        assert tuple(run) == ("failed", "planning_persistence_failed")
        assert connection.execute(
            "SELECT private_request_json FROM planning_requests WHERE id=?", (request.request_id,)
        ).fetchone()[0] is None
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


def test_queued_request_survives_database_reinitialize_and_executes_once(
    tmp_path: Path,
) -> None:
    first_db = Database(tmp_path)
    first_db.initialize()
    server_id = ServerIdentityRepository(first_db).get_or_create()
    first_requests = PlanningRequestRepository(first_db, server_id=server_id)
    created, _ = first_requests.create("planning-worker-restart", _request())

    restarted_db = Database(tmp_path)
    restarted_db.initialize()
    jobs = JobRepository(restarted_db)
    requests = PlanningRequestRepository(restarted_db, server_id=server_id)
    trips = TripRepository(restarted_db)
    planner = FakePlanner()
    handler = PlanningRequestHandler(
        requests, trips, lambda: planner, call_budget=5
    )
    dispatcher = JobDispatcher({JobType.TRIP_PLAN: handler.process})
    worker = JobWorker(jobs, dispatcher, poll_seconds=0.01, lease_seconds=30)

    assert _run_once(worker) is True
    assert len(planner.calls) == 1
    assert requests.get(created.request_id).status.value == "succeeded"
    assert _trip_counts(restarted_db) == (1, 1)


def test_expired_started_attempt_is_interrupted_cleared_and_never_requeued(
    tmp_path: Path,
) -> None:
    database, jobs, requests, _trips, planner, _worker = _stack(tmp_path)
    created, _ = requests.create("planning-worker-expired", _request())
    leased = jobs.lease_next("expired-owner", lease_seconds=30)
    assert leased is not None and leased.id == created.job_id
    attempt = requests.begin_attempt(leased, call_budget=5)
    assert attempt.run_id
    with database.transaction() as connection:
        connection.execute(
            "UPDATE jobs SET lease_expires_at='2000-01-01T00:00:00+00:00' WHERE id=?",
            (created.job_id,),
        )

    recovered = jobs.recover_expired(
        now=datetime.now(timezone.utc) + timedelta(minutes=1)
    )

    assert recovered == 1
    job = _job(database, created.job_id)
    request = requests.get(created.request_id)
    assert job["status"] == "failed" and job["error_code"] == "lease_expired"
    assert request.status.value == "interrupted"
    assert request.error_code == "planning_interrupted"
    assert request.finished_at is not None
    assert _trip_counts(database) == (0, 0)
    with closing(database.connect()) as connection:
        assert connection.execute(
            "SELECT status FROM planning_runs WHERE id=?", (attempt.run_id,)
        ).fetchone()[0] == "failed"
        assert connection.execute(
            "SELECT private_request_json FROM planning_requests WHERE id=?", (request.request_id,)
        ).fetchone()[0] is None
    assert jobs.lease_next("restart-owner", lease_seconds=30) is None
    assert planner.calls == []


def test_handler_waiting_for_write_lock_does_not_start_expired_attempt(
    tmp_path: Path,
) -> None:
    database, jobs, requests, _trips, planner, worker = _stack(tmp_path)
    created, _ = requests.create("planning-lock-expired-before-start", _request())
    leased = jobs.lease_next(worker.owner, lease_seconds=30)
    assert leased is not None and leased.id == created.job_id
    blocker = database.connect()
    blocker.execute("BEGIN IMMEDIATE")
    expires_at = (datetime.now(timezone.utc) + timedelta(milliseconds=100)).isoformat()
    blocker.execute(
        "UPDATE jobs SET lease_expires_at=? WHERE id=?", (expires_at, created.job_id)
    )
    handler = worker.dispatcher.handlers[JobType.TRIP_PLAN]
    started = threading.Event()
    failures: list[BaseException] = []

    def invoke_handler() -> None:
        started.set()
        try:
            asyncio.run(handler(leased))
        except BaseException as exc:
            failures.append(exc)

    thread = threading.Thread(target=invoke_handler, daemon=True)
    thread.start()
    assert started.wait(1)
    time.sleep(0.2)
    assert thread.is_alive(), "handler should be waiting on the held SQLite write lock"
    blocker.commit()
    blocker.close()
    thread.join(timeout=3)

    assert not thread.is_alive()
    assert failures == []
    assert planner.calls == []
    with closing(database.connect()) as connection:
        assert connection.execute("SELECT COUNT(*) FROM planning_runs").fetchone()[0] == 0
        stored = connection.execute(
            "SELECT private_request_json,planning_run_id,started_at FROM planning_requests WHERE id=?",
            (created.request_id,),
        ).fetchone()
        assert stored["private_request_json"] is not None
        assert stored["planning_run_id"] is None and stored["started_at"] is None
    jobs.recover_expired(now=datetime.now(timezone.utc) + timedelta(seconds=1))
    assert requests.get(created.request_id).status.value == "interrupted"


def test_publish_waiting_for_write_lock_rechecks_expiry_before_trip_commit(
    tmp_path: Path,
) -> None:
    database = Database(tmp_path)
    database.initialize()
    server_id = ServerIdentityRepository(database).get_or_create()
    jobs = JobRepository(database)
    requests = PlanningRequestRepository(database, server_id=server_id)
    trips = TripRepository(database)
    created, _ = requests.create("planning-lock-expired-before-publish", _request())
    lock_acquired = threading.Event()

    def expire_while_holding_lock() -> None:
        blocker = database.connect()
        try:
            blocker.execute("BEGIN IMMEDIATE")
            expires_at = (
                datetime.now(timezone.utc) + timedelta(milliseconds=100)
            ).isoformat()
            blocker.execute(
                "UPDATE jobs SET lease_expires_at=? WHERE id=?",
                (expires_at, created.job_id),
            )
            lock_acquired.set()
            time.sleep(0.2)
            blocker.commit()
        finally:
            blocker.close()

    lock_thread: list[threading.Thread] = []

    def acquire_expiring_lock() -> None:
        thread = threading.Thread(target=expire_while_holding_lock, daemon=True)
        lock_thread.append(thread)
        thread.start()
        assert lock_acquired.wait(1)

    planner = FakePlanner(after_call=acquire_expiring_lock)
    handler = PlanningRequestHandler(
        requests, trips, lambda: planner, call_budget=5
    )
    worker = JobWorker(
        jobs,
        JobDispatcher({JobType.TRIP_PLAN: handler.process}),
        poll_seconds=0.01,
        lease_seconds=30,
    )

    assert _run_once(worker) is True
    lock_thread[0].join(timeout=3)
    assert not lock_thread[0].is_alive()
    assert len(planner.calls) == 1
    assert _trip_counts(database) == (0, 0)
    assert _job(database, created.job_id)["status"] == "leased"
    jobs.recover_expired(now=datetime.now(timezone.utc) + timedelta(seconds=1))
    assert requests.get(created.request_id).status.value == "interrupted"
    with closing(database.connect()) as connection:
        assert connection.execute(
            "SELECT private_request_json FROM planning_requests WHERE id=?",
            (created.request_id,),
        ).fetchone()[0] is None


def test_publish_that_crosses_expiry_inside_transaction_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database, jobs, requests, trips, planner, _worker = _stack(tmp_path)
    created, _ = requests.create("planning-expiry-during-publish", _request())
    now = datetime.now(timezone.utc)
    leased = jobs.lease_next("expiry-during-publish-owner", lease_seconds=30, now=now)
    assert leased is not None and leased.id == created.job_id
    expires_at = now + timedelta(seconds=30)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE jobs SET lease_expires_at=? WHERE id=?",
            (expires_at.isoformat(), created.job_id),
        )

    clock = {"crossed_expiry": False}

    def controlled_now() -> datetime:
        seconds = 31 if clock["crossed_expiry"] else 1
        return now + timedelta(seconds=seconds)

    monkeypatch.setattr(planning_request_repository_module, "_utc_now", controlled_now)
    real_save = trips.save_in_connection

    def cross_expiry_while_saving(connection, plan, **kwargs):
        # This hook runs inside publish_success's BEGIN IMMEDIATE transaction.
        saved = real_save(connection, plan, **kwargs)
        clock["crossed_expiry"] = True
        return saved

    monkeypatch.setattr(trips, "save_in_connection", cross_expiry_while_saving)
    handler = PlanningRequestHandler(
        requests, trips, lambda: planner, call_budget=5
    )

    asyncio.run(handler.process(leased))

    assert len(planner.calls) == 1
    assert _trip_counts(database) == (0, 0)
    assert _job(database, created.job_id)["status"] == "leased"
    request = requests.get(created.request_id)
    assert request is not None and request.status.value == "running"
    with closing(database.connect()) as connection:
        stored = connection.execute(
            "SELECT private_request_json,planning_run_id FROM planning_requests WHERE id=?",
            (created.request_id,),
        ).fetchone()
        assert stored["private_request_json"] is not None
        assert stored["planning_run_id"] == request.planning_run_id
        assert connection.execute(
            "SELECT status FROM planning_runs WHERE id=?", (request.planning_run_id,)
        ).fetchone()[0] == "running"

    assert jobs.recover_expired(now=now + timedelta(seconds=32)) == 1
    interrupted = requests.get(created.request_id)
    assert interrupted is not None and interrupted.status.value == "interrupted"
    assert interrupted.finished_at is not None
    with closing(database.connect()) as connection:
        assert connection.execute(
            "SELECT private_request_json FROM planning_requests WHERE id=?",
            (created.request_id,),
        ).fetchone()[0] is None


def test_failure_that_crosses_expiry_inside_transaction_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = Database(tmp_path)
    database.initialize()
    server_id = ServerIdentityRepository(database).get_or_create()
    jobs = JobRepository(database)
    requests = PlanningRequestRepository(database, server_id=server_id)
    created, _ = requests.create("planning-expiry-during-failure", _request())
    now = datetime.now(timezone.utc)
    leased = jobs.lease_next("expiry-during-failure-owner", lease_seconds=30, now=now)
    assert leased is not None and leased.id == created.job_id
    expires_at = now + timedelta(seconds=30)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE jobs SET lease_expires_at=? WHERE id=?",
            (expires_at.isoformat(), created.job_id),
        )
    attempt = requests.begin_attempt(leased, call_budget=5, now=now)
    clock = {"crossed_expiry": False}
    monkeypatch.setattr(
        planning_request_repository_module,
        "_utc_now",
        lambda: now + timedelta(seconds=31 if clock["crossed_expiry"] else 1),
    )
    record_results = PlanningRunRepository.record_results_in_connection

    def record_and_cross_expiry(connection, run_id, sources, *, now=None):
        recorded = record_results(connection, run_id, sources, now=now)
        clock["crossed_expiry"] = True
        return recorded

    monkeypatch.setattr(
        PlanningRunRepository,
        "record_results_in_connection",
        staticmethod(record_and_cross_expiry),
    )

    with pytest.raises(PlanningRequestLeaseLost):
        requests.finish_failure(
            leased,
            attempt,
            error_code="planning_failed",
            sources=(_source(),),
            calls_used=1,
        )

    request = requests.get(created.request_id)
    assert request is not None and request.status.value == "running"
    assert _job(database, created.job_id)["status"] == "leased"
    with closing(database.connect()) as connection:
        assert connection.execute(
            "SELECT private_request_json FROM planning_requests WHERE id=?",
            (created.request_id,),
        ).fetchone()[0] is not None
        assert connection.execute(
            "SELECT status FROM planning_runs WHERE id=?", (attempt.run_id,)
        ).fetchone()[0] == "running"
        assert connection.execute(
            "SELECT COUNT(*) FROM planning_source_attempts WHERE planning_run_id=?",
            (attempt.run_id,),
        ).fetchone()[0] == 0

    assert jobs.recover_expired(now=now + timedelta(seconds=32)) == 1
    interrupted = requests.get(created.request_id)
    assert interrupted is not None and interrupted.status.value == "interrupted"
    assert interrupted.finished_at is not None


@pytest.mark.parametrize("mismatch", ["owner", "attempt"])
def test_attempt_lease_identity_must_match_job_before_side_effects(
    tmp_path: Path, mismatch: str
) -> None:
    database, jobs, requests, _trips, _planner, _worker = _stack(tmp_path)
    created, _ = requests.create(f"planning-attempt-mismatch-{mismatch}", _request())
    leased = jobs.lease_next("attempt-owner", lease_seconds=30)
    assert leased is not None and leased.id == created.job_id
    attempt = requests.begin_attempt(leased, call_budget=5)
    mismatched_attempt = (
        replace(attempt, lease_owner="other-owner")
        if mismatch == "owner"
        else replace(attempt, attempt_count=attempt.attempt_count + 1)
    )

    with pytest.raises(PlanningRequestLeaseLost):
        requests.record_knowledge_snapshot_for_attempt(
            leased,
            mismatched_attempt,
            attempt.run_id,
            PlanningKnowledgeContext.from_claims(city="杭州").to_snapshot(),
        )
    assert requests.finish_failure(
        leased,
        mismatched_attempt,
        error_code="planning_failed",
    ) is False
    assert _job(database, created.job_id)["status"] == "leased"
    assert requests.get(created.request_id).status.value == "running"
    with closing(database.connect()) as connection:
        assert connection.execute(
            "SELECT private_request_json FROM planning_requests WHERE id=?",
            (created.request_id,),
        ).fetchone()[0] is not None
        assert connection.execute(
            "SELECT COUNT(*) FROM planning_knowledge_snapshots WHERE planning_run_id=?",
            (attempt.run_id,),
        ).fetchone()[0] == 0


def test_corrupt_inflight_private_body_finishes_request_without_a_trip(
    tmp_path: Path,
) -> None:
    database = Database(tmp_path)
    database.initialize()
    server_id = ServerIdentityRepository(database).get_or_create()
    jobs = JobRepository(database)
    requests = PlanningRequestRepository(database, server_id=server_id)
    trips = TripRepository(database)
    created, _ = requests.create("planning-inflight-corrupt-body", _request())

    def corrupt_started_body() -> None:
        with database.transaction() as connection:
            connection.execute(
                "UPDATE planning_requests SET private_request_json='{}' WHERE id=?",
                (created.request_id,),
            )

    planner = FakePlanner(after_call=corrupt_started_body)
    handler = PlanningRequestHandler(requests, trips, lambda: planner, call_budget=5)
    worker = JobWorker(
        jobs,
        JobDispatcher({JobType.TRIP_PLAN: handler.process}),
        poll_seconds=0.01,
        lease_seconds=30,
    )
    created_job = jobs.lease_next(worker.owner, lease_seconds=30)
    assert created_job is not None and created_job.id == created.job_id

    assert asyncio.run(handler.process(created_job)) is None

    request = requests.get(created.request_id)
    job = _job(database, created.job_id)
    assert len(planner.calls) == 1
    assert _trip_counts(database) == (0, 0)
    assert request is not None and request.status.value == "failed"
    assert request.error_code == "planning_request_corrupt"
    assert request.finished_at is not None
    assert job["status"] == "failed"
    assert job["error_code"] == "planning_request_corrupt"
    with closing(database.connect()) as connection:
        assert connection.execute(
            "SELECT private_request_json FROM planning_requests WHERE id=?",
            (created.request_id,),
        ).fetchone()[0] is None
        assert connection.execute(
            "SELECT status FROM planning_runs WHERE id=?", (request.planning_run_id,)
        ).fetchone()[0] == "failed"


def test_undispatched_lease_release_returns_request_to_queue_without_attempt_loss(
    tmp_path: Path,
) -> None:
    database, jobs, requests, trips, planner, _worker = _stack(tmp_path)
    created, _ = requests.create("planning-worker-undispatched", _request())
    leased = jobs.lease_next("shutdown-owner", lease_seconds=30)
    assert leased is not None
    assert leased.attempt_count == 1

    assert jobs.release_lease(
        leased.id, "shutdown-owner", attempt_count=leased.attempt_count
    ) is True

    queued = _job(database, created.job_id)
    assert queued["status"] == "queued" and queued["attempt_count"] == 0
    assert requests.get(created.request_id).status.value == "queued"
    with closing(database.connect()) as connection:
        stored = connection.execute(
            "SELECT private_request_json,planning_run_id,started_at FROM planning_requests WHERE id=?",
            (created.request_id,),
        ).fetchone()
        assert stored["private_request_json"] is not None
        assert stored["planning_run_id"] is None and stored["started_at"] is None

    worker = JobWorker(
        jobs,
        JobDispatcher({
            JobType.TRIP_PLAN: PlanningRequestHandler(
                requests, trips, lambda: planner, call_budget=5
            ).process
        }),
        poll_seconds=0.01,
        lease_seconds=30,
    )
    assert _run_once(worker) is True
    assert len(planner.calls) == 1
    assert requests.get(created.request_id).status.value == "succeeded"


@pytest.mark.parametrize("outcome", ["success", "failure"])
@pytest.mark.parametrize("fence_break", ["owner", "attempt", "expiry", "cancel"])
def test_stale_worker_success_and_failure_cannot_publish_or_clear_request(
    tmp_path: Path, outcome: str, fence_break: str
) -> None:
    database = Database(tmp_path)
    database.initialize()
    server_id = ServerIdentityRepository(database).get_or_create()
    jobs = JobRepository(database)
    requests = PlanningRequestRepository(database, server_id=server_id)
    trips = TripRepository(database)
    created, _ = requests.create(
        f"planning-stale-{outcome}-{fence_break}", _request()
    )
    worker = JobWorker(jobs, JobDispatcher(), poll_seconds=0.01, lease_seconds=30)

    def lose_fence():
        if fence_break == "cancel":
            assert jobs.request_cancel(
                created.job_id, owner=worker.owner, attempt_count=1
            ) is True
            return
        with database.transaction() as connection:
            if fence_break == "owner":
                connection.execute(
                    "UPDATE jobs SET lease_owner='new-owner' WHERE id=?", (created.job_id,)
                )
            elif fence_break == "attempt":
                connection.execute(
                    "UPDATE jobs SET attempt_count=attempt_count+1 WHERE id=?",
                    (created.job_id,),
                )
            else:
                connection.execute(
                    "UPDATE jobs SET lease_expires_at='2000-01-01T00:00:00+00:00' WHERE id=?",
                    (created.job_id,),
                )

    planner = FakePlanner(failure=outcome == "failure", after_call=lose_fence)
    handler = PlanningRequestHandler(
        requests, trips, lambda: planner, call_budget=5
    )
    worker.dispatcher.register(JobType.TRIP_PLAN, handler.process)

    assert _run_once(worker) is True
    assert len(planner.calls) == 1
    assert _trip_counts(database) == (0, 0)

    if fence_break == "cancel":
        state = requests.get(created.request_id)
        job = _job(database, created.job_id)
        assert state.status.value == "cancelled"
        assert state.finished_at is not None
        assert job["status"] == "cancelled"
        assert job["cancel_requested"] == 1
        with closing(database.connect()) as connection:
            assert connection.execute(
                "SELECT private_request_json FROM planning_requests WHERE id=?",
                (created.request_id,),
            ).fetchone()[0] is None
    elif fence_break == "expiry":
        assert requests.get(created.request_id).status.value == "running"
        jobs.recover_expired(now=datetime.now(timezone.utc) + timedelta(minutes=1))
        assert requests.get(created.request_id).status.value == "interrupted"
    else:
        state = requests.get(created.request_id)
        job = _job(database, created.job_id)
        assert state.status.value == "running"
        assert state.finished_at is None
        assert job["status"] == "leased"
        if fence_break == "owner":
            assert job["lease_owner"] == "new-owner"
        else:
            assert job["attempt_count"] == 2
        with closing(database.connect()) as connection:
            assert connection.execute(
                "SELECT private_request_json FROM planning_requests WHERE id=?",
                (created.request_id,),
            ).fetchone()[0] is not None
        # A later terminal write by the current lease owner is allowed and
        # proves the stale handler did not consume or overwrite that lease.
        current_owner = "new-owner" if fence_break == "owner" else worker.owner
        current_attempt = 1 if fence_break == "owner" else 2
        terminal = jobs.fail(
            created.job_id,
            current_owner,
            code="planning_failed",
            message="安全的本地Fake失败",
            retryable=False,
            attempt_count=current_attempt,
        )
        assert terminal == JobStatus.FAILED
        assert requests.get(created.request_id).status.value == "failed"
        with closing(database.connect()) as connection:
            assert connection.execute(
                "SELECT private_request_json FROM planning_requests WHERE id=?",
                (created.request_id,),
            ).fetchone()[0] is None


def test_corrupt_saved_request_fails_before_planner_and_clears_private_input(
    tmp_path: Path,
) -> None:
    database, _jobs, requests, _trips, planner, worker = _stack(tmp_path)
    created, _ = requests.create("planning-worker-corrupt", _request())
    with database.transaction() as connection:
        connection.execute(
            "UPDATE planning_requests SET private_request_json='{}' WHERE id=?",
            (created.request_id,),
        )

    assert _run_once(worker) is True

    request = requests.get(created.request_id)
    job = _job(database, created.job_id)
    assert planner.calls == []
    assert request.status.value == "failed"
    assert request.error_code == "planning_request_corrupt"
    assert job["status"] == "failed"
    assert _trip_counts(database) == (0, 0)
    with closing(database.connect()) as connection:
        assert connection.execute(
            "SELECT private_request_json FROM planning_requests WHERE id=?",
            (created.request_id,),
        ).fetchone()[0] is None
        assert connection.execute("SELECT COUNT(*) FROM planning_runs").fetchone()[0] == 0


def test_restaurant_ensurer_failure_cannot_rollback_or_repeat_planner(
    tmp_path: Path,
) -> None:
    ensurer = FakeRestaurantEnsurer(fail=True)
    database, _jobs, requests, _trips, planner, worker = _stack(
        tmp_path, restaurant_ensurer=ensurer
    )
    created, _ = requests.create("planning-worker-restaurant-fail", _request())

    assert _run_once(worker) is True

    request = requests.get(created.request_id)
    job = _job(database, created.job_id)
    assert request.status.value == "succeeded"
    assert job["status"] == "succeeded"
    assert _trip_counts(database) == (1, 1)
    assert len(planner.calls) == 1
    assert ensurer.trip_ids == [request.trip_id]
