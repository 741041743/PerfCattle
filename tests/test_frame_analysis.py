# -*- coding: utf-8 -*-
import json
from pathlib import Path

import pytest
from flask import Flask

from perfcattle.report import captures
from perfcattle.unity.frame_analysis import (
    FRAME_ANALYSIS_VERSION,
    analyze_frame_debugger,
)
from perfcattle.view import unity_api as unity_api_module
from perfcattle.view.unity_api import unity_api


def _detail(**overrides):
    detail = {
        "render_target_name": "Backbuffer",
        "original_shader_name": "Hidden/Internal-Colored",
        "real_shader_name": "Unlit/Color",
        "pass_light_mode": "ForwardBase",
        "pass_name": "Forward",
        "compute_shader_name": "",
        "compute_shader_kernel_name": "",
        "ray_tracing_shader_name": "",
        "frame_event_index": 0,
        "vertex_count": 24,
        "index_count": 36,
        "instance_count": 1,
        "draw_call_count": 1,
        "sub_shader_index": 0,
        "shader_pass_index": 0,
        "render_target": {
            "width": 1280,
            "height": 720,
            "format": 1,
            "dimension": 2,
            "cubemap_face": 0,
            "foveated_rendering_mode": 0,
            "load_action": 1,
            "store_action": 1,
            "depth_load_action": 1,
            "depth_store_action": 1,
        },
        "render_target_count": 1,
        "render_target_has_depth_texture": True,
        "render_target_memoryless": False,
        "render_target_is_back_buffer": True,
        "blend_state": {"write_mask": 15, "src_blend": 1, "dst_blend": 0},
        "depth_state": {"depth_write": True, "depth_func": 4},
        "stencil_state": {"enable": False},
        "raster_state": {"cull_mode": 2},
        "batch_break_cause": 1,
        "shader_info": {
            "keywords": [{"name": "LIGHTING_ON", "flags": 1, "global": True, "dynamic": False}],
            "floats": [{"name": "_Time", "flags": 1, "value": 1.5}],
            "ints": [{"name": "_Layer", "flags": 0, "value": 2}],
            "vectors": [{"name": "_Color", "flags": 0, "value": [1, 0, 0, 1]}],
            "matrices": [{"name": "_World", "flags": 0, "value": list(range(16))}],
            "textures": [{"name": "_MainTex", "flags": 0, "texture_name": "atlas_albedo"}],
        },
        "mesh": {
            "name": "Cube",
            "vertex_count": 24,
            "bounds": {"min": [-1.0, -1.0, -1.0], "max": [1.0, 1.0, 1.0], "size": [2.0, 2.0, 2.0]},
            "index_format": "uint32",
            "submesh_count": 1,
            "submeshes": [{"index_count": 36, "first_index": 0}],
        },
    }
    detail.update(overrides)
    return detail


