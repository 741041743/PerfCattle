"""Tests for the versioned PerfCattle GPU capture schema (schema v1)."""

import copy
import json
from pathlib import Path

import pytest

from perfcattle.gpu import schema
from perfcattle.gpu.schema import (
    CAPTURE_FORMAT,
    CAPTURE_FORMAT_VERSION,
    SUPPORTED_APIS,
    CaptureSchemaError,
    load_capture_json,
    parse_capture_binary,
    require_valid_capture,
    summarize_capture,
    validate_capture,
    validate_capture_files,
)
from tests.gpu_capture_helpers import encode_capture_binary, write_capture_files


def make_document():
    return {
        "format": "perfcattle-gpu-capture",
        "format_version": 1,
        "api": "d3d11",
        "adapter": {
            "vendor_id": 0x10DE,
            "device_id": 0x2484,
            "description": "Synthetic GPU",
        },
        "frame": {"index": 7, "begin_ns": 1000, "end_ns": 26000},
        "resources": [
            {
                "id": 1,
                "kind": "texture2d",
                "name": "albedo",
                "width": 1920,
                "height": 1080,
                "depth": 1,
                "format": "DXGI_FORMAT_R8G8B8A8_UNORM",
                "length": 0,
                "stride": 0,
                "details": {"bind_flags": 32},
            },
            {
                "id": 2,
                "kind": "buffer",
                "name": "vertex_buffer",
                "width": 0,
                "height": 0,
                "depth": 0,
                "format": "",
                "length": 4096,
                "stride": 32,
                "details": {},
            },
        ],
        "events": [
            {
                "index": 0,
                "kind": "bind",
                "name": "bind rtv",
                "timestamp_ns": 2000,
                "details": {"slot": 0},
            },
            {
                "index": 1,
                "kind": "draw",
                "name": "draw indexed",
                "timestamp_ns": 3000,
                "details": {"indices": 36, "instances": 1},
            },
            {
                "index": 2,
                "kind": "draw",
                "name": "draw 2",
                "timestamp_ns": 3500,
                "details": {},
            },
            {
                "index": 3,
                "kind": "dispatch",
                "name": "dispatch",
                "timestamp_ns": 4000,
                "details": {"groups_x": 4},
            },
        ],
        "warnings": ["synthetic warning"],
        "complete": True,
    }


def test_constants():
    assert CAPTURE_FORMAT == "perfcattle-gpu-capture"
    assert CAPTURE_FORMAT_VERSION == 1
    assert set(SUPPORTED_APIS) == {"d3d11", "vulkan", "gles", "d3d12"}


def test_valid_document_passes_validation():
    doc = make_document()
    assert validate_capture(doc) == []
    assert require_valid_capture(doc) is None


@pytest.mark.parametrize("api", ["d3d11", "vulkan", "gles", "d3d12"])
def test_all_supported_apis_are_valid(api):
    doc = make_document()
    doc["api"] = api
    assert validate_capture(doc) == []


@pytest.mark.parametrize(
    "field",
    [
        "format",
        "format_version",
        "api",
        "adapter",
        "frame",
        "resources",
        "events",
        "warnings",
        "complete",
    ],
)
def test_missing_required_top_level_field_is_error(field):
    doc = make_document()
    del doc[field]
    errors = validate_capture(doc)
    assert errors
    assert any(field in error for error in errors)
    with pytest.raises(CaptureSchemaError) as exc_info:
        require_valid_capture(doc)
    assert field in str(exc_info.value)


