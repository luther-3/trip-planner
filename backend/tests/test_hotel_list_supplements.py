from datetime import datetime, timezone

from app.storage.image_storage import ImageUpload
from test_hotel_list_storage import png, setup


def test_supplement_is_bound_to_open_issue_and_only_adds_pending_local_slices(tmp_path) -> None:
    database, _storage, repository, context = setup(tmp_path)
    batch_id = repository.create_images("session", [ImageUpload(png(), "image/png")], context=context, source_platform="ctrip", captured_at=datetime.now(timezone.utc))
    with database.connect() as connection: slice_id = connection.execute("SELECT id FROM hotel_list_slices LIMIT 1").fetchone()[0]
    repository.save_processing_failure(batch_id, "slice", slice_id, "ocr_timeout")
    with database.connect() as connection:
        issue_id = connection.execute("SELECT id FROM hotel_list_issues WHERE status='open'").fetchone()[0]
        old_slices = connection.execute("SELECT COUNT(*) FROM hotel_list_slices").fetchone()[0]
    asset_id = repository.add_supplement(issue_id, ImageUpload(png(800,900), "image/png"))
    with database.connect() as connection:
        assert connection.execute("SELECT role FROM hotel_list_assets WHERE id=?", (asset_id,)).fetchone()[0] == "supplement"
        assert connection.execute("SELECT COUNT(*) FROM hotel_list_supplements WHERE issue_id=?", (issue_id,)).fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM hotel_list_slices").fetchone()[0] == old_slices + 1
        assert connection.execute("SELECT COUNT(*) FROM hotel_list_slices WHERE asset_id=? AND status='pending'", (asset_id,)).fetchone()[0] == 1
