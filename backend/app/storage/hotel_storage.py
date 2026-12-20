"""Private image storage for hotel imports."""

from pathlib import Path
from io import BytesIO

from PIL import ImageOps

from .image_storage import FORMAT_METADATA, ImageStorage, ImageStorageError, ImageUpload


class HotelStorage(ImageStorage):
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
            Path(data_dir).resolve() / "hotel-assets",
            max_bytes=max_bytes,
            max_count=max_count,
            max_pixels=max_pixels,
            quota_bytes=quota_bytes,
            quota_label="酒店资料",
        )

    def validate_list_uploads(self, uploads: list[ImageUpload]):
        """Check original uploads, then normalize and validate the stored copies."""
        if len(uploads) > self.max_count:
            raise ImageStorageError(
                "image_count_exceeded", f"单次最多上传 {self.max_count} 张图片"
            )
        normalized: list[ImageUpload] = []
        for upload in uploads:
            source, detected, _width, _height = self._load_checked_image(upload)
            try:
                image = ImageOps.exif_transpose(source)
                try:
                    stream = BytesIO()
                    save_format = "JPEG" if detected == "JPEG" else detected
                    image.save(stream, format=save_format)
                    normalized.append(
                        ImageUpload(stream.getvalue(), FORMAT_METADATA[detected][0])
                    )
                finally:
                    if image is not source:
                        image.close()
            finally:
                source.close()
        # The normalized copy can grow (for example after metadata removal or
        # EXIF orientation handling), so enforce byte, format, and pixel limits
        # again before anything is persisted.
        return self.validate_uploads(normalized)
