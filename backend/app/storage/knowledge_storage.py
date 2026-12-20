"""Knowledge-domain wrapper around the shared private image storage."""

from pathlib import Path

from .image_storage import (
    ImageStorage,
    ImageStorageError,
    ImageUpload,
    ValidatedImage,
)


# Preserve the exception type imported by existing routes and tests.
KnowledgeStorageError = ImageStorageError


class KnowledgeStorage(ImageStorage):
    def __init__(
        self,
        data_dir: Path,
        *,
        max_bytes: int,
        max_count: int,
        max_pixels: int,
        quota_bytes: int,
    ) -> None:
        super().__init__(
            Path(data_dir).resolve() / "knowledge-assets",
            max_bytes=max_bytes,
            max_count=max_count,
            max_pixels=max_pixels,
            quota_bytes=quota_bytes,
            quota_label="知识资料",
        )


__all__ = [
    "ImageUpload",
    "KnowledgeStorage",
    "KnowledgeStorageError",
    "ValidatedImage",
]
