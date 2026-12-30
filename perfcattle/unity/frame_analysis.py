# -*- coding: utf-8 -*-
"""原生 FrameDebugger 帧分析。

把 Unity PlayerConnection 返回的帧调试事件整理成接近 GPU 帧调试器的
分析结构：逐事件类型/管线归属、按渲染目标变化划分的 Pass 分组、Shader /
渲染目标 / 纹理 / 网格资源汇总。全部基于 FrameDebugger 已采集的数据推导，
不依赖 RenderDoc、Unity Editor 或其他外部环境。
"""
FRAME_ANALYSIS_VERSION = 2

DRAW_TYPES = {
    "StaticBatch",
    "DynamicBatch",
    "Mesh",
    "DynamicGeometry",
    "InstancedMesh",
    "DrawProcedural",
    "DrawProceduralIndirect",
    "DrawProceduralIndexed",
    "DrawProceduralIndexedIndirect",
    "SRPBatch",
    "HybridBatch",
}

DISPATCH_TYPES = {"ComputeDispatch", "RayTracingDispatch"}
RESOLVE_TYPES = {"ResolveRT", "ResolveDepth"}
COPY_TYPES = {"GrabIntoRT"}
TARGET_TYPES = {"SetRenderTarget", "BeginSubpass"}

LIMITATIONS = [
    "Pass groups are inferred from FrameDebugger render target changes and clears; they are not GPU API render pass objects.",
    "Mesh, texture and render target entries come from FrameDebugger event details; GPU byte sizes and shader bytecode are not estimated.",
    "Counts do not represent GPU time; FrameDebugger does not provide per-pass GPU timestamps.",
]


