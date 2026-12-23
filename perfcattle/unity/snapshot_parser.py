# -*- coding: utf-8 -*-
"""Unity 新格式 Memory Profiler 快照（.snap）解析器。

Unity 2022.2+ / ``com.unity.memoryprofiler`` 1.1+ 的新格式快照以
``0xAEABCDCD``（文件字节 ``CD CD AB AE``）开头，内部是
``QueriedSnapshot`` 分段存储格式，包含：

- Native Allocations（原生分配列表、大小、根引用、分配站点）
- Native Allocation Sites / Callstack Symbols（Memory Label / 调用栈）
- Native Memory Labels / Memory Regions / Native Root References
- Native Objects 与 Native Types（Texture2D / Mesh / AudioClip 等）
- Native Allocator Info 与 System Memory Regions
- ProfileTargetInfo / ProfileTargetMemoryStats（Unity 版本、内存统计等）

本模块只读取需要的章节，按块（chunk）定位，因此可以在不加载整个
3 GB 快照的情况下完成解析，并把结果导出为与 Unity 无关的 JSON。
历史 ``FABCED01`` v16 协议流通过 snapshot_stream 转换后读取。

格式参考：``com.unity.memoryprofiler@1.1.9`` 的
``Editor/MemorySnapshot/Reader/QueriedSnapshot/FileReader.cs``。
"""
import array
import datetime
import heapq
import json
import os
import struct
import sys
import tempfile
from collections import defaultdict

SNAPSHOT_MAGIC_NEW = b"\xcd\xcd\xab\xae"
SNAPSHOT_MAGIC_LEGACY = b"\x01\xed\xbc\xfa"

FOOTER_SIGNATURE = 0xABCDCDAE
DIRECTORY_SIGNATURE = 0xCDCDAEAB
SECTION_VERSION = 0x20170724

FORMAT = "perfcattle-unity-memory-snapshot"
FORMAT_VERSION = 2
DEFAULT_TOP_N = 50
MAX_TOP_N = 500

CAPTURE_FLAGS = (
    (1, "ManagedObjects", "managed_objects"),
    (2, "NativeObjects", "native_objects"),
    (4, "NativeAllocations", "native_allocations"),
    (8, "NativeAllocationSites", "allocation_sites"),
    (16, "NativeStackTraces", "stack_traces"),
)

RUNTIME_PLATFORMS = {
    0: "OSXEditor",
    1: "OSXPlayer",
    2: "WindowsPlayer",
    7: "WindowsEditor",
    8: "IPhonePlayer",
    11: "Android",
    13: "LinuxPlayer",
    16: "LinuxEditor",
    17: "WebGLPlayer",
    18: "WSAPlayerX86",
    19: "WSAPlayerX64",
    20: "WSAPlayerARM",
    31: "tvOS",
    32: "Switch",
    36: "GameCoreXboxSeries",
    37: "GameCoreXboxOne",
    38: "PS5",
    43: "LinuxServer",
    44: "WindowsServer",
    45: "OSXServer",
}

SCRIPTING_BACKENDS = {
    0: "Mono2x",
    1: "IL2CPP",
    2: "WinRTDotNET",
    3: "CoreCLR",
}

MEMORY_REGION_TYPES = {
    0: "Private",
    1: "Mapped",
    2: "Shared",
    3: "Device",
}

# EntryType enum order from QueriedSnapshot/EntryType.cs (1.1.9).
ENTRY_TYPES = (
    "Metadata_Version",
    "Metadata_RecordDate",
    "Metadata_UserMetadata",
    "Metadata_CaptureFlags",
    "Metadata_VirtualMachineInformation",
    "NativeTypes_Name",
    "NativeTypes_NativeBaseTypeArrayIndex",
    "NativeObjects_NativeTypeArrayIndex",
    "NativeObjects_HideFlags",
    "NativeObjects_Flags",
    "NativeObjects_InstanceId",
    "NativeObjects_Name",
    "NativeObjects_NativeObjectAddress",
    "NativeObjects_Size",
    "NativeObjects_RootReferenceId",
    "GCHandles_Target",
    "Connections_From",
    "Connections_To",
    "ManagedHeapSections_StartAddress",
    "ManagedHeapSections_Bytes",
    "ManagedStacks_StartAddress",
    "ManagedStacks_Bytes",
    "TypeDescriptions_Flags",
    "TypeDescriptions_Name",
    "TypeDescriptions_Assembly",
    "TypeDescriptions_FieldIndices",
    "TypeDescriptions_StaticFieldBytes",
    "TypeDescriptions_BaseOrElementTypeIndex",
    "TypeDescriptions_Size",
    "TypeDescriptions_TypeInfoAddress",
    "TypeDescriptions_TypeIndex",
    "FieldDescriptions_Offset",
    "FieldDescriptions_TypeIndex",
    "FieldDescriptions_Name",
    "FieldDescriptions_IsStatic",
    "NativeRootReferences_Id",
    "NativeRootReferences_AreaName",
    "NativeRootReferences_ObjectName",
    "NativeRootReferences_AccumulatedSize",
    "NativeAllocations_MemoryRegionIndex",
    "NativeAllocations_RootReferenceId",
    "NativeAllocations_AllocationSiteId",
    "NativeAllocations_Address",
    "NativeAllocations_Size",
    "NativeAllocations_OverheadSize",
    "NativeAllocations_PaddingSize",
    "NativeMemoryRegions_Name",
    "NativeMemoryRegions_ParentIndex",
    "NativeMemoryRegions_AddressBase",
    "NativeMemoryRegions_AddressSize",
    "NativeMemoryRegions_FirstAllocationIndex",
    "NativeMemoryRegions_NumAllocations",
    "NativeMemoryLabels_Name",
    "NativeAllocationSites_Id",
    "NativeAllocationSites_MemoryLabelIndex",
    "NativeAllocationSites_CallstackSymbols",
    "NativeCallstackSymbol_Symbol",
    "NativeCallstackSymbol_ReadableStackTrace",
    "NativeObjects_GCHandleIndex",
    "ProfileTarget_Info",
    "ProfileTarget_MemoryStats",
    "NativeMemoryLabels_Size",
    "SceneObjects_Name",
    "SceneObjects_Path",
    "SceneObjects_AssetPath",
    "SceneObjects_BuildIndex",
    "SceneObjects_RootIdCounts",
    "SceneObjects_RootIdOffsets",
    "SceneObjects_RootIds",
    "NativeMemoryLabels_AllocatorIdentifier",
    "NativeGfxResourceReferences_Id",
    "NativeGfxResourceReferences_Size",
    "NativeGfxResourceReferences_RootId",
    "NativeAllocatorInfo_AllocatorName",
    "NativeAllocatorInfo_Identifier",
    "NativeAllocatorInfo_UsedSize",
    "NativeAllocatorInfo_ReservedSize",
    "NativeAllocatorInfo_OverheadSize",
    "NativeAllocatorInfo_PeakUsedSize",
    "NativeAllocatorInfo_AllocationCount",
    "NativeAllocatorInfo_Flags",
    "ObjectMetaData_MetaDataBufferIndicies",
    "ObjectMetaData_MetaDataBuffer",
    "SystemMemoryRegions_Address",
    "SystemMemoryRegions_Size",
    "SystemMemoryRegions_Resident",
    "SystemMemoryRegions_Type",
    "SystemMemoryRegions_Name",
    "SystemMemoryResidentPages_Address",
    "SystemMemoryResidentPages_FirstPageIndex",
    "SystemMemoryResidentPages_LastPageIndex",
    "SystemMemoryResidentPages_PagesState",
    "SystemMemoryResidentPages_PageSize",
)
ENTRY = {name: index for index, name in enumerate(ENTRY_TYPES)}

