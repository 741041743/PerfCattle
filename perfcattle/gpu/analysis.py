"""Render-structure analysis for GPU capture documents.

The GLES layer records draw events, bound program/framebuffer/viewport and
the render state at each draw. This module turns that flat event stream into
practical summaries (draw kinds, primitive estimates, top programs, render
targets, shader/program metadata) so reviews do not have to re-implement the
same aggregation for every capture.
"""
from __future__ import annotations

from typing import Any


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _safe_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return value


def _primitive_count(details: dict) -> int:
    """Estimate primitives from draw event details (best effort)."""
    if not isinstance(details, dict):
        return 0
    indexed = details.get("indexed") is True
    count = _safe_int(
        details.get("index_count" if indexed else "vertex_count"), 0
    )
    if count <= 0:
        count = _safe_int(details.get("count"), 0)
    if count <= 0:
        return 0
    mode = _safe_int(details.get("primitive_mode"), 0)
    if mode == 0x0004:  # GL_TRIANGLES
        primitives = count // 3
    elif mode in (0x0005, 0x0006):  # TRIANGLE_STRIP / FAN
        primitives = max(count - 2, 0)
    elif mode in (0x000C, 0x000D):  # adjacency triangles
        primitives = max((count - 6) // 2, 0)
    elif mode == 0x0001:  # GL_LINES
        primitives = count // 2
    elif mode in (0x0002, 0x0003):  # LINE_LOOP / STRIP
        primitives = count if mode == 0x0002 else max(count - 1, 0)
    elif mode in (0x000A, 0x000B):  # adjacency lines
        primitives = max(count - 1, 0)
    else:
        primitives = count
    instances = _safe_int(details.get("instance_count"), 1)
    if instances <= 0:
        return 0
    return primitives * instances


def _extract_gpu_timings(events: list) -> tuple[dict, list]:
    """Collect per-draw GPU times from "gpu_timings" events.

    Returns ``(draw_timings, frame_gpu_times)`` where ``draw_timings`` maps
    draw event indices to GPU execution times in nanoseconds and
    ``frame_gpu_times`` lists the per-frame totals.
    """
    draw_timings: dict[int, float] = {}
    frame_gpu_times: list[float] = []
    for event in events:
        if not isinstance(event, dict) or event.get("kind") != "gpu_timings":
            continue
        details = event.get("details")
        details = details if isinstance(details, dict) else {}
        for row in details.get("results") or []:
            if isinstance(row, (list, tuple)) and len(row) == 2:
                index = _safe_int(row[0], -1)
                value = _safe_int(row[1], 0)
                if index >= 0 and value > 0:
                    draw_timings[index] = float(value)
        total = _safe_int(details.get("frame_gpu_time_ns"), 0)
        if total > 0:
            frame_gpu_times.append(float(total))
    return draw_timings, frame_gpu_times


def capture_draw_analysis(events: Any, resources: Any) -> dict:
    """Derive render-structure statistics from capture events/resources."""
    events = events if isinstance(events, list) else []
    resources = resources if isinstance(resources, list) else []
    draw_timings, frame_gpu_times = _extract_gpu_timings(events)
    resource_by_id = {}
    for resource in resources:
        if isinstance(resource, dict) and _is_int(resource.get("id")):
            resource_by_id[resource["id"]] = resource
    draw_events = [
        event
        for event in events
        if isinstance(event, dict) and event.get("kind") == "draw"
    ]
    draw_kind_counts: dict[str, int] = {}
    api_counts: dict[str, int] = {}
    indexed = instanced = indirect = indirect_unknown = 0
    index_total = vertex_total = instance_total = primitive_total = 0
    render_state = {
        "blend": 0,
        "depth_test": 0,
        "depth_write": 0,
        "depth_no_write": 0,
        "cull_face": 0,
        "stencil_test": 0,
        "scissor_test": 0,
        "polygon_offset_fill": 0,
    }
    program_stats: dict[int, dict] = {}
    target_stats: dict[tuple, dict] = {}
    for event in draw_events:
        details = event.get("details")
        details = details if isinstance(details, dict) else {}
        kind = str(details.get("draw_kind") or "unknown")
        draw_kind_counts[kind] = draw_kind_counts.get(kind, 0) + 1
        name = str(event.get("name") or "draw")
        api_counts[name] = api_counts.get(name, 0) + 1
        if details.get("indexed") is True:
            indexed += 1
        if details.get("instanced") is True:
            instanced += 1
        if details.get("indirect") is True:
            indirect += 1
            if details.get("indirect_args_known") is False:
                indirect_unknown += 1
        index_total += max(_safe_int(details.get("index_count"), 0), 0)
        vertex_total += max(_safe_int(details.get("vertex_count"), 0), 0)
        instance_total += max(_safe_int(details.get("instance_count"), 1), 0)
        primitives = _primitive_count(details)
        primitive_total += primitives
        state = details.get("render_state")
        if isinstance(state, dict):
            if state.get("blend") is True:
                render_state["blend"] += 1
            if state.get("depth_test") is True:
                render_state["depth_test"] += 1
            if "depth_mask" in state:
                if state.get("depth_mask") is True:
                    render_state["depth_write"] += 1
                else:
                    render_state["depth_no_write"] += 1
            for key in ("cull_face", "stencil_test", "scissor_test"):
                if state.get(key) is True:
                    render_state[key] += 1
            if state.get("polygon_offset_fill") is True:
                render_state["polygon_offset_fill"] += 1
        program_id = details.get("program")
        if _is_int(program_id):
            entry = program_stats.setdefault(
                program_id,
                {
                    "program": program_id,
                    "draws": 0,
                    "primitives": 0,
                    "instances": 0,
                },
            )
            entry["draws"] += 1
            entry["primitives"] += primitives
            entry["instances"] += max(
                _safe_int(details.get("instance_count"), 1), 0
            )
        viewport = details.get("viewport")
        framebuffer = details.get("framebuffer")
        if isinstance(viewport, list) and len(viewport) == 4:
            width = max(_safe_int(viewport[2], 0), 0)
            height = max(_safe_int(viewport[3], 0), 0)
        else:
            width = height = 0
        target_key = (_safe_int(framebuffer, 0), width, height)
        target = target_stats.setdefault(
            target_key,
            {
                "framebuffer": _safe_int(framebuffer, 0),
                "width": width,
                "height": height,
                "draws": 0,
                "primitives": 0,
            },
        )
        target["draws"] += 1
        target["primitives"] += primitives
    draw_gpu_times: list[dict] = []
    gpu_time_total = 0.0
    for event in draw_events:
        index = _safe_int(event.get("index"), -1)
        gpu_time = draw_timings.get(index)
        if gpu_time is None:
            continue
        gpu_time_total += gpu_time
        details = event.get("details")
        details = details if isinstance(details, dict) else {}
        draw_gpu_times.append(
            {
                "event_index": index,
                "gpu_time_ns": gpu_time,
                "name": str(event.get("name") or "draw"),
                "program": details.get("program"),
                "framebuffer": details.get("framebuffer"),
                "viewport": details.get("viewport"),
            }
        )
    draw_gpu_times.sort(key=lambda item: -item["gpu_time_ns"])
    programs = []
    for program_id, entry in program_stats.items():
        resource = resource_by_id.get(program_id) or {}
        details = resource.get("details")
        details = details if isinstance(details, dict) else {}
        shaders = details.get("shaders")
        programs.append(
            {
                **entry,
                "name": str(
                    resource.get("name") or "program_{}".format(program_id)
                ),
                "gl_name": details.get("gl_name"),
                "shader_count": len(shaders) if isinstance(shaders, list) else 0,
            }
        )
    programs.sort(
        key=lambda item: (-item["draws"], -item["primitives"], item["program"])
    )
    render_targets = sorted(
        target_stats.values(),
        key=lambda item: (-item["draws"], -item["primitives"], -item["width"]),
    )
    shader_count = 0
    shader_source_count = 0
    program_count = 0
    program_linked_count = 0
    geometry_coverage = {"complete": 0, "partial": 0, "unavailable": 0}
    for event in draw_events:
        details = event.get("details")
        details = details if isinstance(details, dict) else {}
        geometry = details.get("geometry")
        status = geometry.get("status") if isinstance(geometry, dict) else "unavailable"
        if status not in geometry_coverage:
            status = "unavailable"
        geometry_coverage[status] += 1
    for resource in resources:
        if not isinstance(resource, dict):
            continue
        kind = resource.get("kind")
        details = resource.get("details")
        details = details if isinstance(details, dict) else {}
        if kind == "shader":
            shader_count += 1
            if isinstance(details.get("source"), str) and details.get("source"):
                shader_source_count += 1
        elif kind == "program":
            program_count += 1
            if isinstance(details.get("shaders"), list):
                program_linked_count += 1
    return {
        "draw_kind_counts": draw_kind_counts,
        "draw_api_counts": api_counts,
        "indexed_draw_count": indexed,
        "instanced_draw_count": instanced,
        "indirect_draw_count": indirect,
        "indirect_unknown_args_count": indirect_unknown,
        "index_count_total": index_total,
        "vertex_count_total": vertex_total,
        "instance_count_total": instance_total,
        "primitive_count": primitive_total,
        "render_state_draw_counts": render_state,
        "top_programs": programs[:20],
        "render_targets": render_targets[:20],
        "shader_count": shader_count,
        "shader_source_count": shader_source_count,
        "program_count": program_count,
        "program_linked_count": program_linked_count,
        "gpu_timed_draw_count": len(draw_gpu_times),
        "gpu_time_ns_total": gpu_time_total,
        "gpu_frame_time_ns": frame_gpu_times,
        "top_gpu_draws": draw_gpu_times[:20],
        "geometry_coverage": geometry_coverage,
    }