@pytest.mark.parametrize(
    "mutator, token",
    [
        (lambda d: d.update(format=123), "format"),
        (lambda d: d.update(format="other-capture"), "format"),
        (lambda d: d.update(format_version="1"), "format_version"),
        (lambda d: d.update(format_version=True), "format_version"),
        (lambda d: d.update(format_version=2), "format_version"),
        (lambda d: d.update(api="metal"), "api"),
        (lambda d: d.update(api=None), "api"),
        (lambda d: d.update(adapter=[]), "adapter"),
        (lambda d: d["adapter"].pop("vendor_id"), "adapter.vendor_id"),
        (lambda d: d["adapter"].update(device_id="0"), "adapter.device_id"),
        (lambda d: d["adapter"].update(vendor_id=-1), "adapter.vendor_id"),
        (lambda d: d["adapter"].update(description=5), "adapter.description"),
        (lambda d: d.update(frame="frame"), "frame"),
        (lambda d: d["frame"].pop("index"), "frame.index"),
        (lambda d: d["frame"].update(begin_ns="0"), "frame.begin_ns"),
        (lambda d: d["frame"].update(end_ns=-1), "frame.end_ns"),
        (lambda d: d["frame"].update(end_ns=True), "frame.end_ns"),
        (lambda d: d.update(resources={}), "resources"),
        (lambda d: d.update(events="events"), "events"),
        (lambda d: d.update(warnings="oops"), "warnings"),
        (lambda d: d.update(warnings=[1]), "warnings[0]"),
        (lambda d: d.update(complete="true"), "complete"),
        (lambda d: d.update(complete=1), "complete"),
        (lambda d: d.update(resources=["not-an-object"]), "resources[0]"),
        (lambda d: d["resources"][0].pop("id"), "resources[0].id"),
        (lambda d: d["resources"][0].pop("kind"), "resources[0].kind"),
        (lambda d: d["resources"][0].update(id=-1), "resources[0].id"),
        (lambda d: d["resources"][0].update(id=True), "resources[0].id"),
        (lambda d: d["resources"][0].update(kind=""), "resources[0].kind"),
        (lambda d: d["resources"][0].update(width="1920"), "resources[0].width"),
        (lambda d: d["resources"][0].update(depth=-1), "resources[0].depth"),
        (lambda d: d["resources"][0].update(format=1), "resources[0].format"),
        (lambda d: d["resources"][0].update(length="0"), "resources[0].length"),
        (lambda d: d["resources"][0].update(stride=1.5), "resources[0].stride"),
        (lambda d: d["resources"][0].update(details=[]), "resources[0].details"),
        (lambda d: d["resources"][0].update(name=5), "resources[0].name"),
        (lambda d: d.update(events=["not-an-object"]), "events[0]"),
        (lambda d: d["events"][0].pop("index"), "events[0].index"),
        (lambda d: d["events"][0].pop("kind"), "events[0].kind"),
        (lambda d: d["events"][0].pop("timestamp_ns"), "events[0].timestamp_ns"),
        (lambda d: d["events"][0].update(index=-1), "events[0].index"),
        (lambda d: d["events"][0].update(index=True), "events[0].index"),
        (lambda d: d["events"][0].update(kind=""), "events[0].kind"),
        (lambda d: d["events"][0].update(timestamp_ns="2000"), "events[0].timestamp_ns"),
        (lambda d: d["events"][0].update(timestamp_ns=-5), "events[0].timestamp_ns"),
        (lambda d: d["events"][0].update(details="details"), "events[0].details"),
        (lambda d: d["events"][0].update(name=1), "events[0].name"),
        (lambda d: d["adapter"].update(vendor_id=2**32), "adapter.vendor_id"),
        (lambda d: d["adapter"].update(device_id=2**32), "adapter.device_id"),
        (lambda d: d["frame"].update(index=2**32), "frame.index"),
        (lambda d: d["frame"].update(begin_ns=2**64), "frame.begin_ns"),
        (lambda d: d["frame"].update(end_ns=2**64), "frame.end_ns"),
        (lambda d: d["resources"][0].update(id=2**32), "resources[0].id"),
        (lambda d: d["resources"][0].update(width=2**32), "resources[0].width"),
        (lambda d: d["resources"][0].update(height=2**32), "resources[0].height"),
        (lambda d: d["resources"][0].update(depth=2**32), "resources[0].depth"),
        (lambda d: d["resources"][0].update(length=2**64), "resources[0].length"),
        (lambda d: d["resources"][0].update(stride=2**32), "resources[0].stride"),
        (lambda d: d["events"][0].update(index=2**32), "events[0].index"),
        (lambda d: d["events"][0].update(timestamp_ns=2**64), "events[0].timestamp_ns"),
    ],
)
def test_wrong_type_or_invalid_field_is_error(mutator, token):
    doc = make_document()
    mutator(doc)
    errors = validate_capture(doc)
    assert errors
    assert any(token in error for error in errors), errors


