from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import threading
import time

import pytest

from app.db import Database
from app.models.planning import planning_request_hash, planning_request_summary
from app.models.planning_request import (
    MAX_PLANNING_REQUEST_BYTES,
    PlanningRequestError,
    PlanningRequestStatus,
)
from app.models.schemas import TripPlan, TripRequest
from app.repositories import planning_request_repository as planning_request_repository_module
from app.repositories.planning_request_repository import PlanningRequestRepository
from app.repositories.server_identity_repository import ServerIdentityRepository
from app.repositories.trip_repository import TripRepository


def _database(path: Path) -> Database:
    database = Database(path)
    database.initialize()
    return database


def _request(**overrides) -> TripRequest:
    payload = {
        "city": "杭州",
        "start_date": "2026-11-01",
        "end_date": "2026-11-02",
        "travel_days": 2,
        "transportation": "公共交通",
        "accommodation": "经济型酒店",
        "preferences": ["历史文化", "美食"],
        "free_text_input": "希望安排一段运河步行路线",
    }
    payload.update(overrides)
    return TripRequest.model_validate(payload)


def test_create_reuses_canonical_request_without_exposing_key_or_free_text(tmp_path: Path) -> None:
    database = _database(tmp_path)
    server_id = ServerIdentityRepository(database).get_or_create()
    repository = PlanningRequestRepository(database)
    request = _request()
    key = "planning-key-test-1"

    created, reused = repository.create(
        key, {**request.model_dump(mode="json"), "server_id": "forged-client-server"}
    )

    assert reused is False
    public = created.as_dict()
    assert set(public) == {
        "schema_version", "request_id", "job_id", "status", "server_id", "request_hash",
        "request_summary", "planning_run_id", "trip_id", "trip_version_id", "version_no",
        "result_available", "error_code", "created_at", "updated_at", "started_at", "finished_at",
    }
    assert public["schema_version"] == 1
    assert public["request_id"] == created.request_id
    assert public["job_id"] == created.job_id
    assert public["status"] == "queued"
    assert public["server_id"] == server_id
    assert public["server_id"] != "forged-client-server"
    assert public["request_hash"] == planning_request_hash(request)
    assert public["request_summary"] == planning_request_summary(request)
    assert public["planning_run_id"] is None
    assert public["trip_id"] is None
    assert public["trip_version_id"] is None
    assert public["version_no"] is None
    assert public["result_available"] is False
    assert public["error_code"] is None
    assert public["started_at"] is None
    assert public["finished_at"] is None
    assert key not in json.dumps(public, ensure_ascii=False)
    assert request.free_text_input not in json.dumps(public, ensure_ascii=False)
    assert "free_text_input" not in public["request_summary"]
    assert "server_id" not in public["request_summary"]

    with closing(database.connect()) as connection:
        stored = connection.execute(
            "SELECT * FROM planning_requests WHERE id=?", (created.request_id,)
        ).fetchone()
        job = connection.execute("SELECT * FROM jobs WHERE id=?", (created.job_id,)).fetchone()
        assert stored is not None and job is not None
        assert stored["idempotency_key_hash"] == hashlib.sha256(key.encode("utf-8")).hexdigest()
        assert stored["request_hash"] == planning_request_hash(request)
        assert json.loads(stored["request_summary_json"]) == planning_request_summary(request)
        assert json.loads(stored["private_request_json"]) == request.model_dump(mode="json")
        assert len(stored["private_request_json"].encode("utf-8")) <= MAX_PLANNING_REQUEST_BYTES
        assert stored["job_id"] == job["id"] == created.job_id
        assert job["target_kind"] == "planning_request"
        assert job["target_id"] == created.request_id
        assert job["job_type"] == "trip_plan"
        assert job["status"] == "queued"
        assert job["max_attempts"] == 1
        assert key not in json.dumps(dict(stored), ensure_ascii=False)

    replay, was_reused = repository.create(key, {
        **request.model_dump(mode="json"),
        "ignored_extra_field": "not part of normalized TripRequest",
    })
    assert was_reused is True
    assert replay.as_dict() == created.as_dict()

    with pytest.raises(PlanningRequestError) as conflict:
        repository.create(key, _request(free_text_input="完全不同的请求"))
    assert conflict.value.code == "idempotency_conflict"
    assert repository.get_by_key(key).request_id == created.request_id
    assert repository.get_by_key("another-planning-key") is None
    with closing(database.connect()) as connection:
        assert connection.execute("SELECT COUNT(*) FROM planning_requests").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1


