# -*- encoding: utf-8 -*-
"""Detail widget for one PerfCattle GPU capture document or GpuCapture."""
from __future__ import annotations

import json
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHeaderView,
    QLabel,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from perfcattle.desktop import i18n
from perfcattle.desktop.widgets.geometry_preview import GeometryPreview
from perfcattle.desktop.model_utils import format_int as _fmt_int
from perfcattle.gpu.schema import capture_thumbnail_info, summarize_capture
from perfcattle.gpu.store import resolve_thumbnail_path

_MISSING = "--"
_THUMBNAIL_PLACEHOLDER = "无缩略图"
_THUMBNAIL_MAX_WIDTH = 480
_THUMBNAIL_MAX_HEIGHT = 220



def _fmt_duration(value):
    if value is None or isinstance(value, bool):
        return _MISSING
    try:
        number = float(value)
    except (TypeError, ValueError):
        return _MISSING
    if number >= 1_000_000:
        return "{:.3f} ms".format(number / 1_000_000.0)
    if number >= 1_000:
        return "{:.3f} µs".format(number / 1_000.0)
    return "{:.0f} ns".format(number)


def _fmt_counts(counts):
    if not isinstance(counts, dict) or not counts:
        return _MISSING
    parts = [
        "{}={}".format(str(key), _fmt_int(value))
        for key, value in sorted(counts.items())
    ]
    return ", ".join(parts) if parts else _MISSING


def _fmt_details(details, limit=220):
    if not isinstance(details, dict) or not details:
        return _MISSING
    try:
        text = json.dumps(details, ensure_ascii=False, default=str)
    except Exception:
        text = str(details)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _make_table(parent=None):
    table = QTableWidget(0, 0, parent)
    table.setEditTriggers(QAbstractItemView.NoEditTriggers)
    table.setSelectionBehavior(QAbstractItemView.SelectRows)
    table.setSelectionMode(QAbstractItemView.SingleSelection)
    table.setAlternatingRowColors(True)
    table.verticalHeader().setVisible(False)
    return table


def _fill_table(table, headers, rows):
    table.clearContents()
    table.setColumnCount(len(headers))
    table.setHorizontalHeaderLabels([str(item) for item in headers])
    table.setRowCount(len(rows))
    for row_index, row in enumerate(rows):
        for column, value in enumerate(row[: len(headers)]):
            table.setItem(
                row_index,
                column,
                QTableWidgetItem("" if value is None else str(value)),
            )
    header = table.horizontalHeader()
    header.setSectionResizeMode(QHeaderView.Interactive)
    header.setStretchLastSection(True)
    table.resizeColumnsToContents()


def _extract_gpu_timings(events):
    """Map draw event index -> GPU time (ns); returns (map, frame_total_ns)."""
    timings = {}
    frame_total = 0.0
    if not isinstance(events, list):
        return timings, frame_total
    for event in events:
        if not isinstance(event, dict) or event.get("kind") != "gpu_timings":
            continue
        details = event.get("details")
        if not isinstance(details, dict):
            continue
        for row in details.get("results") or []:
            if isinstance(row, (list, tuple)) and len(row) == 2:
                try:
                    timings[int(row[0])] = float(row[1])
                except (TypeError, ValueError):
                    continue
        try:
            frame_total = float(details.get("frame_gpu_time_ns") or 0)
        except (TypeError, ValueError):
            frame_total = 0.0
    return timings, frame_total


def _is_capture_like(data) -> bool:
    return any(
        hasattr(data, name)
        for name in ("capture_dir", "json_path", "summary")
    ) and hasattr(data, "events")


