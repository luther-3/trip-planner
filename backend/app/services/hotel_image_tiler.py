"""Deterministic, reconstructable vertical tiling for hotel list screenshots."""

from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO

from PIL import Image


class HotelImageTilingError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class HotelImageTile:
    sequence_no: int
    y_start: int
    y_end: int
    pixel_width: int
    pixel_height: int
    overlap_top: int
    overlap_bottom: int
    content: bytes
    source_hash: str


class HotelImageTiler:
    processing_version = "hotel-list-tiles-v1"

    def __init__(self, *, tile_height: int = 1600, overlap: int = 320, max_tiles: int = 48) -> None:
        if not 800 <= tile_height <= 4096:
            raise ValueError("tile height is outside supported range")
        if overlap < 0 or overlap > 1024 or overlap * 2 >= tile_height:
            raise ValueError("tile overlap must be less than half the tile height")
        self.tile_height = tile_height
        self.overlap = overlap
        self.max_tiles = max_tiles

    def tile(self, content: bytes) -> list[HotelImageTile]:
        with Image.open(BytesIO(content)) as source:
            source.load()
            image = source.convert("RGB")
        if image.width > 1440:
            height = round(image.height * 1440 / image.width)
            image = image.resize((1440, height), Image.Resampling.LANCZOS)
        height = image.height
        if height <= self.tile_height:
            starts = [0]
        else:
            stride = self.tile_height - self.overlap
            starts = list(range(0, max(1, height - self.tile_height + 1), stride))
            bottom_start = height - self.tile_height
            if starts[-1] != bottom_start:
                starts.append(bottom_start)
        if len(starts) > self.max_tiles:
            raise HotelImageTilingError(
                "hotel_list_tile_limit_exceeded", "列表截图切片数量超过配置上限"
            )
        result = []
        for index, start in enumerate(starts):
            end = min(height, start + self.tile_height)
            stream = BytesIO()
            image.crop((0, start, image.width, end)).save(stream, format="PNG")
            tile_bytes = stream.getvalue()
            previous_end = min(height, starts[index - 1] + self.tile_height) if index else start
            next_start = starts[index + 1] if index + 1 < len(starts) else end
            result.append(
                HotelImageTile(
                    sequence_no=index,
                    y_start=start,
                    y_end=end,
                    pixel_width=image.width,
                    pixel_height=end - start,
                    overlap_top=max(0, previous_end - start),
                    overlap_bottom=max(0, end - next_start),
                    content=tile_bytes,
                    source_hash=sha256(tile_bytes).hexdigest(),
                )
            )
        return result
