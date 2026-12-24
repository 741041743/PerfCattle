# -*- encoding: utf-8 -*-
"""Detail widget for one PerfCattle GPU capture document or GpuCapture."""
from __future__ import annotations

import json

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

from perfcattle.gpu.schema import summarize_capture

_MISSING = "--"


def _fmt_int(value):
    if value is None or isinstance(value, bool):
        return _MISSING
    try:
        return str(int(value))
    except (TypeError, ValueError):
        return _MISSING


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
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(6)

        self.status_label = QLabel("GPU 抓帧", self)
        self.status_label.setObjectName("gpuCaptureStatus")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        self.summary_label = QLabel("", self)
        self.summary_label.setObjectName("gpuCaptureSummary")
        self.summary_label.setWordWrap(True)
        layout.addWidget(self.summary_label)

        self.notes_label = QLabel("", self)
        self.notes_label.setObjectName("gpuCaptureNotes")
        self.notes_label.setWordWrap(True)
        self.notes_label.setHidden(True)
        layout.addWidget(self.notes_label)

        self.tabs = QTabWidget(self)
        self.tabs.setObjectName("gpuCaptureTabs")
        layout.addWidget(self.tabs, 1)

        self.events_table = _make_table(self.tabs)
        self.events_table.setObjectName("gpuEventsTable")
        self.resources_table = _make_table(self.tabs)
        self.resources_table.setObjectName("gpuResourcesTable")
        self.tables = {
            "events": self.events_table,
            "resources": self.resources_table,
        }
        self.tabs.addTab(self.events_table, "GPU 事件")
        self.tabs.addTab(self.resources_table, "GPU 资源")

        self.clear()

    # --------------------------------------------------------------- public

    def clear(self):
        self.error = ""
        self.document = None
        self.summary = {}
        self.notes = []
        self.status_label.setText("GPU 抓帧")
        self.summary_label.setText("")
        self.notes_label.setText("")
        self.notes_label.setHidden(True)
        self._fill_empty_tables()

    def _fill_empty_tables(self):
        _fill_table(self.events_table, ["#", "Kind", "名称", "时间 (ns)", "详情"], [])
        _fill_table(
            self.resources_table,
            ["ID", "Kind", "名称", "格式", "宽", "高", "长度"],
            [],
        )

    def show_error(self, message):
        self.error = str(message)
        self.document = None
        self.summary = {}
        self.notes = []
        self.summary_label.setText("")
        self.notes_label.setText("")
        self.notes_label.setHidden(True)
        self._fill_empty_tables()
        self.status_label.setText("GPU 抓帧失败: {}".format(self.error))

    def set_document(self, data):
        self.clear()
        if not isinstance(data, dict):
            self.show_error("无效的 GPU 抓帧数据")
            return
        try:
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
            else:
                document = dict(data)
            self._render(document)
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
            self._render(_document_from_capture(capture))
        except Exception as exc:
            self.show_error(
                "无法渲染 GPU 抓帧: {}: {}".format(type(exc).__name__, exc)
            )

    # ------------------------------------------------------------- rendering

    def _render(self, document: dict):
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
            if "thumbnail" in replay and replay.get("thumbnail") is None:
                notes.append("缩略图: 无 (capture format v1 不存储像素数据)")
        self.notes = notes
        self.notes_label.setText("\n".join(notes))
        self.notes_label.setHidden(not bool(notes))

        events = document.get("events")
        events = events if isinstance(events, list) else []
        event_rows = []
        for position, event in enumerate(events):
            if not isinstance(event, dict):
                continue
            event_rows.append(
                [
                    _fmt_int(event.get("index", position)),
                    str(event.get("kind") or ""),
                    str(event.get("name") or _MISSING),
                    _fmt_int(event.get("timestamp_ns")),
                    _fmt_details(event.get("details")),
                ]
            )
        _fill_table(
            self.events_table,
            ["#", "Kind", "名称", "时间 (ns)", "详情"],
            event_rows,
        )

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
                ]
            )
        _fill_table(
            self.resources_table,
            ["ID", "Kind", "名称", "格式", "宽", "高", "长度"],
            resource_rows,
        )
        self.status_label.setText(
            "GPU 抓帧 · {} · {} 事件 · {} 资源".format(
                api if api not in (None, "") else _MISSING,
                len(event_rows),
                len(resource_rows),
            )
        )
