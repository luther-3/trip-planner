import asyncio
from contextlib import closing
from datetime import date
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app.api.main import create_app
from app.config import Settings
from app.models.jobs import JobType
from app.models.planning import PlanningResult, PlanningRunStatus
from app.models.schemas import Attraction, DayPlan, Location, Meal, TripPlan, TripRequest
from app.repositories.trip_repository import TripRepository


ORIGIN = {"Origin": "http://testserver"}
MAX_REQUEST_BYTES = 32 * 1024


def _request(**overrides) -> dict[str, object]:
    payload: dict[str, object] = {
        "city": "杭州",
        "start_date": "2026-11-01",
        "end_date": "2026-11-01",
        "travel_days": 1,
        "transportation": "公共交通",
        "accommodation": "经济型酒店",
        "preferences": ["历史文化"],
        "free_text_input": "这段自由文本不能进入公开请求列表",
    }
    payload.update(overrides)
    return payload


def _trip_plan(request: TripRequest, *, suggestions: str = "隔离Fake规划") -> TripPlan:
    plan_date = date.fromisoformat(request.start_date)
    return TripPlan(
        city=request.city,
        start_date=request.start_date,
        end_date=request.end_date,
        days=[
            DayPlan(
                date=plan_date.isoformat(),
                day_index=0,
                description="本地Fake日程",
                transportation=request.transportation,
                accommodation=request.accommodation,
                attractions=[
                    Attraction(
                        name="Fake景点",
                        address="Fake地址",
                        location=Location(longitude=120.1, latitude=30.2),
                        visit_duration=60,
                        description="没有外部Provider事实",
                        poi_id="fake-poi",
                    )
                ],
                meals=[
                    Meal(
                        type="lunch",
                        name="Fake餐厅",
                        description="本餐核验候选不足：内部调度内容不可公开",
                    )
                ],
            )
        ],
        overall_suggestions=suggestions,
    )


class FakePlanner:
    def __init__(self, *, release_event: threading.Event | None = None) -> None:
        self.calls: list[tuple[str, str]] = []
        self.release_event = release_event
        self.entered = threading.Event()
        self.planning_repository = None

    def plan_trip_with_metadata(self, request: TripRequest, *, run_id: str) -> PlanningResult:
        self.calls.append((request.free_text_input or "", run_id))
        self.entered.set()
        if self.release_event is not None and not self.release_event.wait(10):
            raise RuntimeError("test Fake Planner gate timed out")
        return PlanningResult(
            plan=_trip_plan(request),
            run_id=run_id,
            status=PlanningRunStatus.SUCCESS,
            sources=(),
            call_budget=8,
            calls_used=0,
        )


def _app(
    data_dir: Path,
    *,
    planner: FakePlanner | None = None,
    worker_enabled: bool = True,
    mobile_enabled: bool = True,
):
    settings = Settings(
        _env_file=None,
        app_env="test",
        app_access_password="test-password",
        app_data_dir=data_dir,
        mobile_enabled=mobile_enabled,
        job_worker_enabled=worker_enabled,
        knowledge_worker_poll_seconds=0.01,
        knowledge_job_lease_seconds=30,
    )
    app = create_app(settings)
    resolved_planner = planner or FakePlanner()
    app.state.trip_planner_factory_calls = []

    def factory():
        app.state.trip_planner_factory_calls.append(True)
        return resolved_planner

    app.state.trip_planner_factory = factory
    return app


def _login(client: TestClient) -> None:
    response = client.post(
        "/api/auth/login",
        json={"password": "test-password"},
        headers=ORIGIN,
    )
    assert response.status_code == 200


def _assert_no_store(response) -> None:
    assert response.headers.get("cache-control") == "no-store"
    assert response.headers.get("pragma") == "no-cache"


def _wait_for_status(client: TestClient, request_id: str, status: str, timeout: float = 6) -> dict:
    deadline = time.monotonic() + timeout
    latest = None
    while time.monotonic() < deadline:
        response = client.get(f"/api/trip/plan-requests/{request_id}")
        if response.status_code == 200:
            latest = response.json()
            if latest["status"] == status:
                return latest
        time.sleep(0.01)
    pytest.fail(f"planning request did not reach {status}: {latest}")


