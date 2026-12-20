"""Create/read an isolated D1 packaging dataset; never used by the app bundle."""

from __future__ import annotations

import argparse
from contextlib import closing
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import sys

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
BACKEND_ROOT = REPOSITORY_ROOT / "backend"
sys.path.insert(0, str(BACKEND_ROOT))

from PIL import Image

from app.db import Database, LATEST_SCHEMA_VERSION
from app.models.knowledge import JobType
from app.models.schemas import TripPlan
from app.repositories.job_repository import JobRepository
from app.repositories.knowledge_item_repository import KnowledgeItemRepository
from app.repositories.server_identity_repository import ServerIdentityRepository
from app.repositories.trip_repository import TripRepository
from app.storage.knowledge_storage import ImageUpload, KnowledgeStorage


TEXT_VALUE = "D1 packaged upgrade fixture: West Lake evening walk"
CITY_VALUE = "杭州"
SAFE_FIXTURE_ERROR_CODES = frozenset({
    "data_dir_must_be_absolute",
    "data_dir_missing",
    "database_missing",
    "server_identity_missing",
    "database_integrity_failed",
    "qa_fixture_failed",
    "qa_fixture_has_active_jobs",
    "qa_fixture_image_missing",
    "qa_fixture_image_path_invalid",
    "qa_fixture_image_hash_mismatch",
    "qa_fixture_job_cancel_failed",
    "qa_fixture_job_state_invalid",
    "qa_fixture_trip_missing",
    "qa_fixture_text_missing",
})


def _fixture_job_state(
    database: Database,
    expected_items: dict[str, tuple[str, str, str, bool, str]],
    *,
    expected_active_count: int = 0,
) -> list[dict[str, str | bool]]:
    if not expected_items:
        return []
    placeholders = ",".join("?" for _ in expected_items)
    with closing(database.connect()) as connection:
        rows = connection.execute(
            f"""SELECT j.id,j.target_kind,j.target_id,j.job_type,j.status,j.cancel_requested,
                       i.input_type
                FROM jobs j JOIN knowledge_items i ON i.id=j.target_id
                WHERE j.id IN ({placeholders}) ORDER BY j.job_type""",
            tuple(expected_items),
        ).fetchall()
        active_count = int(connection.execute(
            "SELECT COUNT(*) FROM jobs WHERE status IN ('queued','leased','retry_wait')"
        ).fetchone()[0])

    actual = [
        {
            "job_id": str(row["id"]),
            "target_kind": str(row["target_kind"]),
            "target_id": str(row["target_id"]),
            "job_type": str(row["job_type"]),
            "status": str(row["status"]),
            "cancel_requested": bool(row["cancel_requested"]),
            "input_type": str(row["input_type"]),
        }
        for row in rows
    ]
    expected = sorted(
        (
            {
                "job_id": job_id,
                "target_kind": "knowledge_item",
                "target_id": item_id,
                "job_type": job_type,
                "status": status,
                "cancel_requested": cancel_requested,
                "input_type": input_type,
            }
            for job_id, (item_id, job_type, status, cancel_requested, input_type) in expected_items.items()
        ),
        key=lambda item: item["job_type"],
    )
    if actual != expected or active_count != expected_active_count:
        raise ValueError("qa_fixture_job_state_invalid")
    return [
        {
            "job_type": item["job_type"],
            "status": item["status"],
            "cancel_requested": item["cancel_requested"],
            "input_type": item["input_type"],
        }
        for item in actual
    ]


def _require_existing_database(data_dir: Path) -> Path:
    if not data_dir.is_absolute():
        raise ValueError("data_dir_must_be_absolute")
    resolved = data_dir.resolve(strict=True)
    if not resolved.is_dir():
        raise ValueError("data_dir_missing")
    database_path = resolved / "trip_planner.sqlite3"
    if not database_path.is_file():
        raise ValueError("database_missing")
    return resolved


def _small_png() -> bytes:
    image = Image.new("RGB", (4, 4), (214, 74, 68))
    stream = BytesIO()
    image.save(stream, format="PNG")
    return stream.getvalue()