def test_numeric_field_upper_bounds_are_accepted():
    doc = make_document()
    doc["adapter"] = {
        "vendor_id": 2**32 - 1,
        "device_id": 2**32 - 1,
        "description": "",
    }
    doc["frame"] = {"index": 2**32 - 1, "begin_ns": 0, "end_ns": 2**64 - 1}
    doc["resources"] = [{
        "id": 2**32 - 1,
        "kind": "buffer",
        "width": 2**32 - 1,
        "height": 2**32 - 1,
        "depth": 2**32 - 1,
        "length": 2**64 - 1,
        "stride": 2**32 - 1,
    }]
    doc["events"] = [{
        "index": 2**32 - 1,
        "kind": "draw",
        "timestamp_ns": 2**64 - 1,
    }]
    assert validate_capture(doc) == []


def test_unknown_fields_are_tolerated():
    doc = make_document()
    doc["future_top_level"] = {"nested": [1, 2, 3]}
    doc["adapter"]["future_adapter_field"] = "ignored"
    doc["frame"]["future_frame_field"] = True
    doc["resources"][0]["future_resource_field"] = {"x": 1}
    doc["events"][0]["future_event_field"] = [1, 2, 3]
    doc["resources"][0]["details"]["future_detail"] = 1
    assert validate_capture(doc) == []


def test_incomplete_capture_is_structurally_valid():
    doc = make_document()
    doc["complete"] = False
    assert validate_capture(doc) == []
    assert require_valid_capture(doc) is None


def test_optional_record_fields_may_be_omitted():
    doc = make_document()
    doc["resources"] = [{"id": 1, "kind": "texture2d"}]
    doc["events"] = [{"index": 0, "kind": "draw", "timestamp_ns": 5}]
    assert validate_capture(doc) == []


def test_validate_non_object_document():
    errors = validate_capture([])
    assert errors
    assert "object" in errors[0]
    with pytest.raises(CaptureSchemaError):
        require_valid_capture([])


def test_require_valid_capture_aggregates_errors():
    doc = make_document()
    doc["format"] = "bad"
    doc["complete"] = "yes"
    with pytest.raises(CaptureSchemaError) as exc_info:
        require_valid_capture(doc)
    message = str(exc_info.value)
    assert "format" in message
    assert "complete" in message


def test_summarize_capture_counts_and_duration():
    summary = summarize_capture(make_document())
    assert summary["format"] == "perfcattle-gpu-capture"
    assert summary["format_version"] == 1
    assert summary["api"] == "d3d11"
    assert summary["complete"] is True
    assert summary["frame_index"] == 7
    assert summary["frame_duration_ns"] == 25000
    assert summary["event_count"] == 4
    assert summary["event_counts"] == {"bind": 1, "draw": 2, "dispatch": 1}
    assert summary["draw_count"] == 2
    assert summary["dispatch_count"] == 1
    assert summary["resource_count"] == 2
    assert summary["resource_counts"] == {"texture2d": 1, "buffer": 1}
    assert summary["warning_count"] == 1