def _document_from_capture(capture) -> dict:
    summary = getattr(capture, "summary", None)
    events = getattr(capture, "events", None)
    resources = getattr(capture, "resources", None)
    warnings = getattr(capture, "warnings", None)
    replay = getattr(capture, "replay", None)
    document = {
        "format": "perfcattle-gpu-capture",
        "api": getattr(capture, "api", "") or "",
        "complete": bool(getattr(capture, "complete", False)),
        "events": list(events) if isinstance(events, (list, tuple)) else [],
        "resources": list(resources) if isinstance(resources, (list, tuple)) else [],
        "warnings": list(warnings) if isinstance(warnings, (list, tuple)) else [],
    }
    if isinstance(summary, dict):
        # Preserve frame metadata / precomputed counts when available.
        if summary.get("frame_index") is not None or summary.get("frame_duration_ns") is not None:
            document["frame"] = {
                "index": summary.get("frame_index", 0) or 0,
                "begin_ns": 0,
                "end_ns": summary.get("frame_duration_ns", 0) or 0,
            }
        document["_precomputed_summary"] = dict(summary)
    if isinstance(replay, dict):
        # ``replay`` may be the exported replay document (capture fields +
        # top-level "replay") or just the replay section itself.
        if isinstance(replay.get("replay"), dict):
            document["replay"] = replay["replay"]
        else:
            document["replay"] = replay
    thumbnail = getattr(capture, "thumbnail", None)
    if isinstance(thumbnail, dict):
        document["thumbnail"] = dict(thumbnail)
    elif isinstance(summary, dict) and isinstance(summary.get("thumbnail"), dict):
        document["thumbnail"] = dict(summary["thumbnail"])
    capture_dir = getattr(capture, "capture_dir", "")
    if capture_dir:
        document["_capture_dir"] = str(capture_dir)
    return document