def _sample_document():
    events = [
        {
            "index": 0,
            "name": "Clear (color+Z)",
            "type": 7,
            "type_name": "ClearAll",
            "detail": _detail(
                real_shader_name="",
                original_shader_name="",
                pass_name="",
                pass_light_mode="",
                draw_call_count=0,
                vertex_count=0,
                index_count=0,
                instance_count=0,
                mesh={"name": "", "vertex_count": 0},
                shader_info={"keywords": [], "textures": []},
            ),
        },
        {
            "index": 1,
            "name": "Render Opaques",
            "type": 14,
            "type_name": "Mesh",
            "detail": _detail(draw_call_count=6),
        },
        {
            "index": 2,
            "name": "SetRenderTarget",
            "type": 8,
            "type_name": "SetRenderTarget",
            "detail": _detail(
                render_target_name="RT_Shadow",
                real_shader_name="",
                original_shader_name="",
                pass_name="",
                pass_light_mode="",
                render_target={
                    "width": 1024,
                    "height": 1024,
                    "format": 2,
                    "dimension": 2,
                    "cubemap_face": 0,
                    "foveated_rendering_mode": 0,
                    "load_action": 1,
                    "store_action": 1,
                    "depth_load_action": 1,
                    "depth_store_action": 1,
                },
                render_target_is_back_buffer=False,
                draw_call_count=0,
                vertex_count=0,
                index_count=0,
                instance_count=0,
                mesh={"name": "", "vertex_count": 0},
                shader_info={"keywords": [], "textures": []},
            ),
        },
        {
            "index": 3,
            "name": "Render Shadows",
            "type": 27,
            "type_name": "SRPBatch",
            "detail": _detail(
                render_target_name="RT_Shadow",
                real_shader_name="Shadow/Caster",
                original_shader_name="Shadow/Caster",
                pass_name="ShadowCaster",
                render_target={
                    "width": 1024,
                    "height": 1024,
                    "format": 2,
                    "dimension": 2,
                    "cubemap_face": 0,
                    "foveated_rendering_mode": 0,
                    "load_action": 1,
                    "store_action": 1,
                    "depth_load_action": 1,
                    "depth_store_action": 1,
                },
                render_target_is_back_buffer=False,
                shader_info={"keywords": [], "textures": []},
            ),
        },
        {
            "index": 4,
            "name": "Compute Blur",
            "type": 22,
            "type_name": "ComputeDispatch",
            "detail": _detail(
                render_target_name="",
                real_shader_name="",
                original_shader_name="",
                pass_name="",
                pass_light_mode="",
                compute_shader_name="ComputeBlur",
                compute_shader_kernel_name="KMain",
                render_target={
                    "width": 0,
                    "height": 0,
                    "format": 0,
                    "dimension": 0,
                    "cubemap_face": 0,
                    "foveated_rendering_mode": 0,
                    "load_action": 0,
                    "store_action": 0,
                    "depth_load_action": 0,
                    "depth_store_action": 0,
                },
                render_target_count=0,
                render_target_has_depth_texture=False,
                render_target_is_back_buffer=False,
                draw_call_count=0,
                vertex_count=0,
                index_count=0,
                instance_count=0,
                mesh={"name": "", "vertex_count": 0},
                shader_info={
                    "keywords": [],
                    "textures": [{"name": "_Source", "flags": 0, "texture_name": "RT_Shadow"}],
                },
            ),
        },
    ]
    return {
        "format": "perfcattle-frame-debugger",
        "format_version": 1,
        "captured_at": "2026-12-24T10:00:00",
        "unity_version": "2022.3",
        "product_name": "Game",
        "project_name": "Game",
        "event_count": len(events),
        "detail_count": len(events),
        "details_complete": True,
        "total_draw_calls": 7,
        "events": events,
    }