def _canonical_request_bytes(payload: dict[str, object]) -> bytes:
    request = TripRequest.model_validate(payload)
    return json.dumps(
        request.model_dump(mode="json"),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def test_live_worker_health_and_blocked_shared_dispatch_create_once_then_returns_bound_result(
    tmp_path: Path,
) -> None:
    planner = FakePlanner()
    release_dispatch = threading.Event()
    dispatch_entered = threading.Event()
    app = _app(tmp_path, planner=planner, worker_enabled=True)

    with TestClient(app) as client:
        _login(client)
        worker = app.state.job_worker
        assert worker.is_running is True
        original_handler = worker.dispatcher.handlers[JobType.TRIP_PLAN]

        async def blocked_handler(job):
            dispatch_entered.set()
            released = await asyncio.to_thread(release_dispatch.wait, 6)
            assert released is True
            await original_handler(job)

        worker.dispatcher.register(JobType.TRIP_PLAN, blocked_handler)

        response = client.post(
            "/api/trip/plan-requests",
            json=_request(),
            headers={**ORIGIN, "Idempotency-Key": "api-planning-concurrent-001"},
        )
        assert response.status_code == 202
        created = response.json()
        assert set(created) == {
            "schema_version", "request_id", "job_id", "status", "server_id", "request_hash",
            "request_summary", "planning_run_id", "trip_id", "trip_version_id", "version_no",
            "result_available", "error_code", "created_at", "updated_at", "started_at", "finished_at",
        }
        assert created["schema_version"] == 1
        assert created["status"] in {"queued", "running"}
        assert created["server_id"] == app.state.mobile_server_id
        assert len(created["request_hash"]) == 64
        assert "这段自由文本不能进入公开请求列表" not in response.text
        _assert_no_store(response)
        assert dispatch_entered.wait(3)
        assert planner.calls == [], "the shared worker has not crossed the controlled dispatch gate"
        assert app.state.trip_planner_factory_calls == []

        by_key = client.get(
            "/api/trip/plan-requests/by-key",
            headers={"Idempotency-Key": "api-planning-concurrent-001"},
        )
        assert by_key.status_code == 200
        assert by_key.json()["request_id"] == created["request_id"]
        _assert_no_store(by_key)
        pending_status = client.get(
            f"/api/trip/plan-requests/{created['request_id']}"
        )
        assert pending_status.status_code == 200
        _assert_no_store(pending_status)

        # Concurrent same-key POSTs must resolve to the same durable request/job.
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(
                    client.post,
                    "/api/trip/plan-requests",
                    json=_request(),
                    headers={**ORIGIN, "Idempotency-Key": "api-planning-concurrent-001"},
                )
                for _ in range(2)
            ]
            concurrent = [future.result(timeout=3) for future in futures]
        assert [item.status_code for item in concurrent] == [202, 202]
        for item in concurrent:
            _assert_no_store(item)
        assert {item.json()["request_id"] for item in concurrent} == {created["request_id"]}
        assert {item.json()["job_id"] for item in concurrent} == {created["job_id"]}
        assert planner.calls == []

        conflict = client.post(
            "/api/trip/plan-requests",
            json=_request(free_text_input="different request"),
            headers={**ORIGIN, "Idempotency-Key": "api-planning-concurrent-001"},
        )
        assert conflict.status_code == 409
        assert conflict.json() == {
            "detail": {"error_code": "conflict", "message": "此幂等键已用于不同的规划请求"}
        }
        _assert_no_store(conflict)

        release_dispatch.set()
        succeeded = _wait_for_status(client, created["request_id"], "succeeded")
        assert len(planner.calls) == 1
        assert len(app.state.trip_planner_factory_calls) == 1
        assert succeeded["result_available"] is True
        assert succeeded["planning_run_id"] == planner.calls[0][1]

        replay = client.post(
            "/api/trip/plan-requests",
            json=_request(),
            headers={**ORIGIN, "Idempotency-Key": "api-planning-concurrent-001"},
        )
        assert replay.status_code == 202
        assert replay.json()["request_id"] == created["request_id"]
        assert replay.json()["status"] == "succeeded"
        assert len(planner.calls) == 1

        recent = client.get("/api/trip/plan-requests")
        assert recent.status_code == 200
        _assert_no_store(recent)
        assert recent.json()["limit"] == 10
        assert len(recent.json()["requests"]) == 1
        assert "这段自由文本不能进入公开请求列表" not in recent.text
        assert "free_text_input" not in recent.text

        original_result = client.get(
            f"/api/trip/plan-requests/{created['request_id']}/result"
        )
        assert original_result.status_code == 200
        _assert_no_store(original_result)
        assert original_result.json()["trip_id"] == succeeded["trip_id"]
        assert original_result.json()["planning"]["run_id"] == succeeded["planning_run_id"]
        assert original_result.json()["data"]["overall_suggestions"] == "隔离Fake规划"
        assert "本餐核验候选不足" not in original_result.json()["data"]["days"][0]["meals"][0]["description"]
        assert original_result.json()["hotel_selection"] is None

        # A later immutable child becomes current but does not retarget this request's result.
        original_version = app.state.trip_repository.get_version(
            succeeded["trip_id"], succeeded["trip_version_id"]
        )
        child_plan = original_version.plan.model_copy(
            update={"overall_suggestions": "后续当前版本"}
        )
        child = app.state.trip_repository.create_finalized_child_version(
            succeeded["trip_id"],
            expected_version_id=original_version.version_id,
            expected_plan_hash=original_version.plan_hash,
            plan=child_plan,
            job_id=None,
        )
        assert app.state.trip_repository.get_current_snapshot(succeeded["trip_id"]).version_id == child.version_id
        exact_result = client.get(
            f"/api/trip/plan-requests/{created['request_id']}/result"
        )
        assert exact_result.status_code == 200
        _assert_no_store(exact_result)
        assert exact_result.json()["planning"]["trip_version_id"] == succeeded["trip_version_id"]
        assert exact_result.json()["data"]["overall_suggestions"] == "隔离Fake规划"


