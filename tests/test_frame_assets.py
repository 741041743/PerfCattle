# -*- coding: utf-8 -*-
import struct
import zlib

import pytest

from perfcattle.unity.frame_assets import (
    downscale_rgba,
    encode_png,
    make_thumbnail_png,
    screenshot_data_uri,
)


def _decode_png_header(png):
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    length = struct.unpack(">I", png[8:12])[0]
    assert png[12:16] == b"IHDR"
    width, height, depth, color_type = struct.unpack(">IIBB", png[16:26])
    assert length == 13
    return width, height, depth, color_type


def test_encode_png_is_valid_rgba_png():
    rgba = bytes([255, 0, 0, 255, 0, 255, 0, 128] * 2)  # 2x2
    png = encode_png(rgba, 2, 2)
    assert _decode_png_header(png) == (2, 2, 8, 6)
    assert screenshot_data_uri(png).startswith("data:image/png;base64,")
    # IDAT payload must inflate to height rows of (filter byte + RGBA row).
    pos = 8
    idat = b""
    while pos < len(png):
        length = struct.unpack(">I", png[pos:pos + 4])[0]
        tag = png[pos + 4:pos + 8]
        data = png[pos + 8:pos + 8 + length]
        if tag == b"IDAT":
            idat += data
        pos += 12 + length
    raw = zlib.decompress(idat)
    assert len(raw) == 2 * (1 + 2 * 4)
    assert raw[0] == 0 and raw[9] == 0


def test_encode_png_rejects_invalid_dimensions():
    with pytest.raises(ValueError):
        encode_png(b"abc", 2, 2)
    with pytest.raises(ValueError):
        encode_png(b"", 0, 1)


def test_downscale_and_thumbnail():
    pixels = bytes(range(64))  # 4x4 RGBA
    scaled, width, height = downscale_rgba(pixels, 4, 4, max_width=2)
    assert (width, height) == (2, 2)
    assert scaled[:4] == pixels[:4]
    png, width, height = make_thumbnail_png(pixels, 4, 4, max_width=2)
    assert _decode_png_header(png) == (2, 2, 8, 6)
    assert width == 2 and height == 2