def test_analyze_frame_debugger_builds_passes_resources_and_stats():
    document = analyze_frame_debugger(_sample_document())
    assert document["analysis_version"] == FRAME_ANALYSIS_VERSION
    analysis = document["analysis"]
    stats = analysis["stats"]
    assert stats["event_count"] == 5
    assert stats["draw_events"] == 2
    assert stats["draw_calls"] == 7
    assert stats["clears"] == 1
    assert stats["dispatches"] == 1
    assert stats["target_events"] == 1
    assert stats["vertices"] == 48
    assert stats["indices"] == 72
    assert stats["instances"] == 2
    assert stats["render_passes"] == 3
    assert stats["shaders"] == 3
    assert stats["textures"] == 2
    assert stats["meshes"] == 1
    assert stats["render_targets"] == 2
    assert stats["details_complete"] is True
    assert analysis["warnings"] == []

    passes = analysis["passes"]
    assert [p["name"] for p in passes] == ["Backbuffer", "RT_Shadow", "KMain"]
    assert passes[0]["width"] == 1280 and passes[0]["height"] == 720
    assert passes[0]["is_back_buffer"] is True
    assert passes[0]["has_depth_texture"] is True
    assert passes[0]["events"] == 2
    assert passes[0]["draw_events"] == 1
    assert passes[0]["draws"] == 6
    assert passes[0]["vertices"] == 24
    assert passes[0]["indices"] == 36
    assert passes[0]["clears"] == 1
    assert passes[1]["render_target"] == "RT_Shadow"
    assert passes[1]["draws"] == 1
    assert passes[1]["vertices"] == 24
    assert passes[2]["dispatches"] == 1
    assert passes[2]["draws"] == 0

    shaders = {row["name"]: row for row in analysis["shaders"]}
    assert shaders["Unlit/Color"]["draws"] == 6
    assert shaders["Unlit/Color"]["vertices"] == 24
    assert shaders["Unlit/Color"]["passes"] == ["Forward"]
    assert shaders["Unlit/Color"]["keywords"] == ["LIGHTING_ON"]
    assert shaders["Unlit/Color"]["textures"] == ["atlas_albedo"]
    assert shaders["Unlit/Color"]["properties"]["floats"] == ["_Time"]
    assert shaders["Unlit/Color"]["properties"]["ints"] == ["_Layer"]
    assert shaders["Unlit/Color"]["properties"]["vectors"] == ["_Color"]
    assert shaders["Unlit/Color"]["properties"]["matrices"] == ["_World"]
    assert shaders["Shadow/Caster"]["draws"] == 1
    assert shaders["ComputeBlur"]["events"] == 1
    assert shaders["ComputeBlur"]["passes"] == ["KMain"]

    targets = {row["name"]: row for row in analysis["render_targets"]}
    assert targets["Backbuffer"]["width"] == 1280
    assert targets["Backbuffer"]["draws"] == 6
    assert targets["Backbuffer"]["passes"] == [0]
    assert targets["RT_Shadow"]["width"] == 1024
    assert targets["RT_Shadow"]["draws"] == 1
    assert targets["RT_Shadow"]["passes"] == [1]
    assert targets["RT_Shadow"]["is_back_buffer"] is False

    textures = {row["name"]: row for row in analysis["textures"]}
    assert textures["atlas_albedo"]["property_names"] == ["_MainTex"]
    assert textures["atlas_albedo"]["draws"] == 6
    assert textures["RT_Shadow"]["property_names"] == ["_Source"]

    meshes = {row["name"]: row for row in analysis["meshes"]}
    assert meshes["Cube"]["vertex_count"] == 24
    assert meshes["Cube"]["index_count"] == 36
    assert meshes["Cube"]["submesh_count"] == 1
    assert meshes["Cube"]["bounds"]["min"] == [-1.0, -1.0, -1.0]
    assert meshes["Cube"]["bounds"]["size"] == [2.0, 2.0, 2.0]
    assert meshes["Cube"]["events"] == 2
    assert meshes["Cube"]["draws"] == 7
    assert meshes["Cube"]["vertices"] == 48

    events = document["events"]
    assert events[0]["kind"] == "clear"
    assert events[1]["kind"] == "draw"
    assert events[1]["pass"] == 0
    assert events[1]["shader"] == "Unlit/Color / Forward"
    assert events[1]["texture_names"] == ["atlas_albedo"]
    assert events[3]["pass"] == 1
    assert events[4]["kind"] == "dispatch"
    assert events[4]["pass"] == 2
    assert events[4]["shader"] == "ComputeBlur / KMain"

    # Idempotent
    again = analyze_frame_debugger(document)
    assert again["analysis"] == analysis


def test_analysis_reports_resource_evidence_and_missing_fields():
    event = {"index": 148, "type_name": "Mesh", "name": "Camera/RenderLoop.Draw",
             "detail": {"mesh_subset": 0, "vertex_count": 77,
                        "mesh": {"name": "", "submesh_count": 2,
                                 "submeshes": [{"index_count": 3, "first_index": 0}]},
                        "shader_info": {"textures": [
                            {"name": "_MainTex", "texture_name": "Atlas", "flags": 2},
                            {"name": "_Other", "texture_name": ""}]}}}
    tail = {"index": 149, "type_name": "Mesh"}
    analysis = analyze_frame_debugger({"events": [event, tail], "details_complete": True})["analysis"]
    assert event["event_path"] == event["name"]
    assert event["mesh_name"] is None and event["mesh_subset"] == 0
    assert event["mesh"]["vertex_count"] is None
    assert not event["mesh"]["submeshes_complete"]
    assert event["texture_names"] == ["Atlas"]
    assert event["texture_bindings"][1]["property"] == "_Other"
    assert event["texture_bindings"][0]["flags"] == 2
    assert {"mesh_name", "submeshes", "texture_names"} <= event["missing_reasons"].keys()
    assert tail["vertices"] is None and tail["missing_reasons"]["detail"]
    assert analysis["missing_detail_indices"] == [149]
    assert not analysis["stats"]["details_complete"]