def test_plan_request_auth_origin_safe_validation_and_no_store_errors(tmp_path: Path) -> None:
    app = _app(tmp_path, worker_enabled=True, mobile_enabled=True)
    with TestClient(app) as client:
        missing_cookie = client.post(
            "/api/trip/plan-requests",
            content=json.dumps(_request(free_text_input="SECRET-DO-NOT-ECHO")).encode(),
            headers={**ORIGIN, "Content-Type": "application/json", "Idempotency-Key": "api-auth-key-001"},
        )
        assert missing_cookie.status_code == 401
        _assert_no_store(missing_cookie)

        connected = client.post(
            "/api/mobile/connect", json={"password": "test-password"}
        )
        assert connected.status_code == 200
        bearer_only = client.post(
            "/api/trip/plan-requests",
            json=_request(),
            headers={
                **ORIGIN,
                "Authorization": f"Bearer {connected.json()['access_token']}",
                "Idempotency-Key": "api-bearer-key-001",
            },
        )
        assert bearer_only.status_code == 401
        _assert_no_store(bearer_only)

        _login(client)
        cross_origin = client.post(
            "/api/trip/plan-requests",
            json=_request(),
            headers={"Origin": "https://evil.example", "Idempotency-Key": "api-origin-key-001"},
        )
        assert cross_origin.status_code == 403
        _assert_no_store(cross_origin)

        invalid = client.post(
            "/api/trip/plan-requests",
            content=json.dumps(
                _request(start_date="not-a-date", free_text_input="SECRET-DO-NOT-ECHO")
            ).encode("utf-8"),
            headers={**ORIGIN, "Content-Type": "application/json", "Idempotency-Key": "api-invalid-key-001"},
        )
        assert invalid.status_code == 422
        assert invalid.json() == {
            "detail": {"error_code": "invalid", "message": "旅行请求格式无效"}
        }
        assert "SECRET-DO-NOT-ECHO" not in invalid.text
        _assert_no_store(invalid)

        unknown_key = client.get(
            "/api/trip/plan-requests/by-key",
            headers={"Idempotency-Key": "api-missing-key-001"},
        )
        assert unknown_key.status_code == 404
        assert unknown_key.json()["detail"]["error_code"] == "not_found"
        _assert_no_store(unknown_key)

        unknown_id = client.get("/api/trip/plan-requests/not-a-uuid")
        assert unknown_id.status_code == 404
        assert unknown_id.json()["detail"]["error_code"] == "not_found"
        _assert_no_store(unknown_id)

        unknown_result = client.get("/api/trip/plan-requests/not-a-uuid/result")
        assert unknown_result.status_code == 404
        assert unknown_result.json()["detail"]["error_code"] == "not_found"
        _assert_no_store(unknown_result)

        excessive_limit = client.get("/api/trip/plan-requests?limit=" + "9" * 5000)
        assert excessive_limit.status_code == 422
        assert excessive_limit.json()["detail"]["error_code"] == "invalid"
        _assert_no_store(excessive_limit)


