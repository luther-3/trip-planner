from datetime import date, datetime, timezone
from io import BytesIO
from pathlib import Path

from PIL import Image
import pytest

from app.db import Database
from app.models.hotel_lists import HotelListQueryContext
from app.models.hotels import HotelSearchContext, TransportPreference
from app.repositories.hotel_list_repository import HotelListError, HotelListRepository
from app.services.hotel_image_tiler import HotelImageTiler
from app.storage.hotel_storage import HotelStorage
from app.storage.image_storage import ImageUpload


def png(width=1080, height=2376) -> bytes:
    stream = BytesIO(); Image.new("RGB", (width, height), "white").save(stream, format="PNG")
    return stream.getvalue()


def rotated_jpeg() -> bytes:
    stream = BytesIO()
    image = Image.new("RGB", (20, 40), "white")
    exif = image.getexif(); exif[274] = 6
    image.save(stream, format="JPEG", exif=exif)
    return stream.getvalue()


def setup(tmp_path: Path):
    database = Database(tmp_path); database.initialize()
    session_context = HotelSearchContext(
        check_in_date=date(2026, 9, 1), check_out_date=date(2026, 9, 3), adults=2,
        children=0, rooms=1, currency="CNY", max_total_price_minor=200000,
        transportation=TransportPreference.PUBLIC_TRANSIT, center_preference=True,
    )
    with database.transaction() as connection:
        connection.execute("INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) VALUES('trip',NULL,'now','now',1,'重庆','2026-09-01','2026-09-03','{}')")
        connection.execute("INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) VALUES('version','trip',1,1,'hash','重庆','2026-09-01','2026-09-03','{}','now')")
        connection.execute("UPDATE trips SET current_version_id='version' WHERE id='trip'")
        connection.execute("INSERT INTO hotel_search_sessions(id,trip_id,trip_version_id,trip_version_no,plan_hash,status,transportation,context_json,context_hash,config_snapshot,idempotency_key_hash,request_hash,created_at,updated_at) VALUES('session','trip','version',1,'hash','ready','public_transit',?,'ctx','{}','idem','req','now','now')", (session_context.model_dump_json(),))
    storage = HotelStorage(tmp_path, max_bytes=20_000_000, max_count=3, max_pixels=20_000_000, quota_bytes=100_000_000)
    repository = HotelListRepository(database, storage, HotelImageTiler())
    context = HotelListQueryContext(
        **session_context.model_dump(exclude={"center_preference", "departure"}),
        accepted_area_ids=[], sort_label="智能排序", filter_claims={},
    )
    return database, storage, repository, context


def test_three_images_create_immutable_assets_slices_and_one_shared_job(tmp_path) -> None:
    database, storage, repository, context = setup(tmp_path)
    batch_id = repository.create_images(
        "session", [ImageUpload(png(), "image/png") for _ in range(3)],
        context=context, source_platform="ctrip", captured_at=datetime.now(timezone.utc),
    )
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM hotel_list_assets WHERE batch_id=?", (batch_id,)).fetchone()[0] == 3
        assert connection.execute("SELECT COUNT(*) FROM hotel_list_slices WHERE batch_id=?", (batch_id,)).fetchone()[0] == 6
        assert connection.execute("SELECT COUNT(*) FROM jobs WHERE target_id=? AND job_type='hotel_list_process'", (batch_id,)).fetchone()[0] == 1
        slice_id = connection.execute("SELECT id FROM hotel_list_slices WHERE batch_id=? LIMIT 1", (batch_id,)).fetchone()[0]
    assert repository.rebuild_slice(slice_id).startswith(b"\x89PNG")
    assert (storage.root / batch_id).is_dir()


def test_context_mismatch_and_fourth_image_fail_without_files_or_rows(tmp_path) -> None:
    database, storage, repository, context = setup(tmp_path)
    mismatch = context.model_copy(update={"adults": 3})
    with pytest.raises(HotelListError, match="不一致"):
        repository.create_images("session", [ImageUpload(png(), "image/png")], context=mismatch, source_platform="ctrip", captured_at=datetime.now(timezone.utc))
    with pytest.raises(ValueError, match="最多"):
        repository.create_images("session", [ImageUpload(png(), "image/png") for _ in range(4)], context=context, source_platform="ctrip", captured_at=datetime.now(timezone.utc))
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM hotel_list_batches").fetchone()[0] == 0
    assert not storage.root.exists() or not any(storage.root.iterdir())


def test_database_failure_cleans_finalized_asset_directory(tmp_path, monkeypatch) -> None:
    _database, storage, repository, context = setup(tmp_path)
    monkeypatch.setattr(repository.jobs, "enqueue_in_connection", lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError, match="boom"):
        repository.create_images("session", [ImageUpload(png(), "image/png")], context=context, source_platform="ctrip", captured_at=datetime.now(timezone.utc))
    assert not storage.root.exists() or not any(storage.root.iterdir())


def test_list_storage_normalizes_exif_orientation_without_mutating_upload(tmp_path) -> None:
    _database, storage, _repository, _context = setup(tmp_path)
    original = rotated_jpeg()
    validated = storage.validate_list_uploads([ImageUpload(original, "image/jpeg")])[0]
    assert (validated.pixel_width, validated.pixel_height) == (40, 20)
    assert original != validated.content
