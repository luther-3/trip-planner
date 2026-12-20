from io import BytesIO
from pathlib import Path
import uuid

from PIL import Image
import pytest

from app.storage.hotel_storage import HotelStorage
from app.storage.image_storage import ImageStorage, ImageStorageError, ImageUpload
from app.storage.knowledge_storage import KnowledgeStorage


def png_bytes() -> bytes:
    stream = BytesIO()
    Image.new("RGB", (8, 6), "blue").save(stream, format="PNG")
    return stream.getvalue()


def settings(storage_type, tmp_path: Path):
    return storage_type(
        tmp_path,
        max_bytes=1024,
        max_count=4,
        max_pixels=1000,
        quota_bytes=10_000,
    )


def test_shared_storage_requires_an_explicit_absolute_root(tmp_path: Path) -> None:
    with pytest.raises(ImageStorageError) as error:
        ImageStorage(
            Path("relative"),
            max_bytes=1024,
            max_count=4,
            max_pixels=1000,
            quota_bytes=10_000,
            quota_label="测试",
        )
    assert error.value.code == "unsafe_storage_path"


def test_domain_wrappers_use_separate_private_roots(tmp_path: Path) -> None:
    knowledge = settings(KnowledgeStorage, tmp_path)
    hotel = settings(HotelStorage, tmp_path)
    assert knowledge.root == (tmp_path / "knowledge-assets").resolve()
    assert hotel.root == (tmp_path / "hotel-assets").resolve()

    owner_id = str(uuid.uuid4())
    images = hotel.validate_uploads([ImageUpload(png_bytes(), "image/png")])
    staged = hotel.stage(owner_id, images)
    hotel.finalize(staged)
    assert (hotel.root / staged[0][2]).is_file()
    assert not (knowledge.root / staged[0][2]).exists()


def test_shared_validation_rejects_bad_mime_for_both_domains(tmp_path: Path) -> None:
    for storage_type in (KnowledgeStorage, HotelStorage):
        storage = settings(storage_type, tmp_path)
        with pytest.raises(ImageStorageError) as error:
            storage.validate_uploads([ImageUpload(png_bytes(), "image/jpeg")])
        assert error.value.code == "image_mime_mismatch"