def test_worker_disabled_or_stopped_rejects_creation_without_writes(tmp_path: Path) -> None:
    disabled_app = _app(tmp_path / "disabled", worker_enabled=False)
    with TestClient(disabled_app) as client:
        _login(client)
        health = client.get("/health")
        assert health.json()["capabilities"]["trip_plan_async"] is False
        response = client.post(
            "/api/trip/plan-requests",
            json=_request(),
            headers={**ORIGIN, "Idempotency-Key": "api-disabled-key-001"},
        )
        assert response.status_code == 503
        assert response.json() == {
            "detail": {"error_code": "worker_unavailable", "message": "异步规划当前不可用"}
        }
        _assert_no_store(response)
        with closing(disabled_app.state.database.connect()) as connection:
            assert connection.execute("SELECT COUNT(*) FROM planning_requests").fetchone()[0] == 0
            assert connection.execute("SELECT COUNT(*) FROM jobs WHERE job_type='trip_plan'").fetchone()[0] == 0

    stopped_app = _app(tmp_path / "stopped", worker_enabled=True)
    with TestClient(stopped_app) as client:
        _login(client)
        worker = stopped_app.state.job_worker
        assert worker.is_running is True
        assert client.portal.call(worker.stop) is True
        assert worker.is_running is False
        health = client.get("/health")
        assert health.json()["capabilities"]["trip_plan_async"] is False
        response = client.post(
            "/api/trip/plan-requests",
            json=_request(),
            headers={**ORIGIN, "Idempotency-Key": "api-stopped-key-001"},
        )
        assert response.status_code == 503
        _assert_no_store(response)
        with closing(stopped_app.state.database.connect()) as connection:
            assert connection.execute("SELECT COUNT(*) FROM planning_requests").fetchone()[0] == 0


def test_result_not_ready_and_missing_result_are_safe_and_idempotent(tmp_path: Path) -> None:
    release = threading.Event()
    planner = FakePlanner(release_event=release)
    app = _app(tmp_path, planner=planner, worker_enabled=True)
    with TestClient(app) as client:
        _login(client)
        created = client.post(
            "/api/trip/plan-requests",
            json=_request(),
            headers={**ORIGIN, "Idempotency-Key": "api-result-key-001"},
        ).json()
        assert planner.entered.wait(3)
        pending = client.get(
            f"/api/trip/plan-requests/{created['request_id']}/result"
        )
        assert pending.status_code == 409
        assert pending.json()["detail"]["error_code"] == "result_not_ready"
        _assert_no_store(pending)
        release.set()
        succeeded = _wait_for_status(client, created["request_id"], "succeeded")

        with app.state.database.transaction() as connection:
            connection.execute(
                "UPDATE planning_requests SET trip_version_id=NULL WHERE id=?",
                (created["request_id"],),
            )
        missing = client.get(
            f"/api/trip/plan-requests/{created['request_id']}/result"
        )
        assert missing.status_code == 404
        assert missing.json()["detail"]["error_code"] == "result_missing"
        _assert_no_store(missing)

        replay = client.post(
            "/api/trip/plan-requests",
            json=_request(),
            headers={**ORIGIN, "Idempotency-Key": "api-result-key-001"},
        )
        assert replay.status_code == 202
        assert replay.json()["request_id"] == created["request_id"]
        assert replay.json()["status"] == "succeeded"
        assert replay.json()["result_available"] is False
        assert len(planner.calls) == 1
        assert succeeded["trip_version_id"] is not None


