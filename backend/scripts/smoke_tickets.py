"""Offline, redacted ticket smoke over a copied local Trip/Audit database."""
from __future__ import annotations
import argparse, gc, json, sqlite3, sys, tempfile, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.db import Database
from app.repositories.ticket_repository import TicketRepository
from app.services.ticket_pipeline import TicketResearchPipeline


class SmokeDatabase(Database):
    """Track read connections because sqlite3 context managers do not close."""
    def __init__(self, data_dir):
        super().__init__(data_dir); self._smoke_connections = []
    def connect(self):
        connection = super().connect(); self._smoke_connections.append(connection); return connection
    def close_all(self):
        for connection in self._smoke_connections:
            try: connection.close()
            except Exception: pass
        self._smoke_connections.clear()


def main() -> int:
    parser = argparse.ArgumentParser(); parser.add_argument("--data-dir", type=Path, default=Path(__file__).resolve().parents[1] / "data"); args = parser.parse_args()
    started = time.monotonic(); source_path = args.data_dir / "trip_planner.sqlite3"
    if not source_path.exists():
        print(json.dumps({"status": "no_database", "network": "none"})); return 2
    with tempfile.TemporaryDirectory(prefix="ticket-smoke-") as isolated:
        dest = Path(isolated) / "trip_planner.sqlite3"
        source = sqlite3.connect(f"file:{source_path.resolve().as_posix()}?mode=ro", uri=True)
        target = sqlite3.connect(dest); source.backup(target); target.close(); source.close()
        db = SmokeDatabase(Path(isolated)); db.path = dest
        db.initialize()
        with db.connect() as c:
            row = c.execute("SELECT t.id,t.current_version_id,a.id AS audit_id,a.status FROM trips t LEFT JOIN audit_runs a ON a.trip_id=t.id AND a.trip_version_id=t.current_version_id AND a.status IN ('completed','partial') WHERE t.current_version_id IS NOT NULL ORDER BY a.created_at DESC LIMIT 1").fetchone()
        if row is None:
            print(json.dumps({"status": "no_trip", "network": "none"})); return 2
        repo = TicketRepository(db); run, _ = repo.create_run(row["id"], idempotency_key="ticket-smoke", request={"offline": True}, audit_run_id=row["audit_id"], config={"timezone": "Asia/Shanghai"})
        result = TicketResearchPipeline(repo).run(run["id"]); detail = repo.get_detail(run["id"]) or {}
        items = detail.get("items", []); statuses = {value: sum(item.get("status") == value for item in items) for value in ("confirmed", "unknown", "conflict", "unavailable")}
        actions = sum(1 for item in items if item.get("requirement") in {"unknown", "conflict"} or item.get("real_name_status") == "required")
        print(json.dumps({"status": result.get("status"), "network": "none", "audit_status": row["status"], "item_count": len(items), "item_status": statuses, "action_count": actions, "official_open_count": sum(bool(item.get("official_open_at")) for item in items), "official_deadline_count": sum(bool(item.get("official_deadline")) for item in items), "suggested_count": sum(bool(item.get("suggested_check_at")) for item in items), "issue_count": len(detail.get("issues", [])), "elapsed_ms": int((time.monotonic() - started) * 1000)}))
        db.close_all()
        gc.collect()
    return 0 if result.get("status") in {"ready", "partial"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
