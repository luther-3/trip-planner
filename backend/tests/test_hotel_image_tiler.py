from io import BytesIO

from PIL import Image
import pytest

from app.services.hotel_image_tiler import HotelImageTiler, HotelImageTilingError


def image_bytes(width: int, height: int) -> bytes:
    stream = BytesIO(); Image.new("RGB", (width, height), "white").save(stream, format="PNG")
    return stream.getvalue()


def test_realistic_1080x2376_is_tiled_with_bottom_alignment_and_overlap() -> None:
    tiles = HotelImageTiler(tile_height=1600, overlap=320).tile(image_bytes(1080, 2376))
    assert [(tile.y_start, tile.y_end) for tile in tiles] == [(0, 1600), (776, 2376)]
    assert tiles[0].overlap_bottom == tiles[1].overlap_top == 824
    assert all(tile.pixel_width == 1080 for tile in tiles)


def test_short_image_is_one_tile_and_wide_image_scales_down_only() -> None:
    short = HotelImageTiler().tile(image_bytes(600, 700))
    assert len(short) == 1 and short[0].pixel_height == 700
    wide = HotelImageTiler().tile(image_bytes(2880, 4000))
    assert wide[0].pixel_width == 1440


def test_extreme_image_respects_tile_limit_without_silent_truncation() -> None:
    with pytest.raises(HotelImageTilingError, match="上限"):
        HotelImageTiler(tile_height=800, overlap=100, max_tiles=2).tile(image_bytes(100, 3000))


def test_invalid_overlap_is_rejected() -> None:
    with pytest.raises(ValueError, match="overlap"):
        HotelImageTiler(tile_height=800, overlap=400)
