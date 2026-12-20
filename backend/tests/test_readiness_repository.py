import pytest

from app.db import Database
from app.repositories.readiness_repository import ReadinessConflictError, ReadinessRepository


def _seed(tmp_path):
    db = Database(tmp_path); db.initialize()
    with db.transaction() as c:
        c.execute("INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) VALUES('t','v','now','now',1,'x','2026-01-01','2026-01-02','{}')")
        c.execute("INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) VALUES('v','t',1,1,'h','x','2026-01-01','2026-01-02','{}','now')")
    return db


def test_idempotent_run_manual_action_event_and_override(tmp_path):
    repo = ReadinessRepository(_seed(tmp_path))
    run, replay = repo.create_run("t", expected_trip_version_id="v", idempotency_key="k", request={"v": 1})
    assert not replay and run["status"] == "queued"
    same, replay = repo.create_run("t", expected_trip_version_id="v", idempotency_key="k", request={"v": 1})
    assert replay and same["id"] == run["id"]
    action = repo.create_manual_action(run["id"], title="带证件", description="检查材料", idempotency_key="m")
    assert action["origin"] == "user"
    assert repo.append_event(action["id"], event_type="complete", idempotency_key="e")
    assert not repo.append_event(action["id"], event_type="complete", idempotency_key="e")
    assert repo.append_override(action["id"], patch={"display_title": "带好证件", "user_note": "护照"}, idempotency_key="o")
    detail = repo.get_detail(run["id"])
    assert detail["actions"][0]["progress"] == "completed"
    assert detail["actions"][0]["title"] == "带好证件"
    assert detail["actions"][0]["severity"] == "info"


def test_new_trip_version_marks_prior_run_stale(tmp_path):
    db = _seed(tmp_path); repo = ReadinessRepository(db)
    first, _ = repo.create_run("t", expected_trip_version_id="v", idempotency_key="one")
    with db.transaction() as c:
        c.execute("INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) VALUES('v2','t',2,1,'h2','x','2026-01-02','2026-01-03','{}','now')")
        c.execute("UPDATE trips SET current_version_id='v2' WHERE id='t'")
    second, _ = repo.create_run("t", expected_trip_version_id="v2", idempotency_key="two")
    assert repo.get_run(first["id"])["status"] == "stale"
    assert repo.get_detail(first["id"])["status"] == "stale"
    assert repo.get_run(second["id"])["status"] == "queued"


def test_unguarded_mark_running_keeps_legacy_queued_start_but_cannot_resume(tmp_path):
    repo = ReadinessRepository(_seed(tmp_path))
    run, _ = repo.create_run("t", expected_trip_version_id="v", idempotency_key="one")
    assert repo.mark_running(run["id"])
    assert repo.mark_running(run["id"]) is False


def test_stale_run_rejects_user_writes_and_override_whitelist(tmp_path):
    db = _seed(tmp_path); repo = ReadinessRepository(db)
    run, _ = repo.create_run("t", expected_trip_version_id="v", idempotency_key="one")
    action = repo.create_manual_action(run["id"], title="事项", idempotency_key="m")
    with db.transaction() as c:
        c.execute("UPDATE readiness_runs SET status='stale' WHERE id=?", (run["id"],))
    import pytest
    from app.repositories.readiness_repository import ReadinessConflictError
    with pytest.raises(ReadinessConflictError): repo.append_event(action["id"], event_type="complete", idempotency_key="e")
    with pytest.raises(ReadinessConflictError): repo.append_override(action["id"], patch={"severity": "blocking"}, idempotency_key="o")


def test_current_version_mismatch_rejects_user_writes_even_before_stale_marker(tmp_path):
    db = _seed(tmp_path); repo = ReadinessRepository(db)
    run, _ = repo.create_run("t", expected_trip_version_id="v", idempotency_key="one")
    action = repo.create_manual_action(run["id"], title="manual", idempotency_key="m")
    with db.transaction() as c:
        c.execute("INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) VALUES('v2','t',2,1,'h2','x','2026-01-02','2026-01-03','{}','now')")
        c.execute("UPDATE trips SET current_version_id='v2' WHERE id='t'")
    with pytest.raises(ReadinessConflictError, match="stale_run"):
        repo.append_event(action["id"], event_type="complete", idempotency_key="e")
    with pytest.raises(ReadinessConflictError, match="stale_run"):
        repo.append_override(action["id"], patch={"user_note": "later"}, idempotency_key="o")
    with pytest.raises(ReadinessConflictError, match="stale_run"):
        repo.create_manual_action(run["id"], title="another", idempotency_key="m2")


def test_manual_action_replay_is_idempotent(tmp_path):
    repo = ReadinessRepository(_seed(tmp_path))
    run, _ = repo.create_run("t", expected_trip_version_id="v", idempotency_key="one")
    first = repo.create_manual_action(run["id"], title="manual", description="desc", idempotency_key="m")
    second = repo.create_manual_action(run["id"], title="manual", description="desc", idempotency_key="m")
    assert second["id"] == first["id"]


def test_override_idempotency_rejects_reused_key_with_different_request(tmp_path):
    from app.repositories.readiness_repository import ReadinessConflictError
    db = _seed(tmp_path); repo = ReadinessRepository(db)
    run, _ = repo.create_run("t", expected_trip_version_id="v", idempotency_key="one")
    action = repo.create_manual_action(run["id"], title="manual", idempotency_key="m")
    assert repo.append_override(action["id"], patch={"user_note": "one"}, idempotency_key="o")
    with pytest.raises(ReadinessConflictError, match="idempotency_conflict"):
        repo.append_override(action["id"], patch={"user_note": "two"}, idempotency_key="o")