def test_create_samples_persistence_time_only_after_begin_immediate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = _database(tmp_path)
    repository = PlanningRequestRepository(
        database, server_id=ServerIdentityRepository(database).get_or_create()
    )
    blocker = database.connect()
    blocker.execute("BEGIN IMMEDIATE")
    transaction_entered = threading.Event()
    allow_begin = threading.Event()
    clock_sampled = threading.Event()
    worker_errors: list[BaseException] = []
    created = []
    original_transaction = database.transaction

    @contextmanager
    def hold_before_begin():
        transaction_entered.set()
        assert allow_begin.wait(2), "test did not release transaction barrier"
        with original_transaction() as connection:
            yield connection

    def observed_now() -> datetime:
        clock_sampled.set()
        return datetime.now(timezone.utc)

    monkeypatch.setattr(database, "transaction", hold_before_begin)
    monkeypatch.setattr(planning_request_repository_module, "_utc_now", observed_now)

    def create_request() -> None:
        try:
            created.append(repository.create("planning-create-lock-time", _request()))
        except BaseException as exc:
            worker_errors.append(exc)

    thread = threading.Thread(target=create_request, daemon=True)
    thread.start()
    try:
        assert transaction_entered.wait(1)
        assert not clock_sampled.wait(0.1), "timestamp was sampled before BEGIN IMMEDIATE"
        allow_begin.set()
        time.sleep(0.1)
        assert not clock_sampled.is_set(), "timestamp was sampled while BEGIN IMMEDIATE waited"
        released_at = datetime.now(timezone.utc)
        blocker.commit()
        thread.join(timeout=3)
        assert not thread.is_alive()
    finally:
        allow_begin.set()
        if blocker.in_transaction:
            blocker.rollback()
        blocker.close()
        thread.join(timeout=3)

    assert worker_errors == []
    assert clock_sampled.is_set()
    snapshot, reused = created[0]
    assert reused is False
    assert datetime.fromisoformat(snapshot.created_at) >= released_at