def test_analyze_handles_incomplete_details_without_fabricating_data():
    document = _sample_document()
    document["events"][1]["detail"] = None
    document["details_complete"] = False
    document["detail_count"] = 4
    document["warning"] = "FrameDebugger details incomplete (4/5)"

    analyzed = analyze_frame_debugger(document)
    analysis = analyzed["analysis"]
    stats = analysis["stats"]
    assert stats["detail_count"] == 4
    assert stats["details_complete"] is False
    assert stats["draw_events"] == 2
    assert stats["draw_calls"] == 1  # only the detailed draw event contributes
    assert any("have no FrameDebugger detail" in w for w in analysis["warnings"])
    assert any("incomplete" in w for w in analysis["warnings"])
    assert analysis["limitations"]
    # Events without detail still keep a slot and do not crash aggregation.
    assert analyzed["events"][1]["kind"] == "draw"
    assert analyzed["events"][1]["shader"] is None


def test_capture_data_rejects_non_capture_files(tmp_path):
    path = tmp_path / "meta.json"
    path.write_text(json.dumps({"app": "com.example"}), encoding="utf-8")

    with pytest.raises(ValueError, match="unsupported capture file"):
        captures.capture_data(path)


def test_capture_data_enriches_old_frame_debugger_json_and_view_renders(tmp_path):
    folder = tmp_path / "unity_20261224_100000"
    folder.mkdir()
    path = folder / "frame_debugger_20261224_100000.frame-debugger.json"
    path.write_text(json.dumps(_sample_document()), encoding="utf-8")

    kind, data = captures.capture_data(path)
    assert kind == "frame"
    assert data["analysis_version"] == FRAME_ANALYSIS_VERSION
    assert data["analysis"]["stats"]["draw_calls"] == 7
    assert data["summary"]["draw_calls"] == 7
    assert data["events"][1]["pass"] == 0
    assert data["events"][1]["texture_names"] == ["atlas_albedo"]

    unity_api_module.f.report_dir = str(tmp_path)
    templates = Path(__file__).resolve().parents[1] / "perfcattle" / "templates"
    app = Flask(__name__, template_folder=str(templates))
    app.register_blueprint(unity_api)
    client = app.test_client()
    response = client.get(
        "/apm/unity/captures/view",
        query_string={"scene": folder.name, "file": path.name, "lan": "cn"},
    )
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "渲染 Pass 分组" in html
    assert "纹理绑定" in html
    assert "原生推导" in html
    export = client.get(
        "/apm/unity/captures/export",
        query_string={"scene": folder.name, "file": path.name, "lan": "cn"},
    )
    assert export.status_code == 200
    exported = export.get_data(as_text=True)
    assert "渲染 Pass 分组" in exported
    assert "atlas_albedo" in exported


def test_protocol_backend_frame_debugger_persists_analysis(tmp_path):
    from perfcattle.unity.backends import ProtocolBackend

    document = _sample_document()

    class FakeSession(object):
        def capture_frame_debugger(self, path, timeout=10):
            with open(path, "wb") as fp:
                fp.write(b"raw-frames")
            return {
                "path": path,
                "size": 10,
                "messages": 5,
                "protocol_version": 21,
                "frame_hash": 123,
                "draw_call_limit": 2,
                "total_draw_calls": 7,
                "event_count": len(document["events"]),
                "details_complete": True,
                "events": document["events"],
            }

    backend = ProtocolBackend("device", "com.example.game", "123", str(tmp_path))
    backend.session = FakeSession()
    backend.unity_version = "2022.3"
    backend.product_name = "Game"
    result = backend.frame_debugger("frame_debugger_analysis")

    saved = json.loads(Path(result["json_file"]).read_text(encoding="utf-8"))
    assert saved["analysis_version"] == FRAME_ANALYSIS_VERSION
    assert saved["analysis"]["stats"]["draw_calls"] == 7
    assert saved["analysis"]["passes"][0]["name"] == "Backbuffer"
    assert saved["analysis"]["textures"][0]["name"] in ("atlas_albedo", "RT_Shadow")
    # The in-memory result also exposes the enriched event entries.
    assert result["events"][1]["kind"] == "draw"