def test_summarize_handles_invalid_frame_duration_and_incomplete():
    doc = make_document()
    doc["complete"] = False
    doc["frame"] = {"index": 0, "begin_ns": 500, "end_ns": 100}
    summary = summarize_capture(doc)
    assert summary["complete"] is False
    assert summary["frame_duration_ns"] is None

    doc["frame"] = {"index": 0, "begin_ns": 100, "end_ns": 100}
    assert summarize_capture(doc)["frame_duration_ns"] == 0


def test_summarize_empty_capture():
    doc = make_document()
    doc["resources"] = []
    doc["events"] = []
    doc["warnings"] = []
    summary = summarize_capture(doc)
    assert summary["event_count"] == 0
    assert summary["event_counts"] == {}
    assert summary["draw_count"] == 0
    assert summary["dispatch_count"] == 0
    assert summary["resource_count"] == 0
    assert summary["resource_counts"] == {}
    assert summary["warning_count"] == 0


def test_summarize_rejects_non_object():
    with pytest.raises(CaptureSchemaError):
        summarize_capture([])


def test_validate_does_not_mutate_document():
    doc = make_document()
    before = copy.deepcopy(doc)
    validate_capture(doc)
    summarize_capture(doc)
    assert doc == before


def test_load_capture_json_from_file(tmp_path):
    doc = make_document()
    path = tmp_path / "capture.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    assert load_capture_json(path) == doc


def test_load_capture_json_from_directory(tmp_path):
    doc = make_document()
    (tmp_path / "capture.json").write_text(json.dumps(doc), encoding="utf-8")
    assert load_capture_json(tmp_path) == doc


def test_load_capture_json_rejects_invalid_json(tmp_path):
    path = tmp_path / "capture.json"
    path.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(CaptureSchemaError):
        load_capture_json(path)


def test_load_capture_json_rejects_non_object(tmp_path):
    path = tmp_path / "capture.json"
    path.write_text("[1, 2, 3]", encoding="utf-8")
    with pytest.raises(CaptureSchemaError):
        load_capture_json(path)


def test_load_capture_json_rejects_nonstandard_constants(tmp_path):
    path = tmp_path / "capture.json"
    path.write_text('{"format": NaN}', encoding="utf-8")
    with pytest.raises(CaptureSchemaError):
        load_capture_json(path)