def test_request_limit_is_exact_utf8_bytes_and_failure_writes_nothing(tmp_path: Path) -> None:
    database = _database(tmp_path)
    repository = PlanningRequestRepository(database, server_id="server-identity-test")
    base = _request(free_text_input="")
    base_json = json.dumps(
        base.model_dump(mode="json"), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    remaining = MAX_PLANNING_REQUEST_BYTES - len(base_json.encode("utf-8"))
    filler = "行" * (remaining // len("行".encode("utf-8")))
    filler += "a" * (remaining - len(filler.encode("utf-8")))
    exact_request = _request(free_text_input=filler)
    exact_json = json.dumps(
        exact_request.model_dump(mode="json"),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    assert len(exact_json.encode("utf-8")) == MAX_PLANNING_REQUEST_BYTES

    accepted, _ = repository.create("planning-key-exact", exact_request)
    assert accepted.request_id

    with pytest.raises(PlanningRequestError) as too_large:
        repository.create("planning-key-oversize", _request(free_text_input=filler + "x"))
    assert too_large.value.code == "planning_request_too_large"
    with pytest.raises(PlanningRequestError) as invalid_key:
        repository.create("bad key", _request())
    assert invalid_key.value.code == "invalid_idempotency_key"
    with closing(database.connect()) as connection:
        assert connection.execute("SELECT COUNT(*) FROM planning_requests").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1


def test_request_job_pair_rolls_back_together_when_enqueue_fails(tmp_path: Path, monkeypatch) -> None:
    database = _database(tmp_path)
    repository = PlanningRequestRepository(database, server_id="server-identity-test")

    def fail_enqueue(*_args, **_kwargs):
        raise RuntimeError("simulated job insert failure")

    monkeypatch.setattr(repository.jobs, "enqueue_in_connection", fail_enqueue)
    with pytest.raises(RuntimeError, match="simulated job insert failure"):
        repository.create("planning-key-atomic", _request())

    with closing(database.connect()) as connection:
        assert connection.execute("SELECT COUNT(*) FROM planning_requests").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


def test_job_state_is_authoritative_and_terminal_key_is_a_tombstone(tmp_path: Path) -> None:
    database = _database(tmp_path)
    repository = PlanningRequestRepository(database, server_id="server-identity-test")
    request = _request()
    key = "planning-key-terminal"
    initial, _ = repository.create(key, request)

    with database.transaction() as connection:
        connection.execute("UPDATE jobs SET status='leased' WHERE id=?", (initial.job_id,))
    assert repository.get(initial.request_id).status == PlanningRequestStatus.RUNNING
    with database.transaction() as connection:
        connection.execute("UPDATE jobs SET status='retry_wait' WHERE id=?", (initial.job_id,))
    assert repository.get(initial.request_id).status == PlanningRequestStatus.QUEUED
    with database.transaction() as connection:
        connection.execute(
            "UPDATE jobs SET status='failed',error_code='planning_interrupted' WHERE id=?",
            (initial.job_id,),
        )
    interrupted = repository.get(initial.request_id)
    assert interrupted.status == PlanningRequestStatus.INTERRUPTED
    assert interrupted.as_dict()["error_code"] == "planning_interrupted"
    with database.transaction() as connection:
        connection.execute(
            "UPDATE jobs SET error_code='lease_expired' WHERE id=?", (initial.job_id,)
        )
    assert repository.get(initial.request_id).status == PlanningRequestStatus.INTERRUPTED

    with database.transaction() as connection:
        connection.execute(
            "UPDATE jobs SET status='cancelled',error_code='unexpected raw cancellation text' WHERE id=?",
            (initial.job_id,),
        )
    cancelled = repository.get(initial.request_id)
    assert cancelled.status == PlanningRequestStatus.CANCELLED
    assert cancelled.as_dict()["error_code"] == "job_cancelled"

    with database.transaction() as connection:
        connection.execute(
            "UPDATE planning_requests SET private_request_json=NULL,finished_at=? WHERE id=?",
            (datetime.now(timezone.utc).isoformat(), initial.request_id),
        )
        connection.execute(
            "UPDATE jobs SET status='succeeded',error_code='unexpected raw provider body' WHERE id=?",
            (initial.job_id,),
        )
    succeeded = repository.get(initial.request_id)
    assert succeeded.status == PlanningRequestStatus.SUCCEEDED
    assert succeeded.as_dict()["error_code"] is None
    assert "unexpected raw provider body" not in json.dumps(succeeded.as_dict())

    replay, reused = repository.create(key, request)
    assert reused is True
    assert replay.request_id == initial.request_id
    assert replay.job_id == initial.job_id
    with closing(database.connect()) as connection:
        assert connection.execute("SELECT COUNT(*) FROM planning_requests").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
        assert connection.execute(
            "SELECT private_request_json FROM planning_requests WHERE id=?", (initial.request_id,)
        ).fetchone()[0] is None


def test_recent_list_is_bounded_and_uses_job_status_projection(tmp_path: Path) -> None:
    database = _database(tmp_path)
    repository = PlanningRequestRepository(database, server_id="server-identity-test")
    for index in range(12):
        repository.create(f"planning-key-list-{index:02d}", _request(free_text_input=str(index)))

    recent = repository.list_recent()
    assert recent["schema_version"] == 1
    assert recent["limit"] == 10
    assert len(recent["requests"]) == 10
    assert all(item["status"] == "queued" for item in recent["requests"])
    assert all("free_text_input" not in item["request_summary"] for item in recent["requests"])
    assert repository.list_recent(limit=20)["limit"] == 20
    with pytest.raises(PlanningRequestError) as invalid_limit:
        repository.list_recent(limit=21)
    assert invalid_limit.value.code == "invalid_limit"


def test_result_reference_uses_bound_immutable_version_not_current_trip_version(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    repository = PlanningRequestRepository(database, server_id="server-identity-test")
    request, _ = repository.create("planning-key-version", _request())
    trip_id = TripRepository(database).save(
        TripPlan(
            city="杭州",
            start_date="2026-11-01",
            end_date="2026-11-02",
            days=[],
            overall_suggestions="step1 isolated version fixture",
        )
    )
    with closing(database.connect()) as connection:
        original = connection.execute(
            "SELECT * FROM trip_versions WHERE trip_id=?", (trip_id,)
        ).fetchone()
        version_one_id = original["id"]

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO jobs(id,target_kind,target_id,job_type,status,attempt_count,max_attempts,available_at,created_at,updated_at) "
            "VALUES('job-wrong-owner','ticket_run','fixture-target','ticket_research','succeeded',1,1,?,?,?)",
            (
                datetime.now(timezone.utc).isoformat(),
                datetime.now(timezone.utc).isoformat(),
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        connection.execute(
            "INSERT INTO planning_runs(id,city,status,call_budget,calls_used,request_hash,request_summary_json,trip_id,trip_version_id,created_at,started_at,finished_at) "
            "VALUES('planning-run-bound','杭州','success',0,0,?,'{}',?,?,?, ?,?)",
            (
                request.request_hash,
                trip_id,
                version_one_id,
                datetime.now(timezone.utc).isoformat(),
                datetime.now(timezone.utc).isoformat(),
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        connection.execute(
            "INSERT INTO trip_versions(id,trip_id,version_no,parent_version_id,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at,created_by_job_id,generation_source,planning_run_id) "
            "VALUES('fixture-bound-v2',?,2,?,?,?,'杭州','2026-11-01','2026-11-02',?,?,'job-wrong-owner','planning','planning-run-bound')",
            (
                trip_id,
                version_one_id,
                original["plan_schema_version"],
                "fixture-current-hash",
                original["plan_json"],
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        connection.execute(
            "UPDATE planning_runs SET trip_version_id='fixture-bound-v2' WHERE id='planning-run-bound'"
        )
        connection.execute(
            "UPDATE trips SET current_version_id='fixture-bound-v2' WHERE id=?", (trip_id,)
        )
        connection.execute(
            "UPDATE planning_requests SET trip_id=?,trip_version_id='fixture-bound-v2',private_request_json=NULL WHERE id=?",
            (trip_id, request.request_id),
        )
        connection.execute(
            "UPDATE jobs SET status='leased' WHERE id=?",
            (request.job_id,),
        )

    snapshot = repository.get(request.request_id)
    assert snapshot is not None
    assert snapshot.status == PlanningRequestStatus.RUNNING
    assert snapshot.trip_id == trip_id
    assert snapshot.trip_version_id == "fixture-bound-v2"
    assert snapshot.version_no is None
    assert snapshot.result_available is False

    with database.transaction() as connection:
        connection.execute(
            "UPDATE jobs SET status='succeeded' WHERE id=?", (request.job_id,)
        )
    # A succeeded job is still not readable when the immutable version does
    # not name the producing job, even if the request points at an existing
    # version and the planning run is present.
    assert repository.get(request.request_id).result_available is False

    with database.transaction() as connection:
        connection.execute(
            "UPDATE trip_versions SET created_by_job_id=? WHERE id='fixture-bound-v2'",
            (request.job_id,),
        )
    # Correct job ownership is not sufficient without the exact run binding.
    assert repository.get(request.request_id).result_available is False

    with database.transaction() as connection:
        connection.execute(
            "UPDATE planning_requests SET planning_run_id='planning-run-bound' WHERE id=?",
            (request.request_id,),
        )
        connection.execute(
            "INSERT INTO trip_versions(id,trip_id,version_no,parent_version_id,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at,generation_source) "
            "VALUES('fixture-current-v3',?,3,'fixture-bound-v2',1,'fixture-v3-hash','杭州','2026-11-01','2026-11-02',?,'2026-10-24T00:00:00+00:00','legacy')",
            (trip_id, original["plan_json"]),
        )
        connection.execute(
            "UPDATE trips SET current_version_id='fixture-current-v3' WHERE id=?", (trip_id,)
        )

    snapshot = repository.get(request.request_id)
    assert snapshot is not None
    assert snapshot.status == PlanningRequestStatus.SUCCEEDED
    assert snapshot.trip_id == trip_id
    assert snapshot.trip_version_id == "fixture-bound-v2"
    assert snapshot.version_no == 2
    assert snapshot.result_available is True
    assert snapshot.as_dict()["error_code"] is None