MEMORY_STAT_FIELDS = (
    "total_virtual",
    "total_used",
    "total_reserved",
    "temp_allocator_used",
    "graphics_used",
    "audio_used",
    "gc_heap_used",
    "gc_heap_reserved",
    "profiler_used",
    "profiler_reserved",
    "memory_profiler_used",
    "memory_profiler_reserved",
)


class SnapshotParseError(Exception):
    """Raised when a snapshot file is unsupported or malformed."""


def _mb(value):
    if value is None:
        return None
    return round(value / 1048576.0, 3)


def _array_from_bytes(raw, typecode):
    item = array.array(typecode).itemsize
    if len(raw) % item != 0:
        raise SnapshotParseError(
            "entry data length {} is not a multiple of {}".format(len(raw), item)
        )
    result = array.array(typecode)
    result.frombytes(raw)
    if sys.byteorder != "little":
        result.byteswap()
    return result


def _unpack(fmt, raw, offset=0):
    return struct.unpack_from("<" + fmt, raw, offset)


class _Block(object):
    __slots__ = ("chunk_size", "total_bytes", "chunk_offsets")

    def __init__(self, chunk_size, total_bytes, chunk_offsets):
        self.chunk_size = chunk_size
        self.total_bytes = total_bytes
        self.chunk_offsets = chunk_offsets


class _Entry(object):
    __slots__ = ("kind", "block", "count", "element_size", "offsets")

    def __init__(self, kind, block, count, element_size, offsets):
        self.kind = kind
        self.block = block
        self.count = count
        self.element_size = element_size
        self.offsets = offsets


class _StringTable(object):
    """UTF-8 string array stored as a DynamicSizeElementArray."""

    def __init__(self, reader, entry):
        self._reader = reader
        self._entry = entry

    def __len__(self):
        return self._entry.count

    def __getitem__(self, index):
        entry = self._entry
        if index < 0:
            index += entry.count
        if index < 0 or index >= entry.count:
            raise IndexError(index)
        start = entry.offsets[index]
        end = entry.offsets[index + 1]
        raw = self._reader._read_block(entry.block, start, end - start)
        return raw.decode("utf-8", "replace")

    def all(self):
        entry = self._entry
        if entry.count == 0:
            return []
        base = entry.offsets[0]
        span = entry.offsets[-1] - base
        raw = self._reader._read_block(entry.block, base, span)
        offsets = entry.offsets
        return [
            raw[offsets[i] - base:offsets[i + 1] - base].decode("utf-8", "replace")
            for i in range(entry.count)
        ]