def test_request_body_uses_canonical_32kib_limit_not_raw_wire_length(tmp_path: Path) -> None:
    planner = FakePlanner()
    app = _app(tmp_path, planner=planner, worker_enabled=True)
    with TestClient(app) as client:
        _login(client)
        base = _request(free_text_input="")
        base_len = len(_canonical_request_bytes(base))
        remaining = MAX_REQUEST_BYTES - base_len
        filler = "行" * (remaining // len("行".encode("utf-8")))
        filler += "a" * (remaining - len(filler.encode("utf-8")))
        exact = _request(free_text_input=filler)
        assert len(_canonical_request_bytes(exact)) == MAX_REQUEST_BYTES
        escaped_wire = json.dumps(exact, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        assert len(escaped_wire) > MAX_REQUEST_BYTES
        accepted = client.post(
            "/api/trip/plan-requests",
            content=escaped_wire,
            headers={
                **ORIGIN,
                "Content-Type": "application/json",
                "Idempotency-Key": "api-canonical-exact-001",
            },
        )
        assert accepted.status_code == 202
        _assert_no_store(accepted)

        too_large = _request(free_text_input=filler + "a")
        assert len(_canonical_request_bytes(too_large)) == MAX_REQUEST_BYTES + 1
        rejected = client.post(
            "/api/trip/plan-requests",
            json=too_large,
            headers={**ORIGIN, "Idempotency-Key": "api-canonical-large-001"},
        )
        assert rejected.status_code == 413
        assert rejected.json()["detail"]["error_code"] == "too_large"
        _assert_no_store(rejected)

        raw_too_large = client.post(
            "/api/trip/plan-requests",
            content=b"{" + (b" " * (256 * 1024)) + b"}",
            headers={
                **ORIGIN,
                "Content-Type": "application/json",
                "Idempotency-Key": "api-raw-large-001",
            },
        )
        assert raw_too_large.status_code == 413
        assert raw_too_large.json()["detail"]["error_code"] == "too_large"
        _assert_no_store(raw_too_large)


def test_job_worker_is_running_only_for_a_live_unstopped_task(tmp_path: Path) -> None:
    app = _app(tmp_path, worker_enabled=False)
    with TestClient(app) as client:
        worker = app.state.job_worker
        assert worker.is_running is False

        async def completed_task():
            return None

        async def install_completed_task():
            task = asyncio.create_task(completed_task())
            await task
            worker._task = task

        client.portal.call(install_completed_task)
        assert worker.is_running is False

        async def failed_task():
            raise RuntimeError("simulated worker task failure")

        async def install_failed_task():
            task = asyncio.create_task(failed_task())
            try:
                await task
            except RuntimeError:
                pass
            worker._task = task

        client.portal.call(install_failed_task)
        assert worker._stop.is_set() is False
        assert worker.is_running is False


def test_request_creation_waiting_on_sqlite_does_not_block_health_loop(
    tmp_path: Path,
) -> None:
    planner = FakePlanner()
    app = _app(tmp_path, planner=planner, worker_enabled=True)
    create_entered = threading.Event()
    allow_create = threading.Event()

    with TestClient(app) as client:
        _login(client)
        original_repository = app.state.planning_request_repository

        class SignalingRepository:
            def create(self, idempotency_key, payload):
                create_entered.set()
                assert allow_create.wait(5)
                return original_repository.create(idempotency_key, payload)

            def __getattr__(self, name):
                return getattr(original_repository, name)

        app.state.planning_request_repository = SignalingRepository()

        async def post_request():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
                cookies=client.cookies,
            ) as async_client:
                return await async_client.post(
                    "/api/trip/plan-requests",
                    json=_request(),
                    headers={**ORIGIN, "Idempotency-Key": "api-loop-responsive-001"},
                )

        post_future = client.portal.start_task_soon(post_request)
        blocker = None
        try:
            assert create_entered.wait(2), "request did not pass auth and reach the create boundary"
            blocker = app.state.database.connect()
            blocker.execute("BEGIN IMMEDIATE")
            allow_create.set()
            with ThreadPoolExecutor(max_workers=1) as pool:
                health_future = pool.submit(client.get, "/health")
                health = health_future.result(timeout=0.75)
            assert health.status_code == 200
            assert health.json()["capabilities"]["trip_plan_async"] is True
        finally:
            allow_create.set()
            if blocker is not None:
                if blocker.in_transaction:
                    blocker.commit()
                blocker.close()
        response = post_future.result(timeout=5)

        assert response.status_code == 202
        assert planner.entered.wait(3)
