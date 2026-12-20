from datetime import datetime, timezone
from io import BytesIO
from types import SimpleNamespace
import random

from fastapi import HTTPException
from PIL import Image
import pytest

from app.api.routes import hotel_lists
from app.storage.hotel_storage import HotelStorage
from app.storage.image_storage import ImageStorageError, ImageUpload
from app.api.routes.hotel_uploads import read_bounded_image


def jpeg_with_large_exif() -> bytes:
    image = Image.new("RGB", (1, 1), "red")
    exif = image.getexif()
    exif[274] = 6
    exif[37510] = b"ASCII\x00\x00\x00" + b"x" * 9000
    stream = BytesIO()
    image.save(stream, format="JPEG", exif=exif)
    return stream.getvalue()


def low_quality_noisy_jpeg() -> bytes:
    source = random.Random(22)
    pixels = bytes(source.randrange(256) for _ in range(64 * 64 * 3))
    image = Image.frombytes("RGB", (64, 64), pixels)
    exif = image.getexif()
    exif[274] = 6
    stream = BytesIO()
    image.save(stream, format="JPEG", quality=5, exif=exif)
    return stream.getvalue()


def image_bytes(image_format: str = "PNG", size: tuple[int, int] = (8, 8)) -> bytes:
    stream = BytesIO()
    Image.new("RGB", size, "white").save(stream, format=image_format)
    return stream.getvalue()


def storage(tmp_path, *, max_bytes: int = 100_000, max_pixels: int = 10_000) -> HotelStorage:
    return HotelStorage(
        tmp_path,
        max_bytes=max_bytes,
        max_count=4,
        max_pixels=max_pixels,
        quota_bytes=1_000_000,
    )


@pytest.mark.asyncio
async def test_bounded_read_stops_at_limit_plus_one_byte() -> None:
    class RecordingUpload:
        content_type = "image/png"

        def __init__(self) -> None:
            self.read_sizes: list[int] = []

        async def read(self, size: int = -1) -> bytes:
            self.read_sizes.append(size)
            return b"x" * size

    upload = RecordingUpload()
    result = await read_bounded_image(upload, 1024)
    assert upload.read_sizes == [1025]
    assert len(result.content) == 1025


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["list_batch", "detail_images"])
async def test_legacy_list_and_detail_image_counts_are_rejected_before_any_file_read(endpoint, monkeypatch) -> None:
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=SimpleNamespace(
        hotel_list_enabled=True,
        hotel_list_image_max_count=3,
        hotel_image_max_count=4,
    ))))
    reads: list[object] = []

    async def forbidden_read(*_args, **_kwargs):
        reads.append(True)
        raise AssertionError("file data must not be read for an invalid image count")

    monkeypatch.setattr(hotel_lists, "read_bounded_image", forbidden_read)
    files = [object(), object(), object(), object()]
    with pytest.raises(HTTPException) as raised:
        if endpoint == "list_batch":
            await hotel_lists.create_batch(
                "session", request, files, "{}", "ctrip", datetime.now(timezone.utc).isoformat()
            )
        else:
            await hotel_lists.detail_images(
                "shortlist", "candidate", request, files, "ctrip", datetime.now(timezone.utc)
            )

    assert raised.value.status_code == 400
    assert raised.value.detail["error_code"] == (
        "hotel_detail_image_count_exceeded" if endpoint == "detail_images" else "image_count_exceeded"
    )
    assert raised.value.detail["message"] == (
        "详情最多上传三张图片" if endpoint == "detail_images" else "图片数量超过单次上传限制"
    )
    assert reads == []


def test_raw_oversize_exif_image_is_rejected_even_when_normalized_copy_fits(tmp_path) -> None:
    original = jpeg_with_large_exif()
    permissive = storage(tmp_path / "permissive", max_bytes=20_000, max_pixels=10)
    normalized = permissive.validate_list_uploads([ImageUpload(original, "image/jpeg")])[0].content
    assert len(normalized) <= 1000 < len(original)

    limited = storage(tmp_path / "limited", max_bytes=1000, max_pixels=10)
    with pytest.raises(ImageStorageError) as raised:
        limited.validate_list_uploads([ImageUpload(original, "image/jpeg")])
    assert raised.value.code == "image_too_large"


def test_normalized_image_is_checked_against_the_byte_limit(tmp_path) -> None:
    original = low_quality_noisy_jpeg()
    limit = len(original) + 1
    limited = storage(tmp_path, max_bytes=limit, max_pixels=4096)
    assert len(original) < limit

    with pytest.raises(ImageStorageError) as raised:
        limited.validate_list_uploads([ImageUpload(original, "image/jpeg")])
    assert raised.value.code == "image_too_large"


def test_pixel_dimensions_are_rejected_before_pixel_decode(tmp_path, monkeypatch) -> None:
    oversized_pixels = image_bytes(size=(11, 10))

    def fail_if_decoded(_image, *_args, **_kwargs):
        raise AssertionError("pixel decode should not run before the dimension check")

    monkeypatch.setattr(Image.Image, "load", fail_if_decoded)
    limited = storage(tmp_path, max_pixels=100)
    with pytest.raises(ImageStorageError) as raised:
        limited.validate_uploads([ImageUpload(oversized_pixels, "image/png")])
    assert raised.value.code == "image_pixels_exceeded"


def test_unsupported_format_is_rejected_before_pixel_decode(tmp_path, monkeypatch) -> None:
    gif = image_bytes("GIF")

    def fail_if_decoded(_image, *_args, **_kwargs):
        raise AssertionError("unsupported formats must be rejected before decoding")

    monkeypatch.setattr(Image.Image, "load", fail_if_decoded)
    with pytest.raises(ImageStorageError) as raised:
        storage(tmp_path).validate_uploads([ImageUpload(gif, "image/gif")])
    assert raised.value.code == "image_format_unsupported"


def test_pillow_decompression_bomb_is_reported_as_pixel_limit(tmp_path, monkeypatch) -> None:
    def reject_bomb(*_args, **_kwargs):
        raise Image.DecompressionBombError("too many pixels")

    monkeypatch.setattr(Image, "open", reject_bomb)
    with pytest.raises(ImageStorageError) as raised:
        storage(tmp_path).validate_uploads([ImageUpload(b"not-decoded", "image/png")])
    assert raised.value.code == "image_pixels_exceeded"