class NewSnapshotReader(object):
    """Reader for the QueriedSnapshot (.snap) format."""

    def __init__(self, path):
        self.path = path
        self._f = open(path, "rb")
        try:
            self.file_size = os.path.getsize(path)
            self.blocks = []
            self.entries = {}
            self.entry_count = 0
            self._open()
        except Exception:
            self.close()
            raise

    # --------------------------------------------------------- lifecycle

    def close(self):
        fp = getattr(self, "_f", None)
        if fp is not None:
            try:
                fp.close()
            except OSError:
                pass
            self._f = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    # -------------------------------------------------------- low level

    def _read_at(self, offset, length):
        if offset < 0 or length < 0 or offset + length > self.file_size:
            raise SnapshotParseError(
                "out-of-range read offset={} length={}".format(offset, length)
            )
        self._f.seek(offset)
        data = self._f.read(length)
        if len(data) != length:
            raise SnapshotParseError(
                "short read at offset {}: wanted {}, got {}".format(
                    offset, length, len(data)
                )
            )
        return data

    def _open(self):
        if self.file_size < 32:
            raise SnapshotParseError("snapshot file is too small")
        magic = self._read_at(0, 4)
        if magic == SNAPSHOT_MAGIC_LEGACY:
            raise SnapshotParseError(
                "legacy FABCED01 snapshot is not supported; use a new-format .snap"
            )
        if magic != SNAPSHOT_MAGIC_NEW:
            raise SnapshotParseError(
                "not a new-format Unity Memory Profiler snapshot (magic {})".format(
                    magic.hex()
                )
            )
        footer = _unpack("I", self._read_at(self.file_size - 4, 4))[0]
        if footer != FOOTER_SIGNATURE:
            raise SnapshotParseError("invalid snapshot footer signature")
        dir_offset = _unpack("Q", self._read_at(self.file_size - 12, 8))[0]
        if not (0 < dir_offset < self.file_size - 12):
            raise SnapshotParseError("invalid chapter directory offset")

        dir_header = self._read_at(dir_offset, 16)
        if _unpack("I", dir_header, 0)[0] != DIRECTORY_SIGNATURE:
            raise SnapshotParseError("invalid chapter directory signature")
        if _unpack("I", dir_header, 4)[0] != SECTION_VERSION:
            raise SnapshotParseError("unsupported chapter section version")
        blocks_offset = _unpack("Q", dir_header, 8)[0]

        block_header = self._read_at(blocks_offset, 8)
        if _unpack("I", block_header, 0)[0] != SECTION_VERSION:
            raise SnapshotParseError("unsupported block section version")
        block_count = _unpack("i", block_header, 4)[0]
        if block_count < 1:
            raise SnapshotParseError("invalid block count")

        entries_offset = dir_offset + 16
        self.entry_count = _unpack("i", self._read_at(entries_offset, 4))[0]
        if self.entry_count < 1 or self.entry_count > len(ENTRY_TYPES) + 32:
            raise SnapshotParseError("invalid entry count: {}".format(self.entry_count))
        chapter_count = min(self.entry_count, len(ENTRY_TYPES))
        chapter_offsets = _array_from_bytes(
            self._read_at(entries_offset + 4, chapter_count * 8), "Q"
        )
        block_offsets = _array_from_bytes(
            self._read_at(blocks_offset + 8, block_count * 8), "Q"
        )

        self.blocks = []
        for block_offset in block_offsets:
            if not (0 < block_offset < self.file_size - 16):
                raise SnapshotParseError("invalid block offset")
            chunk_size, total_bytes = _unpack(
                "QQ", self._read_at(block_offset, 16)
            )
            if chunk_size == 0:
                raise SnapshotParseError("invalid block chunk size 0")
            chunk_count = (total_bytes + chunk_size - 1) // chunk_size
            if total_bytes == 0:
                chunk_count = 0
            chunk_offsets = array.array("Q")
            if chunk_count:
                chunk_offsets = _array_from_bytes(
                    self._read_at(block_offset + 16, chunk_count * 8), "Q"
                )
            self.blocks.append(_Block(chunk_size, total_bytes, chunk_offsets))

        self._chapter_offsets = chapter_offsets

    # ----------------------------------------------------------- entries

    def has_entry(self, name):
        index = ENTRY[name]
        return (
            index < len(self._chapter_offsets)
            and self._chapter_offsets[index] != 0
        )

    def _entry(self, name):
        index = ENTRY[name]
        if index not in self.entries:
            if not self.has_entry(name):
                raise SnapshotParseError("snapshot has no {} entry".format(name))
            self.entries[index] = self._parse_entry(self._chapter_offsets[index])
        return self.entries[index]

    def _has_entry_index(self, index):
        return index < len(self._chapter_offsets) and self._chapter_offsets[index] != 0

    def _parse_entry(self, offset):
        header = self._read_at(offset, 18)
        fmt, block_index = _unpack("HI", header, 0)
        if block_index >= len(self.blocks):
            raise SnapshotParseError("entry references invalid block {}".format(block_index))
        if fmt == 1:  # SingleElement
            element_size = _unpack("I", header, 6)[0]
            block_offset = _unpack("Q", header, 10)[0]
            offsets = array.array("Q", [block_offset, block_offset + element_size])
            return _Entry("single", block_index, 1, element_size, offsets)
        if fmt == 2:  # ConstantSizeElementArray (14-byte header on disk)
            element_size = _unpack("I", header, 6)[0]
            count = _unpack("I", header, 10)[0]
            total = element_size * count
            block = self.blocks[block_index]
            if total > block.total_bytes:
                raise SnapshotParseError("entry data exceeds block size")
            return _Entry("const", block_index, count, element_size, None)
        if fmt == 3:  # DynamicSizeElementArray
            count = _unpack("I", header, 6)[0]
            first = _unpack("Q", header, 10)[0]
            if count > 0:
                if count > (self.file_size - offset - 18) // 8:
                    raise SnapshotParseError("invalid dynamic entry count")
                raw = self._read_at(offset + 18, count * 8)
                values = _array_from_bytes(raw, "Q")
                offsets = array.array("Q", [first])
                if count > 1:
                    offsets.extend(values[:count - 1])
                offsets.append(values[count - 1])
            else:
                offsets = array.array("Q", [first])
            block = self.blocks[block_index]
            if offsets[-1] > block.total_bytes:
                raise SnapshotParseError("dynamic entry exceeds block size")
            return _Entry("dyn", block_index, count, None, offsets)
        raise SnapshotParseError("unknown entry format {}".format(fmt))

    def _read_block(self, block_index, start, length):
        if length <= 0:
            return b""
        block = self.blocks[block_index]
        if start < 0 or start + length > block.total_bytes:
            raise SnapshotParseError(
                "block read out of range: start={} length={} total={}".format(
                    start, length, block.total_bytes
                )
            )
        chunk_size = block.chunk_size
        chunk_offsets = block.chunk_offsets
        out = bytearray()
        position = start
        remaining = length
        while remaining > 0:
            chunk_index = position // chunk_size
            if chunk_index >= len(chunk_offsets):
                raise SnapshotParseError("block chunk index out of range")
            local = position % chunk_size
            take = min(remaining, chunk_size - local)
            absolute = chunk_offsets[chunk_index] + local
            out += self._read_at(absolute, take)
            position += take
            remaining -= take
        return bytes(out)

    def _entry_raw(self, name):
        entry = self._entry(name)
        if entry.kind == "dyn":
            if entry.count == 0:
                return b""
            return self._read_block(
                entry.block,
                entry.offsets[0],
                entry.offsets[-1] - entry.offsets[0],
            )
        if entry.kind == "single":
            return self._read_block(
                entry.block, entry.offsets[0], entry.element_size
            )
        total = entry.element_size * entry.count
        if total > self.blocks[entry.block].total_bytes:
            raise SnapshotParseError("entry data exceeds block size")
        return self._read_block(entry.block, 0, total)

    def _entry_element(self, name, index):
        entry = self._entry(name)
        if entry.count == 0:
            raise IndexError(index)
        if index < 0:
            index += entry.count
        if index < 0 or index >= entry.count:
            raise IndexError(index)
        if entry.kind == "dyn":
            start = entry.offsets[index]
            end = entry.offsets[index + 1]
            return self._read_block(entry.block, start, end - start)
        start = entry.element_size * index
        return self._read_block(entry.block, start, entry.element_size)

    def _entry_typed(self, name, typecode):
        return _array_from_bytes(self._entry_raw(name), typecode)

    def _entry_single_typed(self, name, fmt):
        raw = self._entry_raw(name)
        size = struct.calcsize("<" + fmt)
        if len(raw) < size:
            raise SnapshotParseError("entry {} is too small".format(name))
        return _unpack(fmt, raw, 0)

    def _entry_strings(self, name):
        return _StringTable(self, self._entry(name))

    # -------------------------------------------------------- public api

    def summary(self, top_n=DEFAULT_TOP_N):
        """Parse the snapshot into a JSON-serialisable summary."""
        try:
            top_n = int(top_n)
        except (TypeError, ValueError):
            top_n = DEFAULT_TOP_N
        top_n = max(1, min(MAX_TOP_N, top_n))

        warnings = []
        snapshot_version = self._entry_single_typed("Metadata_Version", "I")[0] \
            if self.has_entry("Metadata_Version") else None
        capture_flags = self._entry_single_typed("Metadata_CaptureFlags", "I")[0] \
            if self.has_entry("Metadata_CaptureFlags") else 0

        result = {
            "format": FORMAT,
            "format_version": FORMAT_VERSION,
            "source": {
                "file": os.path.basename(self.path),
                "size_bytes": self.file_size,
                "snapshot_format": "new",
                "snapshot_format_version": snapshot_version,
                "entry_count": self.entry_count,
            },
            "options": {"top_n": top_n},
            "capture": self._capture_section(capture_flags, warnings),
            "memory_stats": self._memory_stats_section(),
            "native_allocations": {},
            "memory_labels": [],
            "native_roots": [],
            "native_areas": [],
            "native_objects": {},
            "native_object_types": [],
            "allocators": [],
            "memory_regions": [],
            "system_memory": {},
            "gfx_resources": {},
            "warnings": warnings,
            "limitations": [
                "Parsed directly from the new-format .snap without Unity; "
                "managed heap object graphs and callstack symbol resolution beyond "
                "the captured NativeCallstackSymbol table are not reconstructed.",
                "Top-N lists are truncated; counts and byte totals cover the whole snapshot.",
            ],
        }

        roots = self._roots_section()
        regions = self._regions_section()
        allocations = self._allocations_section(top_n, roots, regions, warnings)
        result["native_allocations"] = allocations
        result["memory_labels"] = self._labels_section(
            allocations.get("label_stats"),
            warnings,
        )
        result["native_roots"] = self._roots_output(top_n, roots, allocations)
        result["native_areas"] = self._areas_output(roots, allocations)
        for key in ("label_stats", "root_acc"):
            allocations.pop(key, None)
        result["memory_regions"] = self._regions_output(top_n, regions)
        result["native_objects"], result["native_object_types"] = \
            self._native_objects_section(top_n)
        result["allocators"] = self._allocators_section()
        result["system_memory"] = self._system_memory_section(top_n)
        result["gfx_resources"] = self._gfx_resources_section()
        return result

    def _capture_section(self, flags, warnings):
        capture = {
            "capture_flags": flags,
            "capture_flag_names": [
                name for bit, name, _ in CAPTURE_FLAGS if flags & bit
            ],
        }
        for bit, _, key in CAPTURE_FLAGS:
            capture[key + "_captured"] = bool(flags & bit)

        if self.has_entry("ProfileTarget_Info"):
            raw = self._entry_raw("ProfileTarget_Info")
            if len(raw) >= 336:
                session_guid, platform_id, gfx_id = _unpack("Iii", raw, 0)
                physical, graphics = _unpack("QQ", raw, 16)
                backend_id = _unpack("i", raw, 32)[0]
                time_since_startup = _unpack("d", raw, 40)[0]
                version_len = min(_unpack("I", raw, 48)[0], 16)
                unity_version = raw[52:52 + version_len].decode("utf-8", "replace").strip("\x00")
                product_len = min(_unpack("I", raw, 68)[0], 256)
                product_name = raw[72:72 + product_len].decode("utf-8", "replace").strip("\x00")
                capture.update(
                    {
                        "session_guid": "0x{:08x}".format(session_guid),
                        "runtime_platform_id": platform_id,
                        "platform": RUNTIME_PLATFORMS.get(
                            platform_id, "Platform{}".format(platform_id)
                        ),
                        "graphics_device_type_id": gfx_id,
                        "scripting_backend_id": backend_id,
                        "scripting_backend": SCRIPTING_BACKENDS.get(
                            backend_id, "Backend{}".format(backend_id)
                        ),
                        "physical_memory_bytes": physical,
                        "graphics_memory_bytes": graphics,
                        "time_since_startup_seconds": round(time_since_startup, 3),
                        "unity_version": unity_version,
                        "product_name": product_name,
                    }
                )
        if self.has_entry("Metadata_RecordDate"):
            ticks = self._entry_single_typed("Metadata_RecordDate", "q")[0]
            capture["record_date_ticks"] = ticks
            if ticks > 0:
                try:
                    epoch = datetime.datetime(1, 1, 1) + datetime.timedelta(
                        microseconds=ticks // 10
                    )
                    capture["captured_at"] = epoch.strftime("%Y-%m-%d %H:%M:%S")
                except (OverflowError, ValueError):
                    pass
        if self.has_entry("Metadata_UserMetadata"):
            try:
                raw = self._entry_raw("Metadata_UserMetadata")
                if len(raw) >= 4:
                    length = _unpack("i", raw, 0)[0]
                    if 0 <= length <= (len(raw) - 4) // 2:
                        text = raw[4:4 + length * 2].decode("utf-16-le", "replace")
                        capture["description"] = text
            except (SnapshotParseError, UnicodeError):
                pass
        if not capture.get("native_allocations_captured", True):
            warnings.append(
                "NativeAllocations were not captured; native allocation totals are unavailable."
            )
        return capture

    def _memory_stats_section(self):
        if not self.has_entry("ProfileTarget_MemoryStats"):
            return {}
        raw = self._entry_raw("ProfileTarget_MemoryStats")
        if len(raw) < 96:
            return {}
        values = _unpack("12Q", raw, 0)
        section = {"unit": "bytes"}
        for name, value in zip(MEMORY_STAT_FIELDS, values):
            section[name + "_bytes"] = value
            section[name + "_mb"] = _mb(value)
        return section

    def _roots_section(self):
        if not self.has_entry("NativeRootReferences_Id"):
            return None
        ids = self._entry_typed("NativeRootReferences_Id", "q")
        count = len(ids)
        if count == 0:
            return {
                "ids": array.array("q"),
                "id_to_index": {},
                "area": [],
                "object": [],
                "accumulated": array.array("Q"),
            }
        accumulated = self._entry_typed("NativeRootReferences_AccumulatedSize", "Q")
        area = self._entry_strings("NativeRootReferences_AreaName").all() \
            if self.has_entry("NativeRootReferences_AreaName") else [""] * count
        obj = self._entry_strings("NativeRootReferences_ObjectName").all() \
            if self.has_entry("NativeRootReferences_ObjectName") else [""] * count
        id_to_index = {}
        for index, root_id in enumerate(ids):
            if root_id > 0:  # ID 0 is unrooted, not System:ExecutableAndDlls
                id_to_index[root_id] = index
        return {
            "ids": ids,
            "id_to_index": id_to_index,
            "area": area,
            "object": obj,
            "accumulated": accumulated,
        }

    def _regions_section(self):
        if not self.has_entry("NativeMemoryRegions_AddressBase"):
            return None
        names = self._entry_strings("NativeMemoryRegions_Name").all() \
            if self.has_entry("NativeMemoryRegions_Name") else []
        count = len(names) if names else len(self._entry_typed(
            "NativeMemoryRegions_AddressBase", "Q"
        ))
        if count == 0:
            return None
        return {
            "count": count,
            "name": names,
            "size": self._entry_typed("NativeMemoryRegions_AddressSize", "Q"),
            "address": self._entry_typed("NativeMemoryRegions_AddressBase", "Q"),
            "parent": self._entry_typed("NativeMemoryRegions_ParentIndex", "i"),
            "first_allocation": self._entry_typed(
                "NativeMemoryRegions_FirstAllocationIndex", "i"
            ),
            "num_allocations": self._entry_typed(
                "NativeMemoryRegions_NumAllocations", "i"
            ),
            "alloc_count": [0] * count,
            "alloc_size": [0] * count,
            "alloc_full": [0] * count,
        }

    def _allocations_section(self, top_n, roots, regions, warnings):
        if not self.has_entry("NativeAllocations_Size"):
            warnings.append(
                "NativeAllocations were not captured; native allocation breakdown is unavailable."
            )
            return {
                "captured": False,
                "count": 0,
                "total_size_bytes": 0,
                "total_size_mb": 0.0,
                "overhead_bytes": 0,
                "padding_bytes": 0,
                "full_size_bytes": 0,
                "full_size_mb": 0.0,
                "allocation_sites_captured": False,
                "stack_traces_captured": False,
                "by_area": [],
                "by_root": [],
                "top_allocations": [],
            }

        sizes = self._entry_typed("NativeAllocations_Size", "Q")
        count = len(sizes)
        overhead = self._entry_typed("NativeAllocations_OverheadSize", "i") \
            if self.has_entry("NativeAllocations_OverheadSize") else array.array("i", [0] * count)
        padding = self._entry_typed("NativeAllocations_PaddingSize", "i") \
            if self.has_entry("NativeAllocations_PaddingSize") else array.array("i", [0] * count)
        root_refs = self._entry_typed("NativeAllocations_RootReferenceId", "q") \
            if self.has_entry("NativeAllocations_RootReferenceId") else array.array("q", [0] * count)
        region_indices = self._entry_typed("NativeAllocations_MemoryRegionIndex", "i") \
            if self.has_entry("NativeAllocations_MemoryRegionIndex") else array.array("i", [-1] * count)
        addresses = self._entry_typed("NativeAllocations_Address", "Q") \
            if self.has_entry("NativeAllocations_Address") else None

        total_size = sum(sizes)
        total_overhead = sum(overhead)
        total_padding = sum(padding)
        total_full = total_size + total_overhead + total_padding

        # Allocation sites / labels / callstacks.
        site_capture = self.has_entry("NativeAllocationSites_Id")
        site_ids = self._entry_typed("NativeAllocationSites_Id", "Q") \
            if site_capture else array.array("Q")
        site_label_index = self._entry_typed(
            "NativeAllocationSites_MemoryLabelIndex", "i"
        ) if site_capture and self.has_entry("NativeAllocationSites_MemoryLabelIndex") \
            else array.array("i")
        site_label_map = {}
        for i, site_id in enumerate(site_ids):
            if not site_id:
                continue
            if i < len(site_label_index):
                site_label_map[site_id] = site_label_index[i]
            else:
                site_label_map[site_id] = -1

        allocation_site_ids = self._entry_typed(
            "NativeAllocations_AllocationSiteId", "Q"
        ) if self.has_entry("NativeAllocations_AllocationSiteId") else None
        labels_available = bool(site_capture and len(site_ids) > 0 and allocation_site_ids is not None)
        if not labels_available:
            warnings.append(
                "NativeAllocationSites were not captured (CaptureFlags lacks "
                "NativeAllocationSites); per-allocation Memory Labels and native "
                "callstacks are unavailable. label_size_bytes still reports "
                "NativeMemoryLabels_Size totals."
            )

        root_id_to_index = roots["id_to_index"] if roots else {}
        root_area = roots["area"] if roots else []
        root_object = roots["object"] if roots else []
        root_acc = defaultdict(lambda: [0, 0, 0, 0])  # count,size,full,index
        area_stats = defaultdict(lambda: [0, 0, 0])
        area_acc = defaultdict(int)
        label_stats = defaultdict(lambda: [0, 0, 0])  # count,size,full
        site_stats = defaultdict(lambda: [0, 0, 0])
        top_heap = []

        label_names = self._entry_strings("NativeMemoryLabels_Name").all() \
            if self.has_entry("NativeMemoryLabels_Name") else []
        unknown_label = "<unknown>"

        for index in range(count):
            size = sizes[index]
            full = size + overhead[index] + padding[index]
            root_id = root_refs[index]
            root_index = root_id_to_index.get(root_id)
            if root_index is not None:
                stat = root_acc[root_index]
                stat[0] += 1
                stat[1] += size
                stat[2] += full
                area = root_area[root_index] if root_index < len(root_area) else ""
            else:
                area = "<unrooted>" if root_id <= 0 else "<unmatched>"
            astat = area_stats[area]
            astat[0] += 1
            astat[1] += size
            astat[2] += full

            region_index = region_indices[index]
            if regions is not None and 0 <= region_index < regions["count"]:
                regions["alloc_count"][region_index] += 1
                regions["alloc_size"][region_index] += size
                regions["alloc_full"][region_index] += full

            label_name = None
            if labels_available:
                site_id = allocation_site_ids[index]
                label_index = site_label_map.get(site_id, -1)
                if 0 < label_index < len(label_names):
                    label_name = label_names[label_index]
                else:
                    label_name = unknown_label
                lstat = label_stats[label_name]
                lstat[0] += 1
                lstat[1] += size
                lstat[2] += full
                if site_id:
                    sstat = site_stats[site_id]
                    sstat[0] += 1
                    sstat[1] += size
                    sstat[2] += full

            if len(top_heap) < top_n:
                heapq.heappush(top_heap, (full, index))
            elif full > top_heap[0][0]:
                heapq.heapreplace(top_heap, (full, index))

        # Area root accumulated sizes (Unity reported root totals).
        if roots:
            for i, value in enumerate(roots["accumulated"]):
                area = root_area[i] if i < len(root_area) else ""
                area_acc[area] += value

        by_area = []
        for area, stat in area_stats.items():
            by_area.append(
                {
                    "area": area,
                    "allocation_count": stat[0],
                    "size_bytes": stat[1],
                    "size_mb": _mb(stat[1]),
                    "full_bytes": stat[2],
                    "full_mb": _mb(stat[2]),
                    "root_accumulated_bytes": area_acc.get(area, 0),
                    "root_accumulated_mb": _mb(area_acc.get(area, 0)),
                }
            )
        by_area.sort(key=lambda item: item["full_bytes"], reverse=True)

        by_root = []
        if roots:
            for root_index, stat in root_acc.items():
                if root_index >= len(root_area):
                    continue
                accumulated = (
                    roots["accumulated"][root_index]
                    if root_index < len(roots["accumulated"])
                    else 0
                )
                by_root.append(
                    {
                        "area": root_area[root_index],
                        "object": root_object[root_index]
                        if root_index < len(root_object)
                        else "",
                        "allocation_count": stat[0],
                        "size_bytes": stat[1],
                        "size_mb": _mb(stat[1]),
                        "full_bytes": stat[2],
                        "full_mb": _mb(stat[2]),
                        "accumulated_size_bytes": accumulated,
                        "accumulated_size_mb": _mb(accumulated),
                    }
                )
        by_root.sort(key=lambda item: item["full_bytes"], reverse=True)

        top_allocations = []
        for full, index in sorted(top_heap, reverse=True):
            entry = {
                "index": index,
                "size_bytes": sizes[index],
                "overhead_bytes": overhead[index],
                "padding_bytes": padding[index],
                "full_bytes": full,
                "full_mb": _mb(full),
            }
            if addresses is not None:
                entry["address"] = "0x{:x}".format(addresses[index])
            root_index = root_id_to_index.get(root_refs[index])
            if root_index is not None and root_index < len(root_area):
                entry["area"] = root_area[root_index]
                entry["object"] = (
                    root_object[root_index] if root_index < len(root_object) else ""
                )
            if labels_available:
                site_id = allocation_site_ids[index]
                entry["allocation_site_id"] = site_id
                label_index = site_label_map.get(site_id, -1)
                entry["memory_label"] = (
                    label_names[label_index]
                    if 0 < label_index < len(label_names)
                    else unknown_label
                )
            top_allocations.append(entry)

        top_allocation_sites = []
        if labels_available and site_stats:
            callstack_available = (
                self.has_entry("NativeAllocationSites_CallstackSymbols")
                and self.has_entry("NativeCallstackSymbol_Symbol")
                and self.has_entry("NativeCallstackSymbol_ReadableStackTrace")
            )
            site_id_to_index = {site_id: i for i, site_id in enumerate(site_ids)}
            readable = None
            symbol_index = None
            if callstack_available:
                readable = self._entry_strings("NativeCallstackSymbol_ReadableStackTrace")
                symbol_ids = self._entry_typed("NativeCallstackSymbol_Symbol", "Q")
                symbol_index = {symbol_id: i for i, symbol_id in enumerate(symbol_ids)}
            selected = sorted(
                site_stats.items(), key=lambda item: item[1][2], reverse=True
            )[:top_n]
            for site_id, stat in selected:
                site_index = site_id_to_index.get(site_id)
                label_index = site_label_map.get(site_id, -1)
                item = {
                    "allocation_site_id": site_id,
                    "memory_label": (
                        label_names[label_index]
                        if 0 < label_index < len(label_names)
                        else unknown_label
                    ),
                    "allocation_count": stat[0],
                    "size_bytes": stat[1],
                    "size_mb": _mb(stat[1]),
                    "full_bytes": stat[2],
                    "full_mb": _mb(stat[2]),
                }
                if callstack_available and site_index is not None:
                    try:
                        raw = self._entry_element(
                            "NativeAllocationSites_CallstackSymbols", site_index
                        )
                        symbols = _array_from_bytes(raw, "Q")
                        lines = []
                        for symbol_id in symbols:
                            symbol_pos = symbol_index.get(symbol_id)
                            if symbol_pos is not None and symbol_pos < len(readable):
                                lines.append(readable[symbol_pos])
                            else:
                                lines.append("0x{:x}".format(symbol_id))
                        item["callstack"] = lines
                    except (SnapshotParseError, IndexError):
                        item["callstack"] = []
                top_allocation_sites.append(item)

        return {
            "captured": True,
            "count": count,
            "total_size_bytes": total_size,
            "total_size_mb": _mb(total_size),
            "overhead_bytes": total_overhead,
            "padding_bytes": total_padding,
            "full_size_bytes": total_full,
            "full_size_mb": _mb(total_full),
            "allocation_sites_captured": labels_available,
            "stack_traces_captured": bool(
                labels_available
                and self.has_entry("NativeAllocationSites_CallstackSymbols")
                and self.has_entry("NativeCallstackSymbol_Symbol")
            ),
            "by_area": by_area,
            "by_root": by_root[:top_n],
            "top_allocations": top_allocations,
            "top_allocation_sites": top_allocation_sites,
            "label_stats": dict(label_stats),
            "root_acc": root_acc,
        }

    def _labels_section(self, label_stats, warnings):
        if not self.has_entry("NativeMemoryLabels_Name"):
            return []
        names = self._entry_strings("NativeMemoryLabels_Name").all()
        sizes = self._entry_typed("NativeMemoryLabels_Size", "Q") \
            if self.has_entry("NativeMemoryLabels_Size") else None
        alloc_ids = self._entry_typed("NativeMemoryLabels_AllocatorIdentifier", "i") \
            if self.has_entry("NativeMemoryLabels_AllocatorIdentifier") else None
        has_sites = label_stats is not None and len(label_stats) > 0
        rows = []
        seen = set()
        for index, name in enumerate(names):
            allocated = label_stats.get(name) if has_sites else None
            row = {
                "name": name,
                "label_size_bytes": sizes[index] if sizes is not None and index < len(sizes) else None,
                "label_size_mb": _mb(sizes[index]) if sizes is not None and index < len(sizes) else None,
                "allocator_id": alloc_ids[index] if alloc_ids is not None and index < len(alloc_ids) else None,
                "allocated_bytes": allocated[1] if allocated else None,
                "allocated_mb": _mb(allocated[1]) if allocated else None,
                "allocation_count": allocated[0] if allocated else None,
                "full_bytes": allocated[2] if allocated else None,
                "full_mb": _mb(allocated[2]) if allocated else None,
            }
            rows.append(row)
            seen.add(name)
        if has_sites:
            for name, stat in label_stats.items():
                if name in seen:
                    continue
                rows.append(
                    {
                        "name": name,
                        "label_size_bytes": None,
                        "label_size_mb": None,
                        "allocator_id": None,
                        "allocated_bytes": stat[1],
                        "allocated_mb": _mb(stat[1]),
                        "allocation_count": stat[0],
                        "full_bytes": stat[2],
                        "full_mb": _mb(stat[2]),
                    }
                )
        rows.sort(
            key=lambda item: (
                item["allocated_bytes"] if item["allocated_bytes"] is not None else -1,
                item["label_size_bytes"] or 0,
            ),
            reverse=True,
        )
        return rows

    def _roots_output(self, top_n, roots, allocations):
        if not roots:
            return []
        stats = allocations.get("root_acc", {})
        rows = []
        for index, root_id in enumerate(roots["ids"]):
            accumulated = (
                roots["accumulated"][index]
                if index < len(roots["accumulated"])
                else 0
            )
            stat = stats.get(index, [0, 0, 0])
            rows.append(
                {
                    "id": root_id,
                    "area": roots["area"][index] if index < len(roots["area"]) else "",
                    "object": roots["object"][index]
                    if index < len(roots["object"])
                    else "",
                    "accumulated_size_bytes": accumulated,
                    "accumulated_size_mb": _mb(accumulated),
                    "allocation_count": stat[0],
                    "allocation_size_bytes": stat[1],
                    "allocation_size_mb": _mb(stat[1]),
                    "allocation_full_bytes": stat[2],
                    "allocation_full_mb": _mb(stat[2]),
                }
            )
        rows.sort(
            key=lambda item: max(
                item["accumulated_size_bytes"], item["allocation_full_bytes"]
            ),
            reverse=True,
        )
        return rows[:top_n]

    def _areas_output(self, roots, allocations):
        rows = allocations.get("by_area") or []
        return rows

    def _regions_output(self, top_n, regions):
        if not regions:
            return []
        rows = []
        for index in range(regions["count"]):
            num = regions["num_allocations"][index] if index < len(regions["num_allocations"]) else 0
            rows.append(
                {
                    "index": index,
                    "name": regions["name"][index] if index < len(regions["name"]) else "",
                    "address": "0x{:x}".format(regions["address"][index])
                    if index < len(regions["address"])
                    else None,
                    "address_size_bytes": regions["size"][index]
                    if index < len(regions["size"])
                    else 0,
                    "address_size_mb": _mb(regions["size"][index])
                    if index < len(regions["size"])
                    else 0.0,
                    "parent_index": regions["parent"][index]
                    if index < len(regions["parent"])
                    else -1,
                    "first_allocation_index": regions["first_allocation"][index]
                    if index < len(regions["first_allocation"])
                    else 0,
                    "num_allocations": num,
                    "allocation_count": regions["alloc_count"][index],
                    "allocation_size_bytes": regions["alloc_size"][index],
                    "allocation_size_mb": _mb(regions["alloc_size"][index]),
                    "allocation_full_bytes": regions["alloc_full"][index],
                    "allocation_full_mb": _mb(regions["alloc_full"][index]),
                }
            )
        rows.sort(
            key=lambda item: max(
                item["address_size_bytes"], item["allocation_full_bytes"]
            ),
            reverse=True,
        )
        return rows[:top_n]

    def _native_objects_section(self, top_n):
        if not self.has_entry("NativeObjects_Size"):
            return {}, []
        sizes = self._entry_typed("NativeObjects_Size", "Q")
        count = len(sizes)
        type_indices = self._entry_typed("NativeObjects_NativeTypeArrayIndex", "i") \
            if self.has_entry("NativeObjects_NativeTypeArrayIndex") else array.array("i", [-1] * count)
        type_names = self._entry_strings("NativeTypes_Name").all() \
            if self.has_entry("NativeTypes_Name") else []
        names = self._entry_strings("NativeObjects_Name").all() \
            if self.has_entry("NativeObjects_Name") else [""] * count
        type_stats = defaultdict(lambda: [0, 0])
        top_objects = []
        total_size = 0
        for index in range(count):
            size = sizes[index]
            total_size += size
            type_index = type_indices[index] if index < len(type_indices) else -1
            type_name = (
                type_names[type_index]
                if 0 <= type_index < len(type_names)
                else "<unknown>"
            )
            stat = type_stats[type_name]
            stat[0] += 1
            stat[1] += size
            full = size
            if len(top_objects) < top_n:
                heapq.heappush(top_objects, (full, index, type_name))
            elif full > top_objects[0][0]:
                heapq.heapreplace(top_objects, (full, index, type_name))
        types = [
            {
                "type": name,
                "count": stat[0],
                "size_bytes": stat[1],
                "size_mb": _mb(stat[1]),
            }
            for name, stat in type_stats.items()
        ]
        types.sort(key=lambda item: item["size_bytes"], reverse=True)
        objects = [
            {
                "index": index,
                "type": type_name,
                "name": names[index] if index < len(names) else "",
                "size_bytes": size,
                "size_mb": _mb(size),
            }
            for size, index, type_name in sorted(top_objects, reverse=True)
        ]
        return {
            "captured": True,
            "count": count,
            "total_size_bytes": total_size,
            "total_size_mb": _mb(total_size),
            "top": objects,
        }, types[:top_n]

    def _allocators_section(self):
        if not self.has_entry("NativeAllocatorInfo_AllocatorName"):
            return []
        names = self._entry_strings("NativeAllocatorInfo_AllocatorName").all()
        count = len(names)
        if count == 0:
            return []
        used = self._entry_typed("NativeAllocatorInfo_UsedSize", "Q") \
            if self.has_entry("NativeAllocatorInfo_UsedSize") else None
        reserved = self._entry_typed("NativeAllocatorInfo_ReservedSize", "Q") \
            if self.has_entry("NativeAllocatorInfo_ReservedSize") else None
        overhead = self._entry_typed("NativeAllocatorInfo_OverheadSize", "Q") \
            if self.has_entry("NativeAllocatorInfo_OverheadSize") else None
        peak = self._entry_typed("NativeAllocatorInfo_PeakUsedSize", "Q") \
            if self.has_entry("NativeAllocatorInfo_PeakUsedSize") else None
        alloc_count = self._entry_typed("NativeAllocatorInfo_AllocationCount", "Q") \
            if self.has_entry("NativeAllocatorInfo_AllocationCount") else None
        ids = self._entry_typed("NativeAllocatorInfo_Identifier", "i") \
            if self.has_entry("NativeAllocatorInfo_Identifier") else None
        flags = self._entry_typed("NativeAllocatorInfo_Flags", "I") \
            if self.has_entry("NativeAllocatorInfo_Flags") else None
        rows = []
        for index, name in enumerate(names):
            rows.append(
                {
                    "name": name,
                    "identifier": ids[index] if ids is not None and index < len(ids) else None,
                    "used_bytes": used[index] if used is not None and index < len(used) else None,
                    "used_mb": _mb(used[index]) if used is not None and index < len(used) else None,
                    "reserved_bytes": reserved[index] if reserved is not None and index < len(reserved) else None,
                    "reserved_mb": _mb(reserved[index]) if reserved is not None and index < len(reserved) else None,
                    "overhead_bytes": overhead[index] if overhead is not None and index < len(overhead) else None,
                    "peak_used_bytes": peak[index] if peak is not None and index < len(peak) else None,
                    "allocation_count": alloc_count[index] if alloc_count is not None and index < len(alloc_count) else None,
                    "flags": flags[index] if flags is not None and index < len(flags) else None,
                }
            )
        rows.sort(key=lambda item: item["used_bytes"] or 0, reverse=True)
        return rows

    def _system_memory_section(self, top_n):
        if not self.has_entry("SystemMemoryRegions_Address"):
            return {}
        addresses = self._entry_typed("SystemMemoryRegions_Address", "Q")
        count = len(addresses)
        sizes = self._entry_typed("SystemMemoryRegions_Size", "Q") \
            if self.has_entry("SystemMemoryRegions_Size") else array.array("Q", [0] * count)
        resident = self._entry_typed("SystemMemoryRegions_Resident", "Q") \
            if self.has_entry("SystemMemoryRegions_Resident") else array.array("Q", [0] * count)
        region_type = self._entry_typed("SystemMemoryRegions_Type", "H") \
            if self.has_entry("SystemMemoryRegions_Type") else array.array("H", [0] * count)
        names = self._entry_strings("SystemMemoryRegions_Name").all() \
            if self.has_entry("SystemMemoryRegions_Name") else [""] * count

        by_type = defaultdict(lambda: [0, 0, 0])
        by_name = defaultdict(lambda: [0, 0, 0, 0])  # count,size,resident,type
        top_regions = []
        total_size = 0
        total_resident = 0
        for index in range(count):
            size = sizes[index] if index < len(sizes) else 0
            res = resident[index] if index < len(resident) else 0
            type_id = region_type[index] if index < len(region_type) else 0
            type_name = MEMORY_REGION_TYPES.get(type_id, "Type{}".format(type_id))
            total_size += size
            total_resident += res
            tstat = by_type[type_name]
            tstat[0] += 1
            tstat[1] += size
            tstat[2] += res
            raw_name = names[index] if index < len(names) else ""
            name = raw_name or "<unnamed>"
            nstat = by_name[name]
            nstat[0] += 1
            nstat[1] += size
            nstat[2] += res
            nstat[3] = type_id
            entry = (res, index)
            if len(top_regions) < top_n:
                heapq.heappush(top_regions, entry)
            elif res > top_regions[0][0]:
                heapq.heapreplace(top_regions, entry)
        types = [
            {
                "type": name,
                "count": stat[0],
                "size_bytes": stat[1],
                "size_mb": _mb(stat[1]),
                "resident_bytes": stat[2],
                "resident_mb": _mb(stat[2]),
            }
            for name, stat in by_type.items()
        ]
        types.sort(key=lambda item: item["resident_bytes"], reverse=True)
        grouped = [
            {
                "name": name,
                "count": stat[0],
                "size_bytes": stat[1],
                "size_mb": _mb(stat[1]),
                "resident_bytes": stat[2],
                "resident_mb": _mb(stat[2]),
                "type": MEMORY_REGION_TYPES.get(stat[3], "Type{}".format(stat[3])),
            }
            for name, stat in by_name.items()
        ]
        grouped.sort(key=lambda item: item["resident_bytes"], reverse=True)
        regions = [
            {
                "index": index,
                "name": names[index] if index < len(names) else "",
                "address": "0x{:x}".format(addresses[index]),
                "size_bytes": sizes[index] if index < len(sizes) else 0,
                "size_mb": _mb(sizes[index]) if index < len(sizes) else 0.0,
                "resident_bytes": resident[index] if index < len(resident) else 0,
                "resident_mb": _mb(resident[index]) if index < len(resident) else 0.0,
                "type": MEMORY_REGION_TYPES.get(
                    region_type[index] if index < len(region_type) else 0,
                    "Type{}".format(region_type[index] if index < len(region_type) else 0),
                ),
            }
            for _, index in sorted(top_regions, reverse=True)
        ]
        return {
            "region_count": count,
            "total_size_bytes": total_size,
            "total_size_mb": _mb(total_size),
            "total_resident_bytes": total_resident,
            "total_resident_mb": _mb(total_resident),
            "by_type": types,
            "top_names": grouped[:top_n],
            "top_regions_by_resident": regions,
        }

    def _gfx_resources_section(self):
        if not self.has_entry("NativeGfxResourceReferences_Id"):
            return {}
        ids = self._entry_typed("NativeGfxResourceReferences_Id", "Q")
        sizes = self._entry_typed("NativeGfxResourceReferences_Size", "Q") \
            if self.has_entry("NativeGfxResourceReferences_Size") else None
        return {
            "count": len(ids),
            "total_size_bytes": sum(sizes) if sizes is not None else None,
            "total_size_mb": _mb(sum(sizes)) if sizes is not None else None,
        }


