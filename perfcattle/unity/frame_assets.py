# -*- coding: utf-8 -*-
"""Native frame capture asset helpers (pure stdlib).

FrameDebugger details include RGBA render-target previews and mesh vertex
positions. This module encodes preview images as PNG and prepares compact
thumbnails without depending on Pillow or any external tool.
"""
import struct
import zlib


def _chunk(tag, data):
    return (
        struct.pack(">I", len(data))
        + tag
        + data
        + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    )


def encode_png(rgba, width, height):
    """Encode top-to-bottom RGBA bytes as an 8-bit RGBA PNG."""
    if not isinstance(rgba, (bytes, bytearray, memoryview)):
        raise ValueError("preview pixels must be bytes")
    rgba = bytes(rgba)
    if width <= 0 or height <= 0 or len(rgba) < width * height * 4:
        raise ValueError("invalid preview pixel dimensions")
    stride = width * 4
    raw = bytearray()
    for y in range(height):
        raw.append(0)  # PNG filter type 0 (None)
        start = y * stride
        raw.extend(rgba[start:start + stride])
    header = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    compressed = zlib.compress(bytes(raw), 6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", header)
        + _chunk(b"IDAT", compressed)
        + _chunk(b"IEND", b"")
    )


def downscale_rgba(rgba, width, height, max_width=256):
    """Nearest-neighbour downscale of RGBA pixels to a compact thumbnail."""
    if width <= 0 or height <= 0:
        raise ValueError("invalid preview dimensions")
    if max_width and width > max_width:
        step = (width + max_width - 1) // max_width
    else:
        step = 1
    new_width = max(1, width // step)
    new_height = max(1, height // step)
    src = memoryview(rgba)
    out = bytearray(new_width * new_height * 4)
    for y in range(new_height):
        src_y = (y * step) * width * 4
        dst_row = y * new_width * 4
        for x in range(new_width):
            src_x = src_y + (x * step) * 4
            dst_x = dst_row + x * 4
            out[dst_x:dst_x + 4] = src[src_x:src_x + 4]
    return bytes(out), new_width, new_height


def make_thumbnail_png(rgba, width, height, max_width=256):
    pixels, thumb_width, thumb_height = downscale_rgba(rgba, width, height, max_width)
    return encode_png(pixels, thumb_width, thumb_height), thumb_width, thumb_height


def screenshot_data_uri(png_bytes):
    import base64

    return "data:image/png;base64," + base64.b64encode(bytes(png_bytes)).decode("ascii")
