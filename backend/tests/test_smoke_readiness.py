import sqlite3
import json

from app.models.schemas import TripPlan
from scripts.smoke_readiness import _select_audit, _redacted_plan


def _db():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript("""
      CREATE TABLE trips(id TEXT PRIMARY KEY, current_version_id TEXT);
      CREATE TABLE audit_runs(id TEXT PRIMARY KEY, trip_id TEXT, trip_version_id TEXT,
        status TEXT, created_at TEXT);
    """)
    return db


def test_select_prefers_current_compatible_audit():
    db = _db()
    db.execute("INSERT INTO trips VALUES ('t','v2')")
    db.execute("INSERT INTO audit_runs VALUES ('old','t','v1','completed','2026-08-23')")
    db.execute("INSERT INTO audit_runs VALUES ('current','t','v2','partial','2026-08-22')")
    row, current = _select_audit(db, None)
    assert row["id"] == "current" and current is True


def test_select_falls_back_to_latest_historical_audit():
    db = _db()
    db.execute("INSERT INTO trips VALUES ('t','v2')")
    db.execute("INSERT INTO audit_runs VALUES ('oldest','t','v1','completed','2026-08-21')")
    db.execute("INSERT INTO audit_runs VALUES ('latest','t','v1','partial','2026-08-23')")
    row, current = _select_audit(db, None)
    assert row["id"] == "latest" and current is False


def test_select_reports_no_audit():
    row, current = _select_audit(_db(), None)
    assert row is None and current is False


def test_redacted_minimum_is_a_valid_trip_plan():
    raw = {"city": "测试", "start_date": "2026-01-01", "end_date": "2026-01-01",
           "days": [{"date": "2026-01-01", "day_index": 1, "transportation": "公共交通",
                     "accommodation": "", "attractions": [{"name": "地点", "location": {"longitude": 1, "latitude": 2}, "visit_duration": 30}]}],
           "overall_suggestions": ""}
    plan = TripPlan.model_validate(json.loads(_redacted_plan(json.dumps(raw))))
    assert plan.days[0].attractions[0].name.startswith("attraction-")


def test_preserved_plan_is_not_reduced_for_real_audit():
    raw = {"city": "测试", "start_date": "2026-01-01", "end_date": "2026-01-01", "days": [], "overall_suggestions": ""}
    assert _redacted_plan(json.dumps(raw), preserve_names=True) == json.dumps(raw)