def test_load_capture_json_rejects_missing_file(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_capture_json(tmp_path / "missing.json")


def test_loaded_fixture_validates_and_summarizes(tmp_path):
    doc = make_document()
    path = tmp_path / "capture.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    loaded = load_capture_json(path)
    assert validate_capture(loaded) == []
    summary = summarize_capture(loaded)
    assert summary["draw_count"] == 2
    assert summary["resource_count"] == 2


def test_native_generated_fixture_validates_and_summarizes():
    """Validate the capture.json produced by the C++ CaptureWriter.

    Regenerate with:
      PERFCATTLE_FIXTURE_DIR=tests/fixtures \\
        native/build/test_capture_schema --gtest_filter=*GeneratesCrossLanguageFixture*
    (writes tests/fixtures/gpu_capture_v1.json from the C++ CaptureWriter)
    """
    fixture_path = Path(__file__).resolve().parent / "fixtures" / "gpu_capture_v1.json"
    loaded = load_capture_json(fixture_path)
    assert validate_capture(loaded) == []
    summary = summarize_capture(loaded)
    assert summary["format"] == CAPTURE_FORMAT
    assert summary["format_version"] == CAPTURE_FORMAT_VERSION
    assert summary["api"] == "d3d11"
    assert summary["complete"] is True
    assert summary["frame_index"] == 7
    assert summary["frame_duration_ns"] == 25000
    assert summary["resource_count"] == 1
    assert summary["resource_counts"] == {"texture2d": 1}
    assert summary["event_count"] == 1
    assert summary["event_counts"] == {"draw": 1}
    assert summary["draw_count"] == 1
    assert summary["warning_count"] == 0
    assert loaded["warnings"] == []
    assert loaded["adapter"] == {
        "vendor_id": 0x10DE,
        "device_id": 0x2484,
        "description": "Synthetic GPU",
    }


def test_d3d12_capture_validates_and_summarizes():
    doc = make_document()
    doc["api"] = "d3d12"
    doc["resources"].append(
        {"id": 3, "kind": "pipeline_state", "name": "pso", "details": {}}
    )
    assert validate_capture(doc) == []
    require_valid_capture(doc)
    summary = summarize_capture(doc)
    assert summary["api"] == "d3d12"
    assert summary["resource_counts"]["pipeline_state"] == 1


# ------------------------------------------------ binary capture validation


def test_parse_capture_binary_accepts_valid_capture():
    doc = make_document()
    info = parse_capture_binary(encode_capture_binary(doc))
    assert info["valid"] is True
    assert info["complete"] is True
    assert info["api"] == "d3d11"
    assert info["format_version"] == 1
    assert info["record_count"] == len(doc["resources"]) + len(doc["events"]) + len(doc["warnings"])
    assert info["errors"] == []


def test_parse_capture_binary_reports_incomplete_end_record():
    doc = make_document()
    doc["complete"] = False
    info = parse_capture_binary(encode_capture_binary(doc))
    assert info["valid"] is True
    assert info["saw_end"] is True
    assert info["end_complete"] is False
    assert info["complete"] is False


def test_parse_capture_binary_rejects_truncated_and_missing_end():
    doc = make_document()
    data = encode_capture_binary(doc)
    for cut in (1, 4, 12, 20, 40):
        info = parse_capture_binary(data[:-cut])
        assert info["valid"] is False, cut
        assert info["complete"] is False, cut
        assert info["errors"], cut
    info = parse_capture_binary(data[:8])
    assert info["valid"] is False and info["errors"]

    info = parse_capture_binary(encode_capture_binary(doc, omit_end=True))
    assert info["valid"] is False
    assert info["complete"] is False
    assert any("end record" in error for error in info["errors"])


def test_parse_capture_binary_rejects_bad_header_versions_and_trailing():
    doc = make_document()
    assert parse_capture_binary(b"NOT-A-CAPTURE")["errors"]
    bad_magic = b"BADMAGIC" + encode_capture_binary(doc)[8:]
    assert parse_capture_binary(bad_magic)["errors"]
    bad_version = parse_capture_binary(encode_capture_binary(doc, format_version=9))
    assert bad_version["valid"] is False
    assert any("format version" in error for error in bad_version["errors"])
    bad_api = parse_capture_binary(encode_capture_binary(doc, api_code=99))
    assert bad_api["valid"] is False
    assert any("api code" in error for error in bad_api["errors"])
    trailing = parse_capture_binary(encode_capture_binary(doc, trailing=b"x"))
    assert trailing["valid"] is False
    assert any("trailing" in error for error in trailing["errors"])
    assert parse_capture_binary("not bytes")["valid"] is False


def test_validate_capture_files_detects_missing_and_mismatched_binary(tmp_path):
    doc = make_document()
    directory = write_capture_files(tmp_path / "ok", doc)
    assert validate_capture_files(directory, doc) == []

    truncated = write_capture_files(
        tmp_path / "trunc",
        doc,
        binary_bytes=encode_capture_binary(doc, truncate=10),
    )
    errors = validate_capture_files(truncated, doc)
    assert errors
    assert any("capture binary" in error for error in errors)

    missing = write_capture_files(tmp_path / "missing", doc, binary=False)
    assert any("missing" in error for error in validate_capture_files(missing, doc))

    wrong_api = write_capture_files(
        tmp_path / "api", doc, binary_bytes=encode_capture_binary(doc, api_code=4)
    )
    assert any("does not match sidecar api" in error for error in validate_capture_files(wrong_api, doc))

    incomplete_binary = write_capture_files(
        tmp_path / "incomplete",
        doc,
        binary_bytes=encode_capture_binary(doc, omit_end=True),
    )
    incomplete_errors = validate_capture_files(incomplete_binary, doc)
    assert any("end record" in error for error in incomplete_errors)

    stale_complete = write_capture_files(
        tmp_path / "stale",
        {**doc, "complete": False},
        binary_bytes=encode_capture_binary(doc),
    )
    assert any(
        "complete=true" in error
        for error in validate_capture_files(stale_complete, {**doc, "complete": False})
    )


# ------------------------------------------------------------- thumbnails


def test_valid_thumbnail_metadata_is_accepted_and_summarized():
    doc = make_document()
    doc["thumbnail"] = {
        "file": "thumbnail.rgba",
        "width": 480,
        "height": 270,
        "format": "rgba8",
        "extra_field": "ignored",
    }
    assert validate_capture(doc) == []
    require_valid_capture(doc)
    summary = summarize_capture(doc)
    assert summary["has_thumbnail"] is True
    assert summary["thumbnail"] == {
        "file": "thumbnail.rgba",
        "width": 480,
        "height": 270,
        "format": "rgba8",
    }
    assert schema.capture_thumbnail_info(doc) == summary["thumbnail"]

    doc["thumbnail"] = {
        "file": "thumbnail.png",
        "width": 320,
        "height": 180,
        "format": "png",
    }
    assert validate_capture(doc) == []
    assert summarize_capture(doc)["thumbnail"]["format"] == "png"


def test_thumbnail_is_optional_and_null_is_tolerated():
    doc = make_document()
    summary = summarize_capture(doc)
    assert summary["has_thumbnail"] is False
    assert summary["thumbnail"] is None
    assert schema.capture_thumbnail_info(doc) is None

    doc["thumbnail"] = None
    assert validate_capture(doc) == []
    summary = summarize_capture(doc)
    assert summary["has_thumbnail"] is False
    assert summary["thumbnail"] is None


@pytest.mark.parametrize(
    "thumbnail, token",
    [
        ("thumbnail", "thumbnail must be a JSON object"),
        ({"width": 1, "height": 1, "format": "rgba8"}, "thumbnail.file"),
        ({"file": "", "width": 1, "height": 1, "format": "rgba8"}, "thumbnail.file"),
        ({"file": 5, "width": 1, "height": 1, "format": "rgba8"}, "thumbnail.file"),
        ({"file": "t.rgba", "height": 1, "format": "rgba8"}, "thumbnail.width"),
        ({"file": "t.rgba", "width": 0, "height": 1, "format": "rgba8"}, "thumbnail.width"),
        ({"file": "t.rgba", "width": -1, "height": 1, "format": "rgba8"}, "thumbnail.width"),
        ({"file": "t.rgba", "width": True, "height": 1, "format": "rgba8"}, "thumbnail.width"),
        ({"file": "t.rgba", "width": 2**32, "height": 1, "format": "rgba8"}, "thumbnail.width"),
        ({"file": "t.rgba", "width": 1, "format": "rgba8"}, "thumbnail.height"),
        ({"file": "t.rgba", "width": 1, "height": 0, "format": "rgba8"}, "thumbnail.height"),
        ({"file": "t.rgba", "width": 1, "height": "2", "format": "rgba8"}, "thumbnail.height"),
        ({"file": "t.rgba", "width": 1, "height": 1}, "thumbnail.format"),
        ({"file": "t.rgba", "width": 1, "height": 1, "format": 1}, "thumbnail.format"),
        ({"file": "t.rgba", "width": 1, "height": 1, "format": "jpeg"}, "thumbnail.format"),
    ],
)
def test_invalid_thumbnail_metadata_is_rejected(thumbnail, token):
    doc = make_document()
    doc["thumbnail"] = thumbnail
    errors = validate_capture(doc)
    assert errors
    assert any(token in error for error in errors), errors
    assert schema.capture_thumbnail_info(doc) is None


def test_validate_and_summarize_do_not_mutate_thumbnail():
    doc = make_document()
    doc["thumbnail"] = {
        "file": "thumbnail.rgba",
        "width": 4,
        "height": 2,
        "format": "rgba8",
        "extra_field": 1,
    }
    before = copy.deepcopy(doc)
    validate_capture(doc)
    summarize_capture(doc)
    assert doc == before


def test_native_generated_thumbnail_fixture_if_present():
    # The C++ writer fixture does not carry a thumbnail unless regenerated;
    # any fixture with one must still validate and summarize consistently.
    fixture_path = Path(__file__).resolve().parent / "fixtures" / "gpu_capture_v1.json"
    loaded = load_capture_json(fixture_path)
    assert validate_capture(loaded) == []
    summary = summarize_capture(loaded)
    if "thumbnail" in loaded:
        assert summary["has_thumbnail"] is True
        assert summary["thumbnail"]["file"] == loaded["thumbnail"]["file"]
    else:
        assert summary["has_thumbnail"] is False
        assert summary["thumbnail"] is None


def test_summarize_capture_draw_analysis_and_shader_metadata():
    doc = make_document()
    doc["resources"].extend(
        [
            {
                "id": 10,
                "kind": "shader",
                "name": "shader_7",
                "details": {
                    "gl_name": 7,
                    "stage": "GL_FRAGMENT_SHADER",
                    "source": "void main() {}",
                },
            },
            {
                "id": 11,
                "kind": "program",
                "name": "program_9",
                "details": {
                    "gl_name": 9,
                    "shaders": [{"gl_name": 7, "resource": 10}],
                },
            },
        ]
    )
    doc["events"] = [
        {
            "index": 0,
            "kind": "draw",
            "name": "glDrawElementsIndirect",
            "timestamp_ns": 1000,
            "details": {
                "draw_kind": "elements_indirect",
                "primitive_mode": 4,
                "indexed": True,
                "indirect": True,
                "indirect_args_known": True,
                "index_count": 6,
                "instance_count": 3,
                "instanced": True,
                "program": 11,
                "framebuffer": 5,
                "viewport": [0, 0, 1724, 795],
                "render_state": {
                    "blend": True,
                    "depth_test": True,
                    "depth_mask": False,
                    "cull_face": True,
                    "stencil_test": False,
                    "scissor_test": False,
                    "polygon_offset_fill": False,
                },
            },
        },
        {
            "index": 1,
            "kind": "draw",
            "name": "glDrawElements",
            "timestamp_ns": 2000,
            "details": {
                "draw_kind": "elements",
                "primitive_mode": 4,
                "indexed": True,
                "index_count": 3,
                "instance_count": 1,
                "program": 11,
                "framebuffer": 5,
                "viewport": [0, 0, 1724, 795],
                "render_state": {
                    "blend": False,
                    "depth_test": True,
                    "depth_mask": True,
                },
            },
        },
    ]

    summary = summarize_capture(doc)

    assert summary["draw_count"] == 2
    assert summary["draw_kind_counts"] == {
        "elements_indirect": 1,
        "elements": 1,
    }
    assert summary["indirect_draw_count"] == 1
    assert summary["indirect_unknown_args_count"] == 0
    assert summary["instanced_draw_count"] == 1
    assert summary["index_count_total"] == 9
    assert summary["primitive_count"] == 7  # 6/3 triangles * 3 instances + 3/3
    assert summary["render_state_draw_counts"]["blend"] == 1
    assert summary["render_state_draw_counts"]["depth_no_write"] == 1
    assert summary["program_count"] == 1
    assert summary["program_linked_count"] == 1
    assert summary["shader_count"] == 1
    assert summary["shader_source_count"] == 1
    assert summary["top_programs"][0]["name"] == "program_9"
    assert summary["top_programs"][0]["draws"] == 2
    assert summary["render_targets"][0]["width"] == 1724
    assert summary["render_targets"][0]["draws"] == 2
