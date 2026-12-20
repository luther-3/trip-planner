from io import BytesIO
from pathlib import Path

from PIL import Image
import pytest

from app.db import Database
from app.repositories.knowledge_item_repository import KnowledgeItemRepository
from app.storage.knowledge_storage import ImageUpload, KnowledgeStorage, KnowledgeStorageError


def image_bytes(image_format: str, size: tuple[int, int] = (8, 6)) -> bytes:
    stream = BytesIO()
    Image.new("RGB", size, "red").save(stream, format=image_format)
    return stream.getvalue()


def repository(tmp_path: Path, **overrides) -> tuple[Database, KnowledgeItemRepository]:
    database = Database(tmp_path)
    database.initialize()
    storage = KnowledgeStorage(
        tmp_path,
        max_bytes=overrides.get("max_bytes", 10 * 1024 * 1024),
        max_count=overrides.get("max_count", 4),
        max_pixels=overrides.get("max_pixels", 25_000_000),
        quota_bytes=overrides.get("quota_bytes", 2 * 1024 * 1024 * 1024),
    )
    return database, KnowledgeItemRepository(database, storage)


@pytest.mark.parametrize(
    ("image_format", "mime_type"),
    [("JPEG", "image/jpeg"), ("PNG", "image/png"), ("WEBP", "image/webp")],
)
def test_supported_images_are_decoded_and_stored(
    tmp_path: Path, image_format: str, mime_type: str
) -> None:
    database, repo = repository(tmp_path)
    created = repo.create_images([ImageUpload(image_bytes(image_format), mime_type)])
    with database.connect() as connection:
        asset = connection.execute(
            "SELECT * FROM knowledge_assets WHERE item_id = ?", (created.item_id,)
        ).fetchone()
    assert asset["mime_type"] == mime_type
    assert asset["pixel_width"] == 8
    assert (tmp_path / "knowledge-assets" / asset["relative_path"]).is_file()


def test_duplicate_is_reported_but_stored_as_separate_item(tmp_path: Path) -> None:
    database, repo = repository(tmp_path)
    first = repo.create_text("西湖边适合傍晚散步")
    second = repo.create_text("西湖边适合傍晚散步")
    assert first.duplicate is False
    assert second.duplicate is True
    assert first.item_id != second.item_id
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM knowledge_items").fetchone()[0] == 2


@pytest.mark.parametrize(
    ("upload", "overrides", "code"),
    [
        (ImageUpload(b"not-an-image", "image/png"), {}, "image_invalid"),
        (ImageUpload(image_bytes("PNG"), "image/jpeg"), {}, "image_mime_mismatch"),
        (ImageUpload(image_bytes("PNG", (20, 20)), "image/png"), {"max_pixels": 100}, "image_pixels_exceeded"),
        (ImageUpload(image_bytes("PNG"), "image/png"), {"max_bytes": 10}, "image_too_large"),
    ],
)
def test_invalid_images_leave_no_database_or_files(
    tmp_path: Path, upload: ImageUpload, overrides: dict, code: str
) -> None:
    database, repo = repository(tmp_path, **overrides)
    with pytest.raises(KnowledgeStorageError) as error:
        repo.create_images([upload])
    assert error.value.code == code
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM knowledge_items").fetchone()[0] == 0
    assert not list((tmp_path / "knowledge-assets").rglob("*")) if (tmp_path / "knowledge-assets").exists() else True


def test_fifth_image_and_quota_are_rejected_atomically(tmp_path: Path) -> None:
    content = image_bytes("PNG")
    database, repo = repository(tmp_path, quota_bytes=len(content) - 1)
    with pytest.raises(KnowledgeStorageError, match="存储空间"):
        repo.create_images([ImageUpload(content, "image/png")])
    with pytest.raises(KnowledgeStorageError, match="最多上传"):
        repo.create_images([ImageUpload(content, "image/png")] * 5)
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM knowledge_items").fetchone()[0] == 0


def test_client_filename_never_participates_in_storage_path(tmp_path: Path) -> None:
    database, repo = repository(tmp_path)
    created = repo.create_images([ImageUpload(image_bytes("PNG"), "image/png")])
    with database.connect() as connection:
        relative_path = connection.execute(
            "SELECT relative_path FROM knowledge_assets WHERE item_id = ?", (created.item_id,)
        ).fetchone()[0]
    resolved = (tmp_path / "knowledge-assets" / relative_path).resolve()
    assert resolved.is_relative_to((tmp_path / "knowledge-assets").resolve())


def test_database_failure_after_file_finalize_removes_orphan_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database, repo = repository(tmp_path)

    def fail_insert(*_args, **_kwargs) -> None:
        raise RuntimeError("simulated database failure")

    monkeypatch.setattr(repo, "_insert_item", fail_insert)
    with pytest.raises(RuntimeError, match="simulated"):
        repo.create_images([ImageUpload(image_bytes("PNG"), "image/png")])
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM knowledge_items").fetchone()[0] == 0
    asset_root = tmp_path / "knowledge-assets"
    assert not asset_root.exists() or not list(asset_root.rglob("*"))
