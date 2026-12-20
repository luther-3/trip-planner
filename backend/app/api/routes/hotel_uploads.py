"""Small bounded-read helpers shared by hotel image upload endpoints."""

from fastapi import UploadFile

from ...storage.image_storage import ImageStorageError, ImageUpload


_IMAGE_ERROR_MESSAGES = {
    "image_empty": "图片内容为空",
    "image_too_large": "单张图片超过大小限制",
    "image_format_unsupported": "仅支持 JPEG、PNG 和 WebP",
    "image_pixels_exceeded": "图片像素数超过限制",
    "image_mime_mismatch": "图片声明类型与实际内容不一致",
    "image_invalid": "图片损坏或格式非法",
    "animated_image_unsupported": "不支持动画图片",
    "image_count_invalid": "至少需要一张图片",
}


async def read_bounded_image(upload: UploadFile, max_bytes: int) -> ImageUpload:
    """Read at most the configured limit plus one sentinel byte."""
    return ImageUpload(
        content=await upload.read(max_bytes + 1),
        declared_mime_type=upload.content_type,
    )


def ensure_image_count(count: int, max_count: int) -> None:
    """Reject invalid image batches before any file contents are read."""
    if count < 1:
        raise ImageStorageError("image_count_invalid", _IMAGE_ERROR_MESSAGES["image_count_invalid"])
    if count > max_count:
        raise ImageStorageError(
            "image_count_exceeded", f"单次最多上传 {max_count} 张图片"
        )


def image_upload_error_message(code: str) -> str | None:
    if code == "image_count_exceeded":
        return "图片数量超过单次上传限制"
    return _IMAGE_ERROR_MESSAGES.get(code)
