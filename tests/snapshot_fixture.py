# -*- coding: utf-8 -*-
"""Build tiny valid new-format Unity Memory Profiler snapshots for tests.

Implements just enough of the QueriedSnapshot container (AEABCDCD) to exercise
perfcattle.unity.snapshot_parser without a multi-GB capture.
"""
import array
import os
import struct

from perfcattle.unity.snapshot_parser import (
    DIRECTORY_SIGNATURE,
    ENTRY,
    FOOTER_SIGNATURE,
    SECTION_VERSION,
    SNAPSHOT_MAGIC_NEW,
)

ENTRY_COUNT = 88
CHUNK_SIZE = 7  # deliberately tiny so reads cross chunk boundaries


def single(payload):
    return ("single", payload)


def const(typecode, values):
    itemsize = array.array(typecode).itemsize
    a = array.array(typecode, values)
    if struct.pack("<H", 1) != struct.pack("=H", 1):
        a.byteswap()
    return ("const", itemsize, a.tobytes())


def dyn(elements):
    return ("dyn", list(elements))


def dyn_strings(values):
    return dyn([v.encode("utf-8") for v in values])


def _pack_ticks(year=2026, month=11, day=18, hour=2, minute=46, second=13):
    import datetime

    epoch = datetime.datetime(year, month, day, hour, minute, second)
    return int((epoch - datetime.datetime(1, 1, 1)).total_seconds() * 10_000_000)


def make_snapshot_entries(*, capture_flags=31, with_sites=True):
    labels = ["TempLabels", "RegularLabels", "Audio", "Texture"]
    entries = {
        0: single(struct.pack("<I", 16)),
        1: single(struct.pack("<q", _pack_ticks())),
        2: single(struct.pack("<i", 4) + "测试快照".encode("utf-16-le") + struct.pack("<i", 0)),
        3: single(struct.pack("<I", capture_flags)),
        4: single(b"\x00" * 24),
        5: dyn_strings(["Texture2D", "AudioClip", "Mesh"]),
        6: const("i", [-1, -1, -1]),
        7: const("i", [0, 1, 2, 0]),
        8: const("i", [0, 0, 0, 0]),
        9: const("i", [0, 0, 0, 0]),
        10: const("i", [1, 2, 3, 4]),
        11: dyn_strings(["tex0", "clip0", "mesh0", "tex1"]),
        12: const("Q", [0x1000, 0x2000, 0x3000, 0x4000]),
        13: const("Q", [1000, 2400, 300, 500]),
        14: const("q", [2, 1, 2, 3]),
        35: const("q", [1, 2, 3]),
        36: dyn_strings(["Audio", "Objects", "Objects"]),
        37: dyn_strings(["FMOD", "tex0", "mesh0"]),
        38: const("Q", [5000, 2000, 1000]),
        39: const("i", [0, 0, 1, 1]),
        40: const("q", [1, 1, 2, 3]),
        42: const("Q", [0x10000, 0x20000, 0x30000, 0x40000]),
        43: const("Q", [4096, 2048, 1024, 512]),
        44: const("i", [64, 32, 16, 8]),
        45: const("i", [8, 4, 2, 1]),
        46: dyn_strings(["ALLOC_DEFAULT_MAIN: Block 0", "ALLOC_GPU: Block 0"]),
        47: const("i", [-1, -1]),
        48: const("Q", [0x10000, 0x30000]),
        49: const("Q", [10000, 5000]),
        50: const("i", [0, 2]),
        51: const("i", [2, 2]),
        52: dyn_strings(labels),
        58: const("i", [0, 0, 0, 0]),
        61: const("Q", [0, 0, 6000, 3000]),
        69: const("i", [0, 0, 31, 38]),
        73: dyn_strings(["ALLOC_DEFAULT", "ALLOC_GPU"]),
        74: const("i", [31, 38]),
        75: const("Q", [5000, 3000]),
        76: const("Q", [6000, 4000]),
        77: const("Q", [100, 50]),
        78: const("Q", [5500, 3500]),
        79: const("Q", [2, 2]),
        80: const("I", [0, 0]),
        83: const("Q", [0x100000, 0x200000]),
        84: const("Q", [100000, 50000]),
        85: const("Q", [80000, 20000]),
        86: const("H", [0, 1]),
        87: dyn_strings(["[anon:scudo]", "/system/lib/libc.so"]),
    }
    if with_sites:
        entries.update(
            {
                41: const("Q", [100, 200, 0, 100]),
                53: const("Q", [100, 200]),
                54: const("i", [2, 3]),
                55: dyn(
                    [
                        struct.pack("<2Q", 11, 12),
                        struct.pack("<1Q", 13),
                    ]
                ),
                56: const("Q", [11, 12, 13]),
                57: dyn_strings(
                    [
                        "libfmod.so!FMOD_System_Create",
                        "libfmod.so!FMOD_Memory_Initialize",
                        "UnityAudio!LoadBank",
                    ]
                ),
            }
        )

    info = bytearray(520)
    struct.pack_into("<Iii", info, 0, 0x12345678, 11, 17)
    struct.pack_into("<QQ", info, 16, 8 * 1024 ** 3, 2 * 1024 ** 3)
    struct.pack_into("<i", info, 32, 1)
    struct.pack_into("<d", info, 40, 12.5)
    version = b"2022.3.62f2"
    struct.pack_into("<I", info, 48, len(version))
    info[52:52 + len(version)] = version
    product = "TestGame".encode("utf-8")
    struct.pack_into("<I", info, 68, len(product))
    info[72:72 + len(product)] = product
    entries[59] = single(bytes(info))

    stats = struct.pack(
        "<12Q",
        9000,
        8000,
        7000,
        6000,
        5000,
        4000,
        3000,
        2500,
        2000,
        1500,
        1000,
        500,
    ) + b"\x00" * (264 - 12 * 8)
    entries[60] = single(stats)
    return entries