def parse_snapshot(path, top_n=DEFAULT_TOP_N):
    """Parse a new-format .snap file and return a JSON-serialisable dict."""
    if os.fspath(path).lower().endswith('.snapshot'):
        from perfcattle.unity.snapshot_stream import convert_snapshot
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, 'memory.snap')
            try:
                convert_snapshot(path, target)
            except ValueError as exc:
                raise SnapshotParseError('Unsupported legacy or invalid protocol stream: {}'.format(exc)) from exc
            data = parse_snapshot(target, top_n)
            data['source'].update(file=os.path.basename(path), size_bytes=os.path.getsize(path),
                                  snapshot_format='playerconnection-v16')
            return data
    with NewSnapshotReader(path) as reader:
        return reader.summary(top_n=top_n)


def build_snapshot_json(path, top_n=DEFAULT_TOP_N):
    return parse_snapshot(path, top_n=top_n)


def snapshot_json_path(snapshot_path):
    return os.fspath(snapshot_path) + ".json"


def cached_snapshot_json(snapshot_path, top_n=DEFAULT_TOP_N):
    """Return cached JSON path if it is newer than the snapshot and options match."""
    output = snapshot_json_path(snapshot_path)
    try:
        if os.path.islink(output) or os.path.getmtime(output) < os.path.getmtime(snapshot_path):
            return None
        with open(output, "r", encoding="utf-8") as fp:
            payload = json.load(fp)
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("format") != FORMAT or payload.get("format_version") != FORMAT_VERSION:
        return None
    if (payload.get("options") or {}).get("top_n") != top_n:
        return None
    return output


def write_snapshot_json(snapshot_path, output_path=None, top_n=DEFAULT_TOP_N, force=False):
    """Write the parsed snapshot JSON next to the snapshot (cached by mtime)."""
    output = output_path or snapshot_json_path(snapshot_path)
    if not force:
        cached = cached_snapshot_json(snapshot_path, top_n=top_n)
        if cached and cached == output:
            return cached
    payload = build_snapshot_json(snapshot_path, top_n=top_n)
    os.makedirs(os.path.dirname(os.path.abspath(output)), exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', delete=False,
                                         dir=os.path.dirname(os.path.abspath(output))) as fp:
            tmp = fp.name
            json.dump(payload, fp, ensure_ascii=False, indent=2, allow_nan=False)
        os.replace(tmp, output)
        return output
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)