def test_analysis_is_safe_for_empty_and_malformed_documents():
    assert analyze_frame_debugger(None) is None
    assert analyze_frame_debugger({}) == {}
    doc = {"events": [{"index": 0, "type_name": "Mesh", "detail": None}]}
    analyzed = analyze_frame_debugger(doc)
    assert analyzed["analysis"]["stats"]["event_count"] == 1
    assert analyzed["analysis"]["stats"]["draw_events"] == 1
    assert analyzed["analysis"]["stats"]["details_complete"] is False

def test_frame_preview_is_rendered_and_embedded_in_offline_export(tmp_path):
    from perfcattle.unity.frame_assets import encode_png

    folder = tmp_path / "unity_20261224_100000"
    folder.mkdir()
    path = folder / "frame_debugger_20261224_100000.frame-debugger.json"
    doc = _sample_document()
    png = encode_png(bytes([255, 0, 0, 255] * 4), 2, 2)
    (folder / "frame_debugger_20261224_100000.screenshot.png").write_bytes(png)
    (folder / "frame_debugger_20261224_100000.event_0001.png").write_bytes(png)
    doc["preview"] = {
        "file": "frame_debugger_20261224_100000.screenshot.png",
        "width": 2, "height": 2, "event_index": 1,
    }
    doc["events"][1]["preview"] = {
        "file": "frame_debugger_20261224_100000.event_0001.png",
        "width": 2, "height": 2,
    }
    path.write_text(json.dumps(doc), encoding="utf-8")

    unity_api_module.f.report_dir = str(tmp_path)
    templates = Path(__file__).resolve().parents[1] / "perfcattle" / "templates"
    app = Flask(__name__, template_folder=str(templates))
    app.register_blueprint(unity_api)
    client = app.test_client()
    query = {"scene": folder.name, "file": path.name, "lan": "cn"}

    view = client.get("/apm/unity/captures/view", query_string=query)
    assert view.status_code == 200
    html = view.get_data(as_text=True)
    assert "frame-preview" in html
    assert "frame_debugger_20261224_100000.screenshot.png" in html
    assert "data:image/png;base64" not in html

    export = client.get("/apm/unity/captures/export", query_string=query)
    assert export.status_code == 200
    exported = export.get_data(as_text=True)
    assert "data:image/png;base64," in exported
    assert "frame_debugger_20261224_100000.event_0001.png" in exported


def test_package_export_includes_frame_preview_pngs(tmp_path):
    from perfcattle.report.package_export import ReportPackageExporter
    from perfcattle.unity.frame_assets import encode_png

    report_dir = tmp_path / "report"
    scene = "apm_scene"
    scene_dir = report_dir / scene
    unity_dir = scene_dir / "unity"
    unity_dir.mkdir(parents=True)
    (scene_dir / "result.json").write_text(
        json.dumps({"app": "com.example", "platform": "Android"}), encoding="utf-8"
    )
    name = "frame_debugger_20261224_100000"
    png = encode_png(bytes([1, 2, 3, 255] * 4), 2, 2)
    (unity_dir / (name + ".frame-debugger.json")).write_text(
        json.dumps(_sample_document()), encoding="utf-8"
    )
    (unity_dir / (name + ".screenshot.png")).write_bytes(png)
    (unity_dir / (name + ".event_0001.png")).write_bytes(png)

    class LogIO(object):
        def __init__(self, root):
            self.report_dir = str(root)

    collected = ReportPackageExporter(LogIO(report_dir)).collect("Android", scene)
    names = {Path(path).name for path in collected["members"]}
    assert name + ".screenshot.png" in names
    assert name + ".event_0001.png" in names
    assert "unity/" + name + ".screenshot.png" in collected["unity_files"]