def build_snapshot(path, entries=None, **kwargs):
    if entries is None:
        entries = make_snapshot_entries(**kwargs)
    file = bytearray(SNAPSHOT_MAGIC_NEW)
    blocks = []
    chapter_blobs = {}

    for index in sorted(entries):
        spec = entries[index]
        kind = spec[0]
        if kind == "single":
            data = spec[1]
            element_size = len(data)
            header_meta = 0
        elif kind == "const":
            element_size = spec[1]
            data = spec[2]
            count = len(data) // element_size
        elif kind == "dyn":
            elements = spec[1]
            data = b"".join(elements)
            starts = [0]
            for item in elements:
                starts.append(starts[-1] + len(item))
            count = len(elements)
        else:
            raise ValueError(kind)

        block_index = len(blocks)
        chunk_offsets = []
        for start in range(0, len(data), CHUNK_SIZE):
            chunk = data[start:start + CHUNK_SIZE]
            chunk_offsets.append(len(file))
            file += chunk
        blocks.append((CHUNK_SIZE, len(data), chunk_offsets))

        if kind == "single":
            chapter = struct.pack("<HIIQ", 1, block_index, element_size, header_meta)
        elif kind == "const":
            chapter = struct.pack("<HIII", 2, block_index, element_size, count)
        else:
            first = starts[0]
            tail = list(starts[1:])
            chapter = struct.pack("<HIIQ", 3, block_index, count, first)
            if count:
                chapter += struct.pack("<%dQ" % len(tail), *tail)
        chapter_blobs[index] = chapter

    block_pointers = []
    for chunk_size, total, chunk_offsets in blocks:
        block_pointers.append(len(file))
        file += struct.pack("<QQ", chunk_size, total)
        if chunk_offsets:
            file += struct.pack("<%dQ" % len(chunk_offsets), *chunk_offsets)

    chapter_offsets = [0] * ENTRY_COUNT
    for index in sorted(chapter_blobs):
        if index >= ENTRY_COUNT:
            raise ValueError("entry index out of range: %d" % index)
        chapter_offsets[index] = len(file)
        file += chapter_blobs[index]

    blocks_offset = len(file)
    file += struct.pack("<Ii", SECTION_VERSION, len(block_pointers))
    if block_pointers:
        file += struct.pack("<%dQ" % len(block_pointers), *block_pointers)

    directory_offset = len(file)
    file += struct.pack("<IIQ", DIRECTORY_SIGNATURE, SECTION_VERSION, blocks_offset)
    file += struct.pack("<i", ENTRY_COUNT)
    file += struct.pack("<%dQ" % ENTRY_COUNT, *chapter_offsets)
    file += struct.pack("<QI", directory_offset, FOOTER_SIGNATURE)

    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "wb") as fp:
        fp.write(file)
    return path