def _database_state(database: Database, data_dir: Path) -> dict[str, object]:
    with closing(database.connect()) as connection:
        identity_row = connection.execute("SELECT server_id FROM server_identity WHERE id=1").fetchone()
        schema_version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        foreign_keys = connection.execute("PRAGMA foreign_key_check").fetchall()
        schema_rows = [
            list(row) for row in connection.execute(
                "SELECT type,name,tbl_name,sql FROM sqlite_master "
                "WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name"
            )
        ]
        logical_dump = list(connection.iterdump())
        domain_dump = [
            line for line in logical_dump
            if not line.startswith('INSERT INTO "sessions" ')
            and not line.startswith('INSERT INTO sessions ')
        ]
        session_rows = int(connection.execute("SELECT COUNT(*) FROM sessions").fetchone()[0])
    if identity_row is None:
        raise ValueError("server_identity_missing")
    if integrity != "ok" or foreign_keys:
        raise ValueError("database_integrity_failed")
    return {
        "server_identity": str(identity_row["server_id"]),
        "schema_version": schema_version,
        "latest_schema_version": LATEST_SCHEMA_VERSION,
        "integrity": integrity,
        "foreign_key_violations": len(foreign_keys),
        "data_dir": str(data_dir),
        "schema_sha256": sha256(json.dumps(schema_rows, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest(),
        "logical_sha256": sha256("\n".join(logical_dump).encode("utf-8")).hexdigest(),
        "domain_sha256": sha256("\n".join(domain_dump).encode("utf-8")).hexdigest(),
        "session_rows": session_rows,
    }


def seed(data_dir: Path) -> dict[str, object]:
    resolved = _require_existing_database(data_dir)
    database = Database(resolved)
    database.initialize()
    with closing(database.connect()) as connection:
        active_jobs = int(connection.execute(
            "SELECT COUNT(*) FROM jobs WHERE status IN ('queued','leased','retry_wait')"
        ).fetchone()[0])
    if active_jobs:
        raise ValueError("qa_fixture_has_active_jobs")

    trip_id = TripRepository(database).save(
        TripPlan(
            city=CITY_VALUE,
            start_date="2026-10-01",
            end_date="2026-10-01",
            days=[],
            overall_suggestions="D1 isolated package-replacement sample",
        )
    )

    knowledge_storage = KnowledgeStorage(
        resolved,
        max_bytes=10 * 1024 * 1024,
        max_count=4,
        max_pixels=25_000_000,
        quota_bytes=2 * 1024 * 1024 * 1024,
    )
    knowledge_repository = KnowledgeItemRepository(database, knowledge_storage, job_max_attempts=2)
    text_item = knowledge_repository.create_text(TEXT_VALUE, city_hint=CITY_VALUE)
    png = _small_png()
    image_item = knowledge_repository.create_images([ImageUpload(png, "image/png")])
    expected_jobs = {
        text_item.initial_job_id: (text_item.item_id, "knowledge_extract", "queued", False, "text"),
        image_item.initial_job_id: (image_item.item_id, "knowledge_ocr", "queued", False, "images"),
    }
    _fixture_job_state(database, expected_jobs, expected_active_count=2)
    jobs = JobRepository(database)
    for job_id in expected_jobs:
        if not jobs.request_cancel(job_id):
            raise ValueError("qa_fixture_job_cancel_failed")
    cancelled_jobs = {
        job_id: (item_id, job_type, "cancelled", True, input_type)
        for job_id, (item_id, job_type, _status, _cancel_requested, input_type) in expected_jobs.items()
    }
    job_state = _fixture_job_state(database, cancelled_jobs)
    with closing(database.connect()) as connection:
        asset = connection.execute(
            "SELECT id, relative_path, sha256 FROM knowledge_assets WHERE item_id=? ORDER BY sequence_no LIMIT 1",
            (image_item.item_id,),
        ).fetchone()
        if connection.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('queued','leased','retry_wait')").fetchone()[0]:
            raise ValueError("qa_fixture_has_active_jobs")
    if asset is None:
        raise ValueError("qa_fixture_image_missing")
    asset_path = (resolved / "knowledge-assets" / asset["relative_path"]).resolve(strict=True)
    if not asset_path.is_relative_to((resolved / "knowledge-assets").resolve(strict=True)):
        raise ValueError("qa_fixture_image_path_invalid")
    image_hash = sha256(asset_path.read_bytes()).hexdigest()
    if image_hash != asset["sha256"] or image_hash != sha256(png).hexdigest():
        raise ValueError("qa_fixture_image_hash_mismatch")

    return {
        **_database_state(database, resolved),
        "trip_id": trip_id,
        "text_item_id": text_item.item_id,
        "image_item_id": image_item.item_id,
        "image_asset_id": str(asset["id"]),
        "image_sha256": image_hash,
        "trip_city": CITY_VALUE,
        "text_present": True,
        "jobs": job_state,
        "active_job_count": 0,
    }


def inspect(data_dir: Path, *, trip_id: str, text_item_id: str, image_item_id: str, expected_image_sha256: str) -> dict[str, object]:
    resolved = _require_existing_database(data_dir)
    database = Database(resolved)
    with closing(database.connect()) as connection:
        rows = connection.execute(
            """SELECT j.id,j.target_kind,j.target_id,j.job_type,j.status,j.cancel_requested,
                      i.input_type
               FROM jobs j JOIN knowledge_items i ON i.id=j.target_id
               WHERE j.target_id IN (?,?) ORDER BY j.job_type""",
            (text_item_id, image_item_id),
        ).fetchall()
        active_jobs = int(connection.execute(
            "SELECT COUNT(*) FROM jobs WHERE status IN ('queued','leased','retry_wait')"
        ).fetchone()[0])
    expected_jobs = {
        text_item_id: ("knowledge_extract", "text"),
        image_item_id: ("knowledge_ocr", "images"),
    }
    rows_by_target = {str(row["target_id"]): row for row in rows}
    if len(rows) != 2 or active_jobs != 0:
        raise ValueError("qa_fixture_job_state_invalid")
    for item_id, (expected_type, expected_input_type) in expected_jobs.items():
        row = rows_by_target.get(item_id)
        if (row is None or row["target_kind"] != "knowledge_item"
            or row["job_type"] != expected_type or row["status"] != "cancelled"
            or not row["cancel_requested"] or row["input_type"] != expected_input_type):
            raise ValueError("qa_fixture_job_state_invalid")
    job_state = [
        {
            "job_type": str(row["job_type"]),
            "status": str(row["status"]),
            "cancel_requested": bool(row["cancel_requested"]),
            "input_type": str(row["input_type"]),
        }
        for row in sorted(rows, key=lambda job: str(job["job_type"]))
    ]
    trip = TripRepository(database).get_current_snapshot(trip_id)
    if trip is None:
        raise ValueError("qa_fixture_trip_missing")
    with closing(database.connect()) as connection:
        text_row = connection.execute(
            "SELECT original_text, city_hint FROM knowledge_items WHERE id=? AND input_type='text'",
            (text_item_id,),
        ).fetchone()
        image_row = connection.execute(
            """SELECT a.relative_path,a.sha256 FROM knowledge_assets a
               JOIN knowledge_items i ON i.id=a.item_id
               WHERE i.id=? AND i.input_type='images' ORDER BY a.sequence_no LIMIT 1""",
            (image_item_id,),
        ).fetchone()
        if text_row is None or text_row["original_text"] != TEXT_VALUE or text_row["city_hint"] != CITY_VALUE:
            raise ValueError("qa_fixture_text_missing")
        if image_row is None:
            raise ValueError("qa_fixture_image_missing")
    asset_root = (resolved / "knowledge-assets").resolve(strict=True)
    image_path = (asset_root / image_row["relative_path"]).resolve(strict=True)
    if not image_path.is_relative_to(asset_root):
        raise ValueError("qa_fixture_image_path_invalid")
    image_hash = sha256(image_path.read_bytes()).hexdigest()
    if image_hash != image_row["sha256"] or image_hash != expected_image_sha256:
        raise ValueError("qa_fixture_image_hash_mismatch")
    return {
        **_database_state(database, resolved),
        "trip_id": trip.trip_id,
        "trip_city": trip.plan.city,
        "text_item_id": text_item_id,
        "text_present": True,
        "image_item_id": image_item_id,
        "image_sha256": image_hash,
        "jobs": job_state,
        "active_job_count": active_jobs,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    seed_parser = commands.add_parser("seed")
    seed_parser.add_argument("--data-dir", required=True, type=Path)
    inspect_parser = commands.add_parser("inspect")
    inspect_parser.add_argument("--data-dir", required=True, type=Path)
    inspect_parser.add_argument("--trip-id", required=True)
    inspect_parser.add_argument("--text-item-id", required=True)
    inspect_parser.add_argument("--image-item-id", required=True)
    inspect_parser.add_argument("--image-sha256", required=True)
    args = parser.parse_args()
    try:
        if args.command == "seed":
            result = seed(args.data_dir)
        else:
            result = inspect(
                args.data_dir,
                trip_id=args.trip_id,
                text_item_id=args.text_item_id,
                image_item_id=args.image_item_id,
                expected_image_sha256=args.image_sha256,
            )
    except Exception as exc:
        code = getattr(exc, "code", None)
        if isinstance(exc, ValueError) and str(exc) in SAFE_FIXTURE_ERROR_CODES:
            code = str(exc)
        elif not isinstance(code, str) or code not in SAFE_FIXTURE_ERROR_CODES:
            code = "qa_fixture_failed"
        safe_code = code if isinstance(code, str) and code in SAFE_FIXTURE_ERROR_CODES else "qa_fixture_failed"
        print(json.dumps({"ok": False, "code": safe_code}, separators=(",", ":")))
        return 1
    print(json.dumps({"ok": True, **result}, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