def _int(value, default=0):
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _float(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _clean(value):
    if value is None:
        return None
    text = str(value).strip()
    if not text or text == "<NotAvailable>":
        return None
    return text


def _detail(event):
    detail = event.get("detail")
    return detail if isinstance(detail, dict) else {}


def _shader_info(detail):
    info = detail.get("shader_info")
    return info if isinstance(info, dict) else {}


def _kind(event):
    type_name = event.get("type_name") or ""
    event_type = event.get("type")
    if type_name in DRAW_TYPES:
        return "draw"
    if type_name.startswith("Clear") and type_name != "ClearNone":
        return "clear"
    if type_name in DISPATCH_TYPES:
        return "dispatch"
    if type_name in RESOLVE_TYPES:
        return "resolve"
    if type_name in COPY_TYPES:
        return "copy"
    if type_name in TARGET_TYPES:
        return "target"
    if event_type in (0, 1, 2, 3, 4, 5, 6, 7) and type_name != "ClearNone":
        return "clear"
    return "other"


def _shader_names(detail):
    shader = _clean(
        detail.get("real_shader_name")
        or detail.get("original_shader_name")
        or detail.get("compute_shader_name")
        or detail.get("ray_tracing_shader_name")
    )
    original = _clean(detail.get("original_shader_name"))
    shader_pass = _clean(
        detail.get("pass_name")
        or detail.get("pass_light_mode")
        or detail.get("compute_shader_kernel_name")
        or detail.get("ray_tracing_shader_pass_name")
    )
    display = shader
    if shader and shader_pass:
        display = "{} / {}".format(shader, shader_pass)
    return shader, original, shader_pass, display


def _render_target_data(detail):
    rt = detail.get("render_target")
    if not isinstance(rt, dict):
        rt = {}
    return {
        "name": _clean(detail.get("render_target_name")),
        "width": _int(rt.get("width"), 0),
        "height": _int(rt.get("height"), 0),
        "format": _int(rt.get("format"), 0),
        "dimension": _int(rt.get("dimension"), 0),
        "load_action": _int(rt.get("load_action"), 0),
        "store_action": _int(rt.get("store_action"), 0),
        "has_depth": bool(detail.get("render_target_has_depth_texture")),
        "back_buffer": bool(detail.get("render_target_is_back_buffer")),
        "memoryless": bool(detail.get("render_target_memoryless")),
        "count": _int(detail.get("render_target_count"), 0),
    }


def _signature(rt):
    if not rt:
        return None
    return (
        rt.get("name") or "(unnamed)",
        rt.get("width") or 0,
        rt.get("height") or 0,
        rt.get("format") or 0,
        rt.get("dimension") or 0,
        rt.get("load_action") or 0,
        rt.get("store_action") or 0,
        bool(rt.get("has_depth")),
        bool(rt.get("back_buffer")),
    )


def _texture_entries(detail):
    textures = []
    for entry in _shader_info(detail).get("textures") or []:
        if not isinstance(entry, dict):
            continue
        name = _clean(entry.get("texture_name"))
        textures.append(
            {
                "name": name,
                "property": _clean(entry.get("name")),
                "flags": entry.get("flags"),
            }
        )
    return textures


def _keyword_names(detail):
    names = []
    for entry in _shader_info(detail).get("keywords") or []:
        if not isinstance(entry, dict):
            continue
        name = _clean(entry.get("name"))
        if name and name not in names:
            names.append(name)
    return names


def _mesh_data(detail):
    mesh = detail.get("mesh")
    if not isinstance(mesh, dict):
        return None
    name = _clean(mesh.get("name"))
    vertex_count = _int(mesh.get("vertex_count"), None)
    if not (name or vertex_count or mesh.get("submeshes") or mesh.get("submesh_count") or mesh.get("parse_error")):
        return None
    submeshes = []
    for submesh in mesh.get("submeshes") or []:
        if isinstance(submesh, dict):
            submeshes.append({
                "index_count": _int(submesh.get("index_count"), None),
                "first_index": _int(submesh.get("first_index"), None),
            })
    declared = _int(mesh.get("submesh_count"), None)
    complete = (declared == len(submeshes) and not mesh.get("parse_error")
                and all(v is not None and v >= 0 for row in submeshes for v in row.values()))
    bounds = mesh.get("bounds")
    if not isinstance(bounds, dict):
        bounds = None
    return {
        "name": name,
        "vertex_count": vertex_count,
        "index_format": mesh.get("index_format"),
        "index_count": sum(row["index_count"] for row in submeshes) if complete else None,
        "submesh_count": declared,
        "submeshes_complete": complete,
        "submeshes": submeshes,
        "bounds": bounds,
    }


def _new_aggregate(name):
    return {
        "name": name,
        "events": 0,
        "draw_events": 0,
        "draws": 0,
        "vertices": 0,
        "indices": 0,
        "instances": 0,
    }


def _add_counts(bucket, kind, detail):
    bucket["events"] += 1
    if kind != "draw":
        return
    bucket["draw_events"] += 1
    bucket["draws"] += _int(detail.get("draw_call_count"), 0)
    bucket["vertices"] += _int(detail.get("vertex_count"), 0)
    bucket["indices"] += _int(detail.get("index_count"), 0)
    bucket["instances"] += _int(detail.get("instance_count"), 0)


def analyze_frame_debugger(document):
    """Enrich a ``perfcattle-frame-debugger`` document in place.

    The function is idempotent. Unknown or missing fields are tolerated so a
    capture with incomplete details still renders and reports its coverage.
    """
    if not isinstance(document, dict):
        return document
    events = document.get("events")
    if not isinstance(events, list):
        return document
    if (
        document.get("analysis_version") == FRAME_ANALYSIS_VERSION
        and isinstance(document.get("analysis"), dict)
    ):
        return document

    stats = {
        "event_count": len(events),
        "draw_events": 0,
        "draw_calls": 0,
        "clears": 0,
        "dispatches": 0,
        "copies": 0,
        "resolves": 0,
        "target_events": 0,
        "vertices": 0,
        "indices": 0,
        "instances": 0,
        "render_passes": 0,
        "shaders": 0,
        "textures": 0,
        "meshes": 0,
        "render_targets": 0,
        "detail_count": 0,
        "details_complete": False,
    }
    shader_map = {}
    target_map = {}
    texture_map = {}
    mesh_map = {}
    missing_detail_indices = []
    passes = []
    current_pass = None
    pending_signature = None

    for index, event in enumerate(events):
        if not isinstance(event, dict):
            continue
        detail = _detail(event)
        has_detail = bool(detail)
        kind = _kind(event)
        shader, original, shader_pass, shader_display = _shader_names(detail)
        rt = _render_target_data(detail) if has_detail else None
        rt_name = rt.get("name") if rt else None
        rt_sig = _signature(rt) if has_detail else None
        mesh = _mesh_data(detail)
        textures = _texture_entries(detail)
        keywords = _keyword_names(detail)
        texture_names = []
        for entry in textures:
            if entry["name"] and entry["name"] not in texture_names:
                texture_names.append(entry["name"])

        event["event_path"] = _clean(event.get("name"))
        event["mesh"] = mesh
        event["mesh_subset"] = detail.get("mesh_subset")
        event["texture_bindings"] = textures
        reasons = event["missing_reasons"] = {}
        if not event["event_path"]:
            reasons["event_path"] = "Unity event list did not report a path"
        if not has_detail:
            missing_detail_indices.append(event.get("index", index))
            reasons["detail"] = event.get("detail_missing_reason") or "No event detail received"
        elif kind == "draw":
            if not mesh:
                reasons["mesh"] = "Unity did not report mesh data for this draw"
            else:
                if not mesh["name"]:
                    reasons["mesh_name"] = "Unity did not report a mesh name"
                if not mesh["vertex_count"]:
                    reasons["mesh_vertex_count"] = "No mesh vertex buffer reported"
                if not mesh["submeshes_complete"]:
                    reasons["submeshes"] = detail["mesh"].get("parse_error") or "Missing or incomplete submesh descriptors"
            if not textures or any(not entry["name"] for entry in textures):
                reasons["texture_names"] = "Unity did not report all texture names" if textures else "No texture bindings reported"
        event["kind"] = kind
        event["shader"] = shader_display
        event["shader_name"] = shader
        event["pass_name"] = shader_pass
        event["render_target"] = rt_name
        event["mesh_name"] = mesh["name"] if mesh else None
        event["texture_names"] = texture_names
        event["draws"] = _int(detail.get("draw_call_count"), 0) if kind == "draw" else None
        event["vertices"] = _int(detail.get("vertex_count"), None) if kind == "draw" else None
        event["indices"] = _int(detail.get("index_count"), 0) if kind == "draw" else None
        event["instances"] = _int(detail.get("instance_count"), 0) if kind == "draw" else None

        if has_detail:
            stats["detail_count"] += 1
        if kind == "draw":
            stats["draw_events"] += 1
            stats["draw_calls"] += _int(detail.get("draw_call_count"), 0)
            stats["vertices"] += _int(detail.get("vertex_count"), 0)
            stats["indices"] += _int(detail.get("index_count"), 0)
            stats["instances"] += _int(detail.get("instance_count"), 0)
        elif kind == "clear":
            stats["clears"] += 1
        elif kind == "dispatch":
            stats["dispatches"] += 1
        elif kind == "copy":
            stats["copies"] += 1
        elif kind == "resolve":
            stats["resolves"] += 1
        elif kind == "target":
            stats["target_events"] += 1

        if kind == "target" and rt_sig is not None:
            pending_signature = rt_sig
            event["pass"] = None
        elif kind in ("draw", "clear", "dispatch", "resolve", "copy"):
            sig = rt_sig if rt_sig is not None else pending_signature
            if sig is None:
                sig = ("(unknown)",)
            if current_pass is None or current_pass["_signature"] != sig:
                pass_name = rt_name
                if not pass_name and kind == "dispatch":
                    pass_name = shader_pass or shader
                if not pass_name:
                    pass_name = "Pass {}".format(len(passes) + 1)
                current_pass = {
                    "_signature": sig,
                    "index": len(passes),
                    "name": pass_name,
                    "render_target": rt_name,
                    "width": rt.get("width") if rt else 0,
                    "height": rt.get("height") if rt else 0,
                    "format": rt.get("format") if rt else 0,
                    "dimension": rt.get("dimension") if rt else 0,
                    "has_depth_texture": bool(rt.get("has_depth")) if rt else False,
                    "is_back_buffer": bool(rt.get("back_buffer")) if rt else False,
                    "memoryless": bool(rt.get("memoryless")) if rt else False,
                    "load_action": rt.get("load_action") if rt else 0,
                    "store_action": rt.get("store_action") if rt else 0,
                    "first_index": event.get("index", index),
                    "last_index": event.get("index", index),
                    "events": 0,
                    "draw_events": 0,
                    "draws": 0,
                    "vertices": 0,
                    "indices": 0,
                    "instances": 0,
                    "clears": 0,
                    "dispatches": 0,
                    "copies": 0,
                    "resolves": 0,
                }
                passes.append(current_pass)
                if rt_sig is not None:
                    pending_signature = rt_sig
            current_pass["last_index"] = event.get("index", index)
            current_pass["events"] += 1
            event["pass"] = current_pass["index"]
            if kind == "draw":
                current_pass["draw_events"] += 1
                current_pass["draws"] += _int(detail.get("draw_call_count"), 0)
                current_pass["vertices"] += _int(detail.get("vertex_count"), 0)
                current_pass["indices"] += _int(detail.get("index_count"), 0)
                current_pass["instances"] += _int(detail.get("instance_count"), 0)
            elif kind == "clear":
                current_pass["clears"] += 1
            elif kind == "dispatch":
                current_pass["dispatches"] += 1
            elif kind == "copy":
                current_pass["copies"] += 1
            elif kind == "resolve":
                current_pass["resolves"] += 1
            if rt is not None:
                if not current_pass.get("width") and rt.get("width"):
                    current_pass["width"] = rt["width"]
                if not current_pass.get("height") and rt.get("height"):
                    current_pass["height"] = rt["height"]
                if not current_pass.get("format") and rt.get("format"):
                    current_pass["format"] = rt["format"]
                if rt_name:
                    current_pass["render_target"] = current_pass["render_target"] or rt_name
                    current_pass["name"] = current_pass["render_target"]
                if rt.get("has_depth"):
                    current_pass["has_depth_texture"] = True
                if rt.get("back_buffer"):
                    current_pass["is_back_buffer"] = True
                if rt.get("memoryless"):
                    current_pass["memoryless"] = True
        else:
            event["pass"] = current_pass["index"] if current_pass else None

        if shader_display:
            bucket = shader_map.get(shader) if shader else None
            if bucket is None:
                bucket = _new_aggregate(shader or shader_display)
                bucket["passes"] = []
                bucket["original_names"] = []
                bucket["keywords"] = []
                bucket["textures"] = []
                bucket["properties"] = {
                    "floats": [], "ints": [], "vectors": [], "matrices": [],
                }
                shader_map[bucket["name"]] = bucket
            _add_counts(bucket, kind, detail)
            if shader_pass and shader_pass not in bucket["passes"]:
                bucket["passes"].append(shader_pass)
            if original and original not in bucket["original_names"]:
                bucket["original_names"].append(original)
            for keyword in keywords:
                if keyword not in bucket["keywords"]:
                    bucket["keywords"].append(keyword)
            for texture in texture_names:
                if texture not in bucket["textures"]:
                    bucket["textures"].append(texture)
            info = _shader_info(detail)
            for prop_key, list_key in (
                ("floats", "floats"),
                ("ints", "ints"),
                ("vectors", "vectors"),
                ("matrices", "matrices"),
            ):
                names = bucket["properties"][list_key]
                if len(names) >= 100:
                    continue
                for prop in info.get(prop_key) or []:
                    if not isinstance(prop, dict):
                        continue
                    prop_name = _clean(prop.get("name"))
                    if prop_name and prop_name not in names and len(names) < 100:
                        names.append(prop_name)

        if rt is not None and (rt_name or rt.get("width") or rt.get("height")):
            key = rt_name or "(unnamed)"
            bucket = target_map.get(key)
            if bucket is None:
                bucket = _new_aggregate(key)
                bucket.update(
                    {
                        "width": rt.get("width"),
                        "height": rt.get("height"),
                        "format": rt.get("format"),
                        "dimension": rt.get("dimension"),
                        "has_depth_texture": bool(rt.get("has_depth")),
                        "is_back_buffer": bool(rt.get("back_buffer")),
                        "memoryless": bool(rt.get("memoryless")),
                        "load_action": rt.get("load_action"),
                        "store_action": rt.get("store_action"),
                        "passes": [],
                    }
                )
                target_map[key] = bucket
            _add_counts(bucket, kind, detail)
            for field in ("width", "height", "format", "dimension"):
                if rt.get(field):
                    bucket[field] = rt[field]
            if rt.get("has_depth"):
                bucket["has_depth_texture"] = True
            if rt.get("back_buffer"):
                bucket["is_back_buffer"] = True
            if rt.get("memoryless"):
                bucket["memoryless"] = True
            if rt.get("load_action"):
                bucket["load_action"] = rt["load_action"]
            if rt.get("store_action"):
                bucket["store_action"] = rt["store_action"]
            if (
                current_pass is not None
                and kind in ("draw", "clear", "dispatch", "resolve", "copy")
                and current_pass["index"] not in bucket["passes"]
            ):
                bucket["passes"].append(current_pass["index"])

        counted_textures = set()
        for entry in textures:
            name = entry["name"]
            if not name:
                continue
            bucket = texture_map.get(name)
            if bucket is None:
                bucket = _new_aggregate(name)
                bucket["property_names"] = []
                texture_map[name] = bucket
            if name not in counted_textures:
                _add_counts(bucket, kind, detail)
                counted_textures.add(name)
            if entry["property"] and entry["property"] not in bucket["property_names"]:
                bucket["property_names"].append(entry["property"])

        if mesh is not None and mesh["name"]:
            name = mesh["name"]
            bucket = mesh_map.get(name)
            if bucket is None:
                bucket = _new_aggregate(name)
                bucket.update(mesh)
                mesh_map[name] = bucket
            elif not bucket["submeshes_complete"] and mesh["submeshes_complete"]:
                bucket.update(mesh)
            if bucket.get("bounds") is None and mesh.get("bounds"):
                bucket["bounds"] = mesh["bounds"]
            _add_counts(bucket, kind, detail)

    for pass_item in passes:
        pass_item.pop("_signature", None)
    stats["render_passes"] = len(passes)
    stats["shaders"] = len(shader_map)
    stats["textures"] = len(texture_map)
    stats["meshes"] = len(mesh_map)
    stats["render_targets"] = len(target_map)
    declared_complete = document.get("details_complete")
    if declared_complete is None:
        declared_complete = stats["detail_count"] == stats["event_count"]
    stats["details_complete"] = bool(declared_complete) and stats["detail_count"] == len(events)

    warnings = []
    missing = stats["event_count"] - stats["detail_count"]
    if missing > 0:
        warnings.append(
            "{} of {} events have no FrameDebugger detail; pass/resource analysis is partial".format(
                missing, stats["event_count"]
            )
        )
    if document.get("warning"):
        warnings.append(str(document["warning"]))

    def sorted_rows(mapping):
        return sorted(
            mapping.values(),
            key=lambda row: (
                -(row.get("draws") or 0),
                -(row.get("events") or 0),
                row.get("name") or "",
            ),
        )

    document["analysis"] = {
        "version": FRAME_ANALYSIS_VERSION,
        "stats": stats,
        "missing_detail_indices": missing_detail_indices,
        "passes": passes,
        "shaders": sorted_rows(shader_map),
        "render_targets": sorted_rows(target_map),
        "textures": sorted_rows(texture_map),
        "meshes": sorted_rows(mesh_map),
        "warnings": warnings,
        "limitations": list(LIMITATIONS),
    }
    document["analysis_version"] = FRAME_ANALYSIS_VERSION
    return document