class GpuCaptureDetail(QWidget):
    """Render a GPU capture's summary, events, resources and replay notes."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("gpuCaptureDetail")
        self.error = ""
        self.document = None
        self.summary = {}
        self.notes = []

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        self.status_label = QLabel("GPU 抓帧", self)
        self.status_label.setObjectName("gpuCaptureStatus")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        self.summary_label = QLabel("", self)
        self.summary_label.setObjectName("gpuCaptureSummary")
        self.summary_label.setWordWrap(True)
        layout.addWidget(self.summary_label)

        self.thumbnail_label = QLabel(_THUMBNAIL_PLACEHOLDER, self)
        self.thumbnail_label.setObjectName("gpuCaptureThumbnail")
        self.thumbnail_label.setAlignment(Qt.AlignCenter)
        self.thumbnail_label.setMinimumHeight(72)
        self.thumbnail_label.setMaximumHeight(_THUMBNAIL_MAX_HEIGHT)
        self.thumbnail_label.setWordWrap(True)
        layout.addWidget(self.thumbnail_label)

        self.notes_label = QLabel("", self)
        self.notes_label.setObjectName("gpuCaptureNotes")
        self.notes_label.setWordWrap(True)
        self.notes_label.setHidden(True)
        layout.addWidget(self.notes_label)

        self.tabs = QTabWidget(self)
        self.tabs.setObjectName("gpuCaptureTabs")
        layout.addWidget(self.tabs, 1)

        self.event_detail_table = _make_table(self)
        self.event_detail_table.setObjectName("gpuEventDetailTable")
        self.geometry_preview = GeometryPreview(self)
        self.geometry_preview.setObjectName("gpuGeometryPreview")
        self.geometry_preview.setWordWrap(True)
        layout.addWidget(self.event_detail_table)
        layout.addWidget(self.geometry_preview)

        self.events_table = _make_table(self.tabs)
        self.events_table.setObjectName("gpuEventsTable")
        self.resources_table = _make_table(self.tabs)
        self.resources_table.setObjectName("gpuResourcesTable")
        self.counters_table = _make_table(self)
        self.counters_table.setObjectName("gpuCountersTable")
        self.buffers_table = _make_table(self.tabs)
        self.buffers_table.setObjectName('gpuBuffersTable')
        self.events_table.currentCellChanged.connect(self._show_event_detail)
        self.tables = {
            'buffers': self.buffers_table,
            "events": self.events_table,
            "resources": self.resources_table,
            "counters": self.counters_table,
        }
        self.tabs.addTab(self.events_table, "GPU 事件")
        self.tabs.addTab(self.resources_table, "GPU 资源")
        self.tabs.addTab(self.buffers_table, 'Buffer')

        self.clear()

    # --------------------------------------------------------------- public

    def clear(self):
        self.error = ""
        self.document = None
        self.summary = {}
        self.notes = []
        self.thumbnail = None
        self.thumbnail_pixmap = None
        self.status_label.setText("GPU 抓帧")
        self.summary_label.setText("")
        self.notes_label.setText("")
        self.notes_label.setHidden(True)
        self._clear_thumbnail()
        self._fill_empty_tables()

    def _clear_thumbnail(self):
        self.thumbnail = None
        self.thumbnail_pixmap = None
        self.thumbnail_label.setPixmap(QPixmap())
        self.thumbnail_label.setText(_THUMBNAIL_PLACEHOLDER)
        self.thumbnail_label.setToolTip("")

    def _set_thumbnail_pixmap(self, pixmap, metadata=None):
        if pixmap is None or pixmap.isNull():
            self._clear_thumbnail()
            return
        scaled = pixmap.scaled(
            _THUMBNAIL_MAX_WIDTH,
            _THUMBNAIL_MAX_HEIGHT,
            Qt.KeepAspectRatio,
            Qt.SmoothTransformation,
        )
        self.thumbnail = dict(metadata) if isinstance(metadata, dict) else None
        self.thumbnail_pixmap = pixmap
        self.thumbnail_label.setText("")
        self.thumbnail_label.setPixmap(scaled)
        if self.thumbnail:
            self.thumbnail_label.setToolTip(
                "{} ({}×{}, {})".format(
                    self.thumbnail.get("file", ""),
                    self.thumbnail.get("width", "?"),
                    self.thumbnail.get("height", "?"),
                    self.thumbnail.get("format", "?"),
                )
            )

    def _render_thumbnail(self, document, capture_dir="", thumbnail_path=""):
        metadata = capture_thumbnail_info(document)
        if metadata is None:
            self._clear_thumbnail()
            return
        try:
            path = None
            if capture_dir:
                path = resolve_thumbnail_path(capture_dir, metadata)
            elif thumbnail_path:
                candidate = Path(str(thumbnail_path))
                if candidate.is_file() and not candidate.is_symlink():
                    path = candidate
            if path is None:
                self._clear_thumbnail()
                return
            fmt = metadata["format"]
            if fmt == "rgba8":
                width = int(metadata["width"])
                height = int(metadata["height"])
                needed = width * height * 4
                raw = path.read_bytes()
                if needed <= 0 or len(raw) < needed:
                    self._clear_thumbnail()
                    return
                image = QImage(
                    raw[:needed],
                    width,
                    height,
                    width * 4,
                    QImage.Format_RGBA8888,
                )
                if image.isNull():
                    self._clear_thumbnail()
                    return
                pixmap = QPixmap.fromImage(image.copy())
            elif fmt == "png":
                pixmap = QPixmap(str(path))
            else:
                self._clear_thumbnail()
                return
            if pixmap.isNull():
                self._clear_thumbnail()
                return
            self._set_thumbnail_pixmap(pixmap, metadata)
        except Exception:
            self._clear_thumbnail()

    def _show_event_detail(self, row):
        event = self._events[row] if 0 <= row < len(self._events) else {}
        details = event.get('details') if isinstance(event.get('details'), dict) else {}
        geometry = details.get('geometry') if isinstance(details.get('geometry'), dict) else {}
        self.geometry_preview.set_geometry(geometry)
        rows = [(key, value) for key, value in details.items() if key != 'geometry']
        for key, value in geometry.items():
            if isinstance(value, list):
                rows.append((key + f' ({len(value)})', value[:32]))
            else:
                rows.append((key, value))
        _fill_table(self.event_detail_table, ['字段', '值'], rows)

    def _fill_empty_tables(self):
        self._events = []
        self._show_event_detail(-1)
        self.buffers_table.setRowCount(0)
        _fill_table(self.events_table, ["#", "Kind", "名称", "CPU 时间 (ns)", "GPU 耗时", "详情"], [])
        _fill_table(
            self.resources_table,
            ["ID", "Kind", "名称", "格式", "宽", "高", "长度", "详情"],
            [],
        )
        _fill_table(self.counters_table, ["计数器", "值 (每帧)"], [])
        index = self.tabs.indexOf(self.counters_table)
        if index >= 0:
            self.tabs.removeTab(index)

    def show_error(self, message):
        self.error = str(message)
        self.document = None
        self.summary = {}
        self.notes = []
        self.summary_label.setText("")
        self.notes_label.setText("")
        self.notes_label.setHidden(True)
        self._clear_thumbnail()
        self._fill_empty_tables()
        self.status_label.setText("GPU 抓帧失败: {}".format(self.error))

    def set_document(self, data, capture_dir=None):
        self.clear()
        if not isinstance(data, dict):
            self.show_error("无效的 GPU 抓帧数据")
            return
        try:
            resolved_dir = capture_dir
            if (
                "format" not in data
                and "events" in data
                and "resources" in data
                and "summary" in data
            ):
                # GpuCapture.to_dict()-shaped mapping.
                mapping = dict(data)
                precomputed = (
                    mapping.get("summary")
                    if isinstance(mapping.get("summary"), dict)
                    else None
                )
                replay_value = mapping.get("replay")
                if isinstance(replay_value, dict) and isinstance(
                    replay_value.get("replay"), dict
                ):
                    replay_value = replay_value["replay"]
                document = {
                    "format": "perfcattle-gpu-capture",
                    "api": mapping.get("api", ""),
                    "complete": bool(mapping.get("complete", False)),
                    "events": list(mapping.get("events") or []),
                    "resources": list(mapping.get("resources") or []),
                    "warnings": list(mapping.get("warnings") or []),
                    "replay": replay_value,
                }
                if precomputed:
                    document["_precomputed_summary"] = dict(precomputed)
                if isinstance(mapping.get("thumbnail"), dict):
                    document["thumbnail"] = dict(mapping["thumbnail"])
                if not resolved_dir:
                    resolved_dir = (
                        mapping.get("_capture_dir")
                        or mapping.get("capture_dir")
                        or None
                    )
            else:
                document = dict(data)
                if not resolved_dir:
                    resolved_dir = (
                        document.get("_capture_dir")
                        or document.get("capture_dir")
                        or None
                    )
            self._render(document, capture_dir=resolved_dir)
        except Exception as exc:
            self.show_error(
                "无法渲染 GPU 抓帧: {}: {}".format(type(exc).__name__, exc)
            )

    def set_capture(self, capture):
        self.clear()
        if capture is None:
            self.show_error("缺少 GPU 抓帧数据")
            return
        if isinstance(capture, dict):
            self.set_document(capture)
            return
        if not _is_capture_like(capture):
            self.show_error("无效的 GPU 抓帧对象")
            return
        try:
            capture_dir = getattr(capture, "capture_dir", "") or ""
            thumbnail_path = getattr(capture, "thumbnail_path", "") or ""
            self._render(
                _document_from_capture(capture),
                capture_dir=capture_dir,
                thumbnail_path=thumbnail_path,
            )
        except Exception as exc:
            self.show_error(
                "无法渲染 GPU 抓帧: {}: {}".format(type(exc).__name__, exc)
            )

    # ------------------------------------------------------------- rendering

    def _render(self, document: dict, capture_dir=None, thumbnail_path=""):
        self.error = ""
        replay_value = document.get("replay")
        if isinstance(replay_value, dict) and isinstance(
            replay_value.get("replay"), dict
        ):
            document = {**document, "replay": replay_value["replay"]}
        self.document = document
        precomputed = document.get("_precomputed_summary")
        try:
            summary = summarize_capture(document)
        except Exception:
            summary = {
                "api": document.get("api"),
                "complete": document.get("complete") is True,
                "event_count": len(document.get("events") or []),
                "event_counts": {},
                "draw_count": 0,
                "dispatch_count": 0,
                "resource_count": len(document.get("resources") or []),
                "resource_counts": {},
                "warning_count": len(document.get("warnings") or []),
                "frame_duration_ns": None,
            }
        if isinstance(precomputed, dict):
            merged = dict(summary)
            for key, value in precomputed.items():
                if value is not None and (key not in merged or merged[key] in (None, {})):
                    merged[key] = value
            summary = merged
        self.summary = summary

        events = document.get("events")
        events = events if isinstance(events, list) else []

        api = summary.get("api") or document.get("api") or _MISSING
        complete = summary.get("complete")
        items = [
            "API: {}".format(api if api not in (None, "") else _MISSING),
            "完成: {}".format("是" if complete else "否"),
            "帧耗时: {}".format(_fmt_duration(summary.get("frame_duration_ns"))),
            "事件: {} ({})".format(
                _fmt_int(summary.get("event_count")),
                _fmt_counts(summary.get("event_counts")),
            ),
            "Draw: {}".format(_fmt_int(summary.get("draw_count"))),
            "Dispatch: {}".format(_fmt_int(summary.get("dispatch_count"))),
            "资源: {} ({})".format(
                _fmt_int(summary.get("resource_count")),
                _fmt_counts(summary.get("resource_counts")),
            ),
            "警告: {}".format(_fmt_int(summary.get("warning_count"))),
        ]
        if summary.get("primitive_count"):
            items.append("图元: {}".format(_fmt_int(summary.get("primitive_count"))))
        if summary.get("draw_kind_counts"):
            items.append(
                "Draw 类型: {}".format(_fmt_counts(summary.get("draw_kind_counts")))
            )
        if summary.get("shader_count"):
            items.append(
                "Shader: {} (源码 {})".format(
                    _fmt_int(summary.get("shader_count")),
                    _fmt_int(summary.get("shader_source_count")),
                )
            )
        draw_timings, frame_gpu_total = _extract_gpu_timings(events)
        if draw_timings:
            total_ns = frame_gpu_total or sum(draw_timings.values())
            items.append(
                "GPU 耗时: 帧 {:.2f} ms · {} 个 draw".format(
                    total_ns / 1e6, len(draw_timings)
                )
            )
        frame_counters = document.get("frame_gpu_counters")
        if not isinstance(frame_counters, dict) or not frame_counters:
            frame_counters = summary.get("frame_gpu_counters")
        if isinstance(frame_counters, dict) and frame_counters:
            preferred = (
                "shader_invocations_per_pixel",
                "early_z_rejection_pct",
                "texture_fetch_per_pixel",
                "l2_read_mb",
                "l2_write_mb",
            )
            parts = []
            for key in preferred:
                value = frame_counters.get(key)
                if value is None:
                    continue
                unit = "%" if key.endswith("_pct") else ""
                parts.append(
                    "{}: {}{}".format(key, _fmt_int(value), unit)
                )
            if parts:
                items.append("帧 GPU 计数: " + " · ".join(parts[:4]))
        if isinstance(document.get("replay"), dict):
            supported = document["replay"].get("supported")
            items.append(
                "回放: {}".format(
                    "支持" if supported else "不支持"
                )
            )
        self.summary_label.setText(" | ".join(items))

        # Notes: capture warnings plus replay limitations / thumbnail status.
        notes = []
        warnings = document.get("warnings")
        if isinstance(warnings, list):
            notes.extend(str(item) for item in warnings if item)
        replay = document.get("replay")
        if isinstance(replay, dict):
            if replay.get("supported") is False:
                notes.append("GPU 回放: 不支持 (仅导出捕获事件与资源)")
            unsupported = replay.get("unsupported")
            if isinstance(unsupported, list) and unsupported:
                notes.append(
                    "不支持的操作: {}".format(", ".join(str(i) for i in unsupported))
                )
            replay_warnings = replay.get("warnings")
            if isinstance(replay_warnings, list):
                notes.extend(str(item) for item in replay_warnings if item)
            if (
                "thumbnail" in replay
                and replay.get("thumbnail") is None
                and capture_thumbnail_info(document) is None
            ):
                notes.append(
                    "缩略图: 无 (该 API 暂不支持缩略图，或缩略图捕获/读取失败)"
                )
        self.notes = notes
        self.notes_label.setText("\n".join(notes))
        self.notes_label.setHidden(not bool(notes))

        self._render_thumbnail(
            document,
            capture_dir=capture_dir or "",
            thumbnail_path=thumbnail_path,
        )

        event_rows = []
        event_tooltips = []
        headers = ["#", "Kind", "名称", "时间 (ns)", "详情"]
        if draw_timings:
            headers = ["#", "Kind", "名称", "CPU 时间 (ns)", "GPU 耗时", "详情"]
        for position, event in enumerate(events):
            if not isinstance(event, dict):
                continue
            gpu_time = draw_timings.get(_fmt_int(event.get("index", position)))
            gpu_text = _fmt_duration(gpu_time) if gpu_time is not None else (
                "--" if draw_timings else _MISSING
            )
            row = [
                _fmt_int(event.get("index", position)),
                str(event.get("kind") or ""),
                str(event.get("name") or _MISSING),
                _fmt_int(event.get("timestamp_ns")),
            ]
            if draw_timings:
                row.append(gpu_text)
            row.append(_fmt_details(event.get("details")))
            event_rows.append(row)
            details = event.get("details")
            event_tooltips.append(
                _fmt_details(details, limit=8000)
                if isinstance(details, dict) and details
                else ""
            )
        _fill_table(self.events_table, headers, event_rows)
        self._events = [event for event in events if isinstance(event, dict)]
        if self._events:
            self._show_event_detail(0)
        tooltip_column = 5 if draw_timings else 4
        for row, tooltip in enumerate(event_tooltips):
            if not tooltip:
                continue
            item = self.events_table.item(row, tooltip_column)
            if item is not None:
                item.setToolTip(tooltip)

        resources = document.get("resources")
        resources = resources if isinstance(resources, list) else []
        resource_rows = []
        for resource in resources:
            if not isinstance(resource, dict):
                continue
            resource_rows.append(
                [
                    _fmt_int(resource.get("id")),
                    str(resource.get("kind") or ""),
                    str(resource.get("name") or _MISSING),
                    str(resource.get("format") or _MISSING),
                    _fmt_int(resource.get("width")),
                    _fmt_int(resource.get("height")),
                    _fmt_int(resource.get("length")),
                    _fmt_details(resource.get("details"), limit=110),
                ]
            )
        _fill_table(
            self.resources_table,
            ["ID", "Kind", "名称", "格式", "宽", "高", "长度", "详情"],
            resource_rows,
        )
        resource_entries = [r for r in resources if isinstance(r, dict)]
        _fill_table(self.buffers_table, ['ID', 'Kind', '名称', '长度', '详情'], [
            [r.get('id'), r.get('kind'), r.get('name'), r.get('length'), r.get('details')]
            for r in resource_entries if 'buffer' in str(r.get('kind')).lower()
            and 'framebuffer' not in str(r.get('kind')).lower()])
        for row, resource in enumerate(resource_entries):
            details = resource.get("details")
            if isinstance(details, dict) and details:
                tooltip = _fmt_details(details, limit=8000)
                item = self.resources_table.item(min(row, self.resources_table.rowCount() - 1), 7)
                if item is not None:
                    item.setToolTip(tooltip)
        frame_counters = document.get("frame_gpu_counters")
        if not isinstance(frame_counters, dict) or not frame_counters:
            frame_counters = summary.get("frame_gpu_counters")
        if isinstance(frame_counters, dict) and frame_counters:
            rows = sorted(frame_counters.items())
            _fill_table(
                self.counters_table,
                ["计数器", "值 (每帧)"],
                [[str(key), _fmt_int(value)] for key, value in rows],
            )
            if self.counters_table.parent() is None:
                self.tabs.insertTab(1, self.counters_table, "GPU 计数")
        elif self.tabs.indexOf(self.counters_table) >= 0:
            self.tabs.removeTab(self.tabs.indexOf(self.counters_table))
        self.status_label.setText(
            "{} · {} · {} · {}".format(
                i18n.tr("GPU 抓帧", "GPU Capture"),
                api if api not in (None, "") else _MISSING,
                i18n.tr("{} 事件", "{} events").format(len(event_rows)),
                i18n.tr("{} 资源", "{} resources").format(len(resource_rows)),
            )
        )
        i18n.apply_language(self)
