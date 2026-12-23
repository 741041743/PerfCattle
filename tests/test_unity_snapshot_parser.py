"""PerfCattle's own parser for new-format Unity .snap snapshots."""
import json
import os

import pytest

from perfcattle.unity.snapshot_parser import (
    FORMAT,
    SnapshotParseError,
    build_snapshot_json,
    cached_snapshot_json,
    parse_snapshot,
    snapshot_json_path,
    write_snapshot_json,
)
from tests.snapshot_fixture import build_snapshot


def test_parse_new_snapshot_with_allocations_labels_and_callstacks(tmp_path):
    path = str(tmp_path / "memory_test.snap")
    build_snapshot(path)

    data = parse_snapshot(path, top_n=10)

    assert data["format"] == FORMAT
    assert data["source"]["snapshot_format"] == "new"
    assert data["source"]["snapshot_format_version"] == 16

    capture = data["capture"]
    assert capture["capture_flags"] == 31
    assert capture["capture_flag_names"] == [
        "ManagedObjects",
        "NativeObjects",
        "NativeAllocations",
        "NativeAllocationSites",
        "NativeStackTraces",
    ]
    assert capture["unity_version"] == "2022.3.62f2"
    assert capture["product_name"] == "TestGame"
    assert capture["platform"] == "Android"
    assert capture["scripting_backend"] == "IL2CPP"
    assert capture["description"] == "测试快照"
    assert capture["captured_at"] == "2026-11-18 02:46:13"
    assert capture["native_allocations_captured"] is True

    assert data["memory_stats"]["total_used_bytes"] == 8000
    assert data["memory_stats"]["graphics_used_mb"] == pytest.approx(0.005, abs=1e-6)

    alloc = data["native_allocations"]
    assert alloc["count"] == 4
    assert alloc["total_size_bytes"] == 7680
    assert alloc["overhead_bytes"] == 120
    assert alloc["padding_bytes"] == 15
    assert alloc["full_size_bytes"] == 7815
    assert alloc["allocation_sites_captured"] is True
    assert alloc["stack_traces_captured"] is True
    assert alloc["by_area"][0]["area"] == "Audio"
    assert alloc["by_area"][0]["allocation_count"] == 2
    assert alloc["by_area"][0]["size_bytes"] == 6144
    assert alloc["by_area"][0]["full_bytes"] == 6252
    assert alloc["top_allocations"][0]["memory_label"] == "Audio"
    assert alloc["top_allocations"][0]["object"] == "FMOD"

    labels = {row["name"]: row for row in data["memory_labels"]}
    assert labels["Audio"]["label_size_bytes"] == 6000
    assert labels["Audio"]["allocated_bytes"] == 4608
    assert labels["Audio"]["allocation_count"] == 2
    assert labels["Audio"]["full_bytes"] == 4689
    assert labels["Texture"]["allocated_bytes"] == 2048
    assert labels["<unknown>"]["allocated_bytes"] == 1024
    assert labels["<unknown>"]["allocation_count"] == 1

    sites = alloc["top_allocation_sites"]
    assert sites[0]["allocation_site_id"] == 100
    assert sites[0]["memory_label"] == "Audio"
    assert sites[0]["callstack"] == [
        "libfmod.so!FMOD_System_Create",
        "libfmod.so!FMOD_Memory_Initialize",
    ]
    assert sites[1]["callstack"] == ["UnityAudio!LoadBank"]

    roots = {row["object"]: row for row in data["native_roots"]}
    assert roots["FMOD"]["accumulated_size_bytes"] == 5000
    assert roots["FMOD"]["allocation_size_bytes"] == 6144

    regions = data["memory_regions"]
    assert regions[0]["name"].startswith("ALLOC_DEFAULT_MAIN")
    assert regions[0]["allocation_count"] == 2
    assert regions[0]["allocation_full_bytes"] == 6252

    allocators = {row["name"]: row for row in data["allocators"]}
    assert allocators["ALLOC_DEFAULT"]["used_bytes"] == 5000
    assert allocators["ALLOC_GPU"]["reserved_bytes"] == 4000

    objects = data["native_objects"]
    assert objects["count"] == 4
    assert objects["total_size_bytes"] == 4200
    types = {row["type"]: row for row in data["native_object_types"]}
    assert types["Texture2D"]["count"] == 2
    assert types["Texture2D"]["size_bytes"] == 1500

    system = data["system_memory"]
    assert system["region_count"] == 2
    assert system["total_resident_bytes"] == 100000
    assert system["by_type"][0]["resident_bytes"] == 80000
    assert system["top_names"][0]["name"] == "[anon:scudo]"


def test_parse_snapshot_without_allocation_sites_warns(tmp_path):
    path = str(tmp_path / "memory_nosites.snap")
    build_snapshot(path, capture_flags=7, with_sites=False)

    data = parse_snapshot(path)

    assert data["capture"]["allocation_sites_captured"] is False
    assert data["native_allocations"]["allocation_sites_captured"] is False
    assert data["native_allocations"]["count"] == 4
    assert data["warnings"]
    assert "NativeAllocationSites" in data["warnings"][0]
    labels = {row["name"]: row for row in data["memory_labels"]}
    assert labels["Audio"]["label_size_bytes"] == 6000
    assert labels["Audio"]["allocated_bytes"] is None
    assert labels["Audio"]["allocation_count"] is None


def test_parse_rejects_legacy_and_corrupt_snapshots(tmp_path):
    legacy = tmp_path / "legacy.snapshot"
    legacy.write_bytes(b"\x01\xed\xbc\xfa" + b"\x00" * 64)
    with pytest.raises(SnapshotParseError) as legacy_error:
        parse_snapshot(str(legacy))
    assert "legacy" in str(legacy_error.value)

    unknown = tmp_path / "unknown.snap"
    unknown.write_bytes(b"nothing here" * 8)
    with pytest.raises(SnapshotParseError):
        parse_snapshot(str(unknown))

    good = tmp_path / "good.snap"
    build_snapshot(str(good))
    truncated = tmp_path / "truncated.snap"
    truncated.write_bytes(good.read_bytes()[:-20])
    with pytest.raises(SnapshotParseError):
        parse_snapshot(str(truncated))


def test_write_snapshot_json_is_cached_by_mtime_and_options(tmp_path):
    snap = tmp_path / "memory_1.snap"
    build_snapshot(str(snap))

    output = write_snapshot_json(str(snap))
    assert output == snapshot_json_path(str(snap))
    assert cached_snapshot_json(str(snap)) == output
    payload = json.loads(open(output, encoding="utf-8").read())
    assert payload["format"] == FORMAT
    assert payload["native_allocations"]["count"] == 4

    first_mtime = os.path.getmtime(output)
    assert write_snapshot_json(str(snap)) == output
    assert os.path.getmtime(output) == first_mtime

    assert cached_snapshot_json(str(snap), top_n=5) is None
    write_snapshot_json(str(snap), top_n=5)
    payload = json.loads(open(output, encoding="utf-8").read())
    assert payload["options"]["top_n"] == 5


def test_build_snapshot_json_matches_parse_snapshot(tmp_path):
    snap = tmp_path / "memory_1.snap"
    build_snapshot(str(snap))
    assert build_snapshot_json(str(snap), top_n=3) == parse_snapshot(
        str(snap), top_n=3
    )
