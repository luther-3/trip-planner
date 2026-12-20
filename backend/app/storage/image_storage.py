"""Domain-neutral validation and immutable staging for private images."""

from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import os
import shutil
import uuid

from PIL import Image, UnidentifiedImageError


class ImageStorageError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ImageUpload:
    content: bytes
    declared_mime_type: str | None = None


@dataclass(frozen=True)
class ValidatedImage:
    content: bytes
    sha256: str
    mime_type: str
    extension: str
    byte_size: int
    pixel_width: int
    pixel_height: int


FORMAT_METADATA = {
    "JPEG": ("image/jpeg", ".jpg"),
    "PNG": ("image/png", ".png"),
    "WEBP": ("image/webp", ".webp"),
}


class ImageStorage:
    """Validate images and stage them below one explicit, resolved root."""

    def __init__(
        self,
        root: Path,
        *,
        max_bytes: int,
        max_count: int,
        max_pixels: int,
        quota_bytes: int,
        quota_label: str,
    ) -> None:
        candidate = Path(root)
        if not candidate.is_absolute():
            raise ImageStorageError("unsafe_storage_path", "图片存储根目录必须是绝对路径")
        self.root = candidate.resolve()
        self.max_bytes = max_bytes
        self.max_count = max_count
        self.max_pixels = max_pixels
        self.quota_bytes = quota_bytes
        self.quota_label = quota_label

    def validate_uploads(self, uploads: list[ImageUpload]) -> list[ValidatedImage]:
        if not uploads:
            raise ImageStorageError("image_count_invalid", "至少需要一张图片")
        if len(uploads) > self.max_count:
            raise ImageStorageError(
                "image_count_exceeded", f"单次最多上传 {self.max_count} 张图片"
            )
        return [self._validate_image(upload) for upload in uploads]

    def ensure_quota(self, current_bytes: int, incoming_bytes: int) -> None:
        if current_bytes < 0 or incoming_bytes < 0:
            raise ImageStorageError("storage_size_invalid", "存储空间计数非法")
        if current_bytes + incoming_bytes > self.quota_bytes:
            raise ImageStorageError(
                "storage_quota_exceeded", f"{self.quota_label}存储空间不足"
            )

    def stage(self, owner_id: str, images: list[ValidatedImage]) -> list[tuple[Path, Path, str]]:
        try:
            normalized_owner_id = str(uuid.UUID(owner_id, version=4))
        except (ValueError, TypeError, AttributeError) as exc:
            raise ImageStorageError("invalid_item_id", "资料条目 ID 非法") from exc
        owner_dir = (self.root / normalized_owner_id).resolve()
        if owner_dir.parent != self.root:
            raise ImageStorageError("unsafe_storage_path", "资料存储路径非法")
        owner_dir.mkdir(parents=True, exist_ok=False)
        staged: list[tuple[Path, Path, str]] = []
        try:
            for sequence_no, image in enumerate(images):
                filename = f"{sequence_no:02d}-{uuid.uuid4().hex}{image.extension}"
                final_path = owner_dir / filename
                temp_path = owner_dir / f".{uuid.uuid4().hex}.tmp"
                with temp_path.open("xb") as stream:
                    stream.write(image.content)
                    stream.flush()
                    os.fsync(stream.fileno())
                staged.append((temp_path, final_path, f"{normalized_owner_id}/{filename}"))
            return staged
        except Exception:
            shutil.rmtree(owner_dir, ignore_errors=True)
            raise

    @staticmethod
    def finalize(staged: list[tuple[Path, Path, str]]) -> None:
        for temp_path, final_path, _ in staged:
            temp_path.replace(final_path)

    @staticmethod
    def cleanup(staged: list[tuple[Path, Path, str]]) -> None:
        if staged:
            shutil.rmtree(staged[0][0].parent, ignore_errors=True)

    def cleanup_item(self, owner_id: str) -> None:
        try:
            normalized_owner_id = str(uuid.UUID(owner_id, version=4))
        except (ValueError, TypeError, AttributeError):
            return
        target = (self.root / normalized_owner_id).resolve()
        if target.parent == self.root:
            shutil.rmtree(target, ignore_errors=True)

    def _validate_image(self, upload: ImageUpload) -> ValidatedImage:
        byte_size = len(upload.content)
        image, detected_format, width, height = self._load_checked_image(upload)
        try:
            mime_type, extension = FORMAT_METADATA[detected_format]
            return ValidatedImage(
                content=upload.content,
                sha256=sha256(upload.content).hexdigest(),
                mime_type=mime_type,
                extension=extension,
                byte_size=byte_size,
                pixel_width=width,
                pixel_height=height,
            )
        finally:
            image.close()

    def _load_checked_image(self, upload: ImageUpload) -> tuple[Image.Image, str, int, int]:
        """Check untrusted byte and header limits before decoding pixel data."""
        byte_size = len(upload.content)
        if byte_size == 0:
            raise ImageStorageError("image_empty", "图片内容为空")
        if byte_size > self.max_bytes:
            raise ImageStorageError("image_too_large", "单张图片超过大小限制")

        image: Image.Image | None = None
        try:
            image = Image.open(BytesIO(upload.content))
            detected_format = image.format
            if detected_format not in FORMAT_METADATA:
                raise ImageStorageError("image_format_unsupported", "仅支持 JPEG、PNG 和 WebP")
            if getattr(image, "n_frames", 1) != 1:
                raise ImageStorageError("animated_image_unsupported", "不支持动画图片")
            width, height = image.size
            if width <= 0 or height <= 0 or width * height > self.max_pixels:
                raise ImageStorageError("image_pixels_exceeded", "图片像素数超过限制")
            mime_type = FORMAT_METADATA[detected_format][0]
            if upload.declared_mime_type and upload.declared_mime_type.lower() != mime_type:
                raise ImageStorageError("image_mime_mismatch", "图片声明类型与实际内容不一致")
            image.load()
            return image, detected_format, width, height
        except ImageStorageError:
            if image is not None:
                image.close()
            raise
        except Image.DecompressionBombError as exc:
            if image is not None:
                image.close()
            raise ImageStorageError("image_pixels_exceeded", "图片像素数超过限制") from exc
        except (UnidentifiedImageError, OSError, ValueError) as exc:
            if image is not None:
                image.close()
            raise ImageStorageError("image_invalid", "图片损坏或格式非法") from exc
