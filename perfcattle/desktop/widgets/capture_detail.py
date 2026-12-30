"""Detail widget for one Unity FrameDebugger or memory-profiler capture."""
from __future__ import annotations

import json
import os
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHeaderView,
    QLabel,
    QLineEdit,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from perfcattle.desktop import i18n
from perfcattle.desktop.widgets.geometry_preview import GeometryPreview
from perfcattle.desktop.model_utils import format_int as _fmt_int
from perfcattle.desktop.widgets.gpu_capture_detail import GpuCaptureDetail
from perfcattle.gpu.schema import (
    CAPTURE_FORMAT,
    CAPTURE_SIDECAR_FILENAME,
    load_capture_json,
    require_valid_capture,
    validate_capture_files,
)
from perfcattle.gpu.store import resolve_capture_file
from perfcattle.report.captures import capture_path, capture_data, frame_summary
from perfcattle.report.unified_frames import (
    load_unified_frame,
    resolve_unified_file,
)
from perfcattle.unity.frame_analysis import analyze_frame_debugger
from perfcattle.unity.unified_capture import UNIFIED_FRAME_FORMAT

_MISSING = "--"
SEEK_TIME_TOLERANCE_SECONDS = 0.05



def _fmt_bytes(value):
    if value is None or isinstance(value, bool):
        return _MISSING
    try:
        number = float(value)
    except (TypeError, ValueError):
        return _MISSING
    magnitude = abs(number)
    if magnitude >= 1024 * 1024 * 1024:
        return "{:.2f} GB".format(number / (1024 ** 3))
    if magnitude >= 1024 * 1024:
        return "{:.2f} MB".format(number / (1024 ** 2))
    if magnitude >= 1024:
        return "{:.2f} KB".format(number / 1024.0)
    return "{:.0f} B".format(number)


def _fmt_value(value, key=""):
    if value is None:
        return _MISSING
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (int, float)):
        if key.endswith("_bytes"):
            return _fmt_bytes(value)
        if key.endswith("_kb"):
            return "{} KB".format(value)
        if abs(float(value) - round(float(value))) < 1e-9:
            return str(int(round(float(value))))
        return "{:.3f}".format(float(value)).rstrip("0").rstrip(".")
    if isinstance(value, (dict, list, tuple)):
        try:
            text = json.dumps(value, ensure_ascii=False, default=str)
        except Exception:
            text = str(value)
        return text if len(text) <= 180 else text[:177] + "..."
    return str(value)


def _fmt_bounds(bounds):
    if not isinstance(bounds, dict):
        return _MISSING
    minimum = bounds.get("min")
    maximum = bounds.get("max")

    def vector(values):
        if not isinstance(values, (list, tuple)):
            return None
        return "(" + ", ".join(_fmt_value(item) for item in values) + ")"

    lo, hi = vector(minimum), vector(maximum)
    if lo and hi:
        return "min{} max{}".format(lo, hi)
    return lo or hi or _MISSING


def _join_list(values):
    if not isinstance(values, (list, tuple)):
        return _MISSING
    parts = [str(item) for item in values if item not in (None, "")]
    return ", ".join(parts) if parts else _MISSING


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
            text = value if isinstance(value, str) else _fmt_value(value)
            table.setItem(row_index, column, QTableWidgetItem(text))
    header = table.horizontalHeader()
    header.setSectionResizeMode(QHeaderView.Interactive)
    header.setStretchLastSection(True)
    table.resizeColumnsToContents()


class CaptureAccessError(ValueError):
    """Raised when a capture is missing or outside the report scene."""


def _report_value(report, name, default=""):
    if report is None:
        return default
    if isinstance(report, dict):
        value = report.get(name, default)
    else:
        value = getattr(report, name, default)
    return default if value is None else value


def _resolve_root(report):
    scene = str(_report_value(report, "scene", "") or "")
    path = str(_report_value(report, "path", "") or "")
    if not scene or not path:
        return None, scene
    absolute = os.path.abspath(path)
    if os.path.basename(absolute) == scene:
        return os.path.dirname(absolute), scene
    candidate = os.path.join(absolute, scene)
    if os.path.isdir(candidate):
        return absolute, scene
    return os.path.dirname(absolute), scene


def _infer_kind(data):
    if data.get("format") == UNIFIED_FRAME_FORMAT:
        return "unified"
    if data.get("format") == CAPTURE_FORMAT:
        return "gpu"
    if data.get("format") == "perfcattle-frame-debugger" or isinstance(
        data.get("events"), list
    ):
        return "frame"
    if any(
        key in data
        for key in (
            "memory_stats",
            "native_allocations",
            "native_objects",
            "memory_labels",
            "system_memory",
        )
    ) or isinstance(data.get("capture"), dict):
        return "memory"
    return "frame"


def load_capture(report, name, loader=None):
    """Resolve and load one capture without touching Qt widgets.

    Safe to run on a worker thread: it only reads files and returns
    ``(kind, data, path)``. Missing or out-of-root captures raise
    :class:`CaptureAccessError`; parse/loader errors propagate unchanged.
    """
    name = str(name or "")
    root, scene = _resolve_root(report)
    unity_path = capture_path(root, scene, name) if root and scene else None
    gpu_path = None
    unified_path = None
    if unity_path is None and root and scene:
        try:
            gpu_path = resolve_capture_file(os.path.join(root, scene), name)
        except Exception:
            gpu_path = None
        if gpu_path is None:
            try:
                unified_path = resolve_unified_file(
                    os.path.join(root, scene), name
                )
            except Exception:
                unified_path = None
    path = unity_path if unity_path is not None else gpu_path
    if path is None:
        path = unified_path
    if path is None:
        raise CaptureAccessError("无法访问抓取文件: {}".format(name))
    if unified_path is not None:
        data = load_unified_frame(os.path.join(root, scene), name)
        kind = "unified"
    elif loader is not None:
        loaded = loader(report, name)
        if isinstance(loaded, tuple) and len(loaded) == 2:
            kind, data = loaded
        else:
            kind, data = None, loaded
        if isinstance(data, dict) and not kind:
            kind = _infer_kind(data)
    elif gpu_path is not None:
        data = load_capture_json(gpu_path)
        require_valid_capture(data)
        sidecar_doc = None
        sidecar_path = gpu_path.parent / CAPTURE_SIDECAR_FILENAME
        if sidecar_path.is_file() and not sidecar_path.is_symlink():
            try:
                sidecar_doc = load_capture_json(sidecar_path)
            except Exception:
                sidecar_doc = None
        file_errors = validate_capture_files(gpu_path.parent, sidecar_doc)
        if sidecar_doc is not None and data.get("complete") != sidecar_doc.get("complete"):
            file_errors.append(
                "capture sidecar complete flag does not match the loaded capture"
            )
        if file_errors:
            raise CaptureAccessError(
                "GPU 抓取文件无效或不完整: {}".format("; ".join(file_errors))
            )
        kind = "gpu"
    else:
        kind, data = capture_data(path)
    return kind, data, path


def _within_directory(path, directory):
    if not path or not directory:
        return False
    try:
        dir_real = os.path.realpath(str(directory))
        target_real = os.path.realpath(str(path))
        return os.path.commonpath([dir_real, target_real]) == dir_real
    except (OSError, ValueError):
        return False


class CaptureDetail(QWidget):
    """Render one capture's summary, tables, preview and event list.

    Loading resolves the capture safely inside the report scene directory and
    runs the existing :func:`perfcattle.report.captures.capture_data` loader so
    frame documents receive the native FrameDebugger analysis. Missing,
    corrupt, or out-of-root captures are reported as inline error text and
    never raise.
    """

    def __init__(self, parent=None, loader=None):
        super().__init__(parent)
        self.setObjectName("captureDetail")
        self._loader = loader
        self._report = None
        self._name = None
        self._root = None
        self._scene = None
        self.kind = None
        self.document = None
        self.error = ""
        self.summary = {}
        self.tables = {}
        self.event_count = 0
        self.unified_unity_detail = None
        self.unified_gpu_detail = None
        self.current_event_index = None
        self.current_time = None
        self._event_meta = []

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        self.status_label = QLabel("请选择抓取文件", self)
        self.status_label.setObjectName("captureStatus")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        self.position_label = QLabel("", self)
        self.position_label.setObjectName("capturePositionLabel")
        self.position_label.setWordWrap(True)
        self.position_label.setHidden(True)
        layout.addWidget(self.position_label)

        self.summary_label = QLabel("", self)
        self.summary_label.setObjectName("captureSummary")
        self.summary_label.setWordWrap(True)
        layout.addWidget(self.summary_label)

        self.preview_meta_label = QLabel("", self)
        self.preview_meta_label.setObjectName("capturePreviewMeta")
        self.preview_meta_label.setHidden(True)
        layout.addWidget(self.preview_meta_label)

        self.preview_label = QLabel(self)
        self.preview_label.setObjectName("capturePreview")
        self.preview_label.setAlignment(Qt.AlignCenter)
        self.preview_label.setMaximumHeight(360)
        self.preview_label.setHidden(True)
        layout.addWidget(self.preview_label)

        self.notes_label = QLabel("", self)
        self.notes_label.setObjectName("captureNotes")
        self.notes_label.setWordWrap(True)
        self.notes_label.setHidden(True)
        layout.addWidget(self.notes_label)

        self.event_search = QLineEdit(self)
        self.event_search.setObjectName("captureEventSearch")
        self.event_search.setPlaceholderText("搜索事件路径、Mesh、纹理名…")
        self.event_search.textChanged.connect(self._filter_event_rows)
        layout.addWidget(self.event_search)

        self.event_detail_table = _make_table(self)
        self.event_detail_table.setObjectName("captureEventDetailTable")
        self.geometry_preview = GeometryPreview(self)
        self.geometry_preview.setObjectName("captureGeometryPreview")
        self.geometry_preview.setWordWrap(True)
        layout.addWidget(self.event_detail_table)
        layout.addWidget(self.geometry_preview)

        self.tabs = QTabWidget(self)
        self.tabs.setObjectName("captureTabs")
        layout.addWidget(self.tabs, 1)

        self.gpu_detail = GpuCaptureDetail(self)
        self.gpu_detail.setObjectName("captureGpuDetail")
        self.gpu_detail.setHidden(True)
        layout.addWidget(self.gpu_detail, 1)

        self.clear()

    # --------------------------------------------------------------- public

    def clear(self):
        self.kind = None
        self.document = None
        self.error = ""
        self.summary = {}
        self.event_count = 0
        self.unified_unity_detail = None
        self.unified_gpu_detail = None
        self.current_event_index = None
        self.current_time = None
        self._event_meta = []
        self.position_label.setText("")
        self.position_label.setHidden(True)
        self._report = None
        self._name = None
        self._root = None
        self._scene = None
        self.status_label.setText("请选择抓取文件")
        self.summary_label.setText("")
        self.event_search.clear()
        _fill_table(self.event_detail_table, ["字段", "值"], [])
        self.geometry_preview.set_geometry(None)
        self.preview_label.clear()
        self.preview_label.setHidden(True)
        self.preview_meta_label.setText("")
        self.preview_meta_label.setHidden(True)
        self.notes_label.setText("")
        self.notes_label.setHidden(True)
        self.gpu_detail.clear()
        self.gpu_detail.setHidden(True)
        self._clear_tabs()

    @property
    def loader(self):
        return self._loader

    def has_error(self):
        return bool(self.error)

    def show_loading(self, name):
        """Show a pending state while the capture loads on a worker thread."""
        self.clear()
        self._name = str(name or "")
        self.status_label.setText("正在加载抓取: {}".format(self._name or "…"))

    def show_error(self, message):
        """Public error display for asynchronous load failures."""
        self._show_error(message)

    @staticmethod
    def _event_time_info(event):
        """Return ``(seconds, clock_domain)`` for an event timestamp."""
        if not isinstance(event, dict):
            return None, ""
        explicit = str(
            event.get("clock_domain") or event.get("time_domain") or ""
        ).strip().lower()
        if explicit in ("report", "relative", "scene", "timeline"):
            domain = "report"
        elif explicit:
            domain = "device"
        else:
            domain = "device"
        for key in ("report_time", "relative_time"):
            value = event.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                try:
                    return float(value), "report"
                except (TypeError, ValueError, OverflowError):
                    pass
        timestamp_ns = event.get("timestamp_ns")
        if isinstance(timestamp_ns, (int, float)) and not isinstance(timestamp_ns, bool):
            try:
                return float(timestamp_ns) / 1e9, domain
            except (TypeError, ValueError, OverflowError):
                pass
        for key in ("time_seconds", "time", "timestamp"):
            value = event.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                try:
                    return float(value), domain
                except (TypeError, ValueError, OverflowError):
                    continue
        return None, ""

    @staticmethod
    def _event_time_seconds(event):
        value, _domain = CaptureDetail._event_time_info(event)
        return value

    @staticmethod
    def _normalize_clock_domain(value):
        text = str(value or "report").strip().lower()
        if text in ("report", "relative", "scene", "timeline"):
            return "report"
        if text in ("device", "gpu", "unity", "clock"):
            return "device"
        return text

    @staticmethod
    def _as_event_index(value):
        if value is None or isinstance(value, bool):
            return None
        try:
            return int(str(value).strip())
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _as_time(value):
        if value is None or isinstance(value, bool):
            return None
        try:
            result = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if result != result or result in (float("inf"), float("-inf")):
            return None
        return result

    def _event_table(self):
        if self.kind == "gpu":
            return getattr(self.gpu_detail, "events_table", None)
        if self.kind == "frame":
            return self.tables.get("events")
        return None

    def _find_event_row(self, event_index=None, time=None, *, clock_domain="report", match_time=True):
        if event_index is not None:
            for meta in self._event_meta:
                if meta.get("index") == event_index:
                    return meta.get("row")
            table = self._event_table()
            if table is not None:
                for row in range(table.rowCount()):
                    item = table.item(row, 0)
                    if item is None:
                        continue
                    if self._as_event_index(item.text()) == event_index:
                        return row
        if time is not None and match_time:
            best_row = None
            best_diff = None
            for meta in self._event_meta:
                if meta.get("clock_domain") != clock_domain:
                    continue
                row_time = meta.get("time")
                if row_time is None:
                    continue
                diff = abs(float(row_time) - time)
                if best_diff is None or diff < best_diff:
                    best_diff = diff
                    best_row = meta.get("row")
            if (
                best_row is not None
                and best_diff is not None
                and best_diff <= SEEK_TIME_TOLERANCE_SECONDS
            ):
                return best_row
        return None

    def _select_event_row(self, row):
        table = self._event_table()
        if table is None or row is None or row < 0 or row >= table.rowCount():
            return False
        if self.kind == 'frame' and table.isRowHidden(row):
            self.event_search.clear()
        table.setCurrentCell(row, 0)
        table.selectRow(row)
        item = table.item(row, 0)
        if item is not None:
            table.scrollToItem(item, QAbstractItemView.PositionAtCenter)
        if self.kind == "gpu":
            inner_tabs = getattr(self.gpu_detail, "tabs", None)
            if inner_tabs is not None:
                inner_index = inner_tabs.indexOf(table)
                if inner_index >= 0:
                    inner_tabs.setCurrentIndex(inner_index)
        index = self.tabs.indexOf(table)
        if index >= 0:
            self.tabs.setCurrentIndex(index)
        return True

    def _update_position_label(
        self,
        event_index=None,
        time=None,
        matched=True,
        *,
        side=None,
        note=None,
    ):
        parts = []
        if side:
            parts.append(i18n.translate_text(side))
        if event_index is not None:
            parts.append(
                "{}: #{}".format(i18n.translate_text("事件"), event_index)
            )
        if time is not None:
            parts.append(
                "{}: {} {}".format(
                    i18n.translate_text("当前定位"),
                    "{:.3f}".format(float(time)).rstrip("0").rstrip("."),
                    i18n.translate_text("秒"),
                )
            )
        if not matched:
            parts.append(i18n.translate_text("未匹配事件"))
        if note:
            parts.append(i18n.translate_text(note))
        text = " · ".join(parts)
        self.position_label.setText(text)
        self.position_label.setHidden(not bool(text))

    def _seek_unified(
        self,
        index,
        timestamp,
        *,
        side=None,
        clock_domain="report",
        match_time=True,
    ):
        side_key = str(side or "").strip().lower()
        if side_key in ("unified", "unified_frame"):
            side_key = ""
        details = {
            "unity": self.unified_unity_detail,
            "gpu": self.unified_gpu_detail,
        }
        if side_key:
            targets = [(side_key, details.get(side_key))]
        else:
            targets = [
                ("unity", self.unified_unity_detail),
                ("gpu", self.unified_gpu_detail),
            ]
        matched = []
        for name, detail in targets:
            if detail is None or getattr(detail, "kind", None) is None:
                continue
            ok = detail.seek_event(
                event_index=index,
                time=timestamp,
                clock_domain=clock_domain,
                match_time=match_time,
            )
            if ok:
                matched.append((name, detail))
        chosen = None
        note = None
        side_label = None
        if side_key:
            side_label = "Unity 侧" if side_key == "unity" else "GPU 侧"
            if matched:
                chosen = matched[0]
            target_detail = details.get(side_key)
            if target_detail is not None:
                tab_index = self.tabs.indexOf(target_detail)
                if tab_index >= 0:
                    self.tabs.setCurrentIndex(tab_index)
        elif len(matched) == 1:
            chosen = matched[0]
            side_label = "Unity 侧" if chosen[0] == "unity" else "GPU 侧"
        elif len(matched) > 1:
            chosen = matched[0]
            side_label = "Unity + GPU"
            note = "按序号近似定位"
            tab_index = self.tabs.indexOf(chosen[1])
            if tab_index >= 0:
                self.tabs.setCurrentIndex(tab_index)
        if chosen is not None:
            detail = chosen[1]
            if detail.current_event_index is not None:
                index = detail.current_event_index
            if detail.current_time is not None:
                timestamp = detail.current_time
        self.current_event_index = index
        self.current_time = timestamp
        self._update_position_label(
            index,
            timestamp,
            matched=bool(matched),
            side=side_label,
            note=note,
        )
        return bool(matched)

    def seek_event(
        self,
        event_index=None,
        time=None,
        *,
        time_seconds=None,
        side=None,
        clock_domain="report",
        match_time=True,
    ):
        """Select the event row matching ``event_index`` or ``time``.

        Time matching only compares events from the requested ``clock_domain``
        (default ``report``); device timestamps such as GPU ``timestamp_ns`` are
        never silently treated as report-relative seconds. Updates
        ``current_event_index``/``current_time`` and the visible position label
        even when no table row can be matched.
        """
        if time is None and time_seconds is not None:
            time = time_seconds
        index = self._as_event_index(event_index)
        timestamp = self._as_time(time)
        clock_domain = self._normalize_clock_domain(clock_domain)
        if self.kind == "unified":
            return self._seek_unified(
                index,
                timestamp,
                side=side,
                clock_domain=clock_domain,
                match_time=match_time,
            )
        row = self._find_event_row(
            index,
            timestamp,
            clock_domain=clock_domain,
            match_time=match_time,
        )
        if row is not None:
            table = self._event_table()
            if table is not None and row < len(self._event_meta):
                meta = self._event_meta[row]
                if meta.get("index") is not None:
                    index = meta.get("index")
                if timestamp is None and meta.get("time") is not None:
                    timestamp = meta.get("time")
            matched = self._select_event_row(row)
            self.current_event_index = index
            self.current_time = timestamp
            self._update_position_label(index, timestamp, matched=matched)
            return matched
        self.current_event_index = index
        self.current_time = timestamp
        self._update_position_label(index, timestamp, matched=False)
        return False

    def select_event(self, event_index=None, time=None, **kwargs):
        return self.seek_event(event_index=event_index, time=time, **kwargs)

    def seek_to(self, event_index=None, time=None, **kwargs):
        return self.seek_event(event_index=event_index, time=time, **kwargs)

    def seek(self, time=None, event_index=None, **kwargs):
        return self.seek_event(event_index=event_index, time=time, **kwargs)

    @staticmethod
    def _report_value(report, name, default=""):
        return _report_value(report, name, default)

    def _resolve_root(self, report):
        return _resolve_root(report)

    def _resolve_path(self, report, name):
        root, scene = self._resolve_root(report)
        if not root or not scene:
            return None
        return capture_path(root, scene, name)

    def set_capture(self, report, name):
        """Synchronously load and render capture ``name`` of ``report``."""
        self.clear()
        self._report = report
        self._name = str(name or "")
        try:
            self._root, self._scene = self._resolve_root(report)
            kind, data, path = load_capture(
                report, self._name, loader=self._loader
            )
            self._set_loaded(kind, data, path=path)
        except CaptureAccessError as exc:
            self._show_error(str(exc))
        except Exception as exc:
            self._show_error(
                "无法加载抓取 {}: {}: {}".format(
                    self._name, type(exc).__name__, exc
                )
            )

    @staticmethod
    def _infer_kind(data):
        return _infer_kind(data)

    def set_document(self, data, kind=None, report=None, name=None, path=None):
        """Render an already loaded capture document (no path needed)."""
        self.clear()
        try:
            if report is not None:
                self._report = report
                self._name = str(name or "")
                self._root, self._scene = self._resolve_root(report)
            if not isinstance(data, dict):
                self._show_error("无效的抓取数据")
                return
            if not kind:
                kind = _infer_kind(data)
            self._set_loaded(kind, data, path=path)
        except Exception as exc:
            self._show_error(
                "无法渲染抓取: {}: {}".format(type(exc).__name__, exc)
            )

    # -------------------------------------------------------------- rendering

    def _show_error(self, message):
        self._clear_tabs()
        self.kind = None
        self.current_event_index = None
        self.current_time = None
        self.position_label.setText("")
        self.position_label.setHidden(True)
        self.document = None
        self.summary = {}
        self.event_count = 0
        self.error = str(message)
        self.status_label.setText(self.error)
        self.summary_label.setText("")
        self.event_search.clear()
        _fill_table(self.event_detail_table, ["字段", "值"], [])
        self.geometry_preview.set_geometry(None)
        self.preview_label.clear()
        self.preview_label.setHidden(True)
        self.preview_meta_label.setText("")
        self.preview_meta_label.setHidden(True)
        self.notes_label.setText("")
        self.notes_label.setHidden(True)

    def _clear_tabs(self):
        self._event_meta = []
        self._frame_events = []
        self._search_text = []
        for widget in (self.event_search, self.event_detail_table, self.geometry_preview):
            widget.hide()
        while self.tabs.count():
            widget = self.tabs.widget(0)
            self.tabs.removeTab(0)
            widget.deleteLater()
        self.tables = {}
        self.unified_unity_detail = None
        self.unified_gpu_detail = None
        if hasattr(self, "gpu_detail"):
            self.gpu_detail.clear()
            self.gpu_detail.status_label.setVisible(True)
            self.gpu_detail.setHidden(True)
        self.summary_label.setHidden(False)
        self.tabs.setHidden(False)

    def _add_tab(self, key, title, headers, rows):
        table = _make_table(self.tabs)
        table.setObjectName("captureTable_{}".format(key))
        _fill_table(table, headers, rows)
        self.tables[key] = table
        self.tabs.addTab(table, i18n.translate_text(str(title)))
        return table

    def _set_loaded(self, kind, data, path=None):
        if not isinstance(data, dict):
            raise ValueError("capture document must be a JSON object")
        self.error = ""
        self.document = data
        self.kind = kind
        self._clear_tabs()
        if kind == "frame":
            self._render_frame(data)
        elif kind == "memory":
            self._render_memory(data)
        elif kind == "gpu":
            self._render_gpu(data, path)
        elif kind == "unified":
            self._render_unified(data, path)
        else:
            self._show_error("未知抓取类型: {}".format(kind))
            return
        labels = {
            "frame": "帧调试器",
            "memory": "内存快照",
            "gpu": "GPU 抓帧",
            "unified": "综合帧",
        }
        label = labels.get(kind, kind)
        if kind == "unified":
            sync = data.get("sync") if isinstance(data.get("sync"), dict) else {}
            label = (
                "严格综合帧"
                if sync.get("status") == "exact"
                else "普通综合帧"
            )
        self.status_label.setText(
            "{} · {}".format(
                i18n.translate_text(label),
                self._name or i18n.translate_text("当前文档"),
            )
        )
        i18n.apply_language(self)

    # ------------------------------------------------------------------ frame

    def _render_frame(self, data):
        # Analysis enriches events in place; preserve fields supplied by the archive.
        original = data.get('events') or []
        data = dict(data, events=[dict(e) if isinstance(e, dict) else e for e in original])
        analyze_frame_debugger(data)
        for event, raw in zip(data['events'], original):
            if isinstance(raw, dict):
                event.update(raw)
        analysis = data.get("analysis")
        analysis = analysis if isinstance(analysis, dict) else {}
        astats = analysis.get("stats")
        astats = astats if isinstance(astats, dict) else {}
        raw_summary = data.get("summary")
        if not isinstance(raw_summary, dict) or not raw_summary:
            try:
                raw_summary = frame_summary(data)
            except Exception:
                raw_summary = {}
        stats = dict(raw_summary)
        for key in (
            "render_passes",
            "shaders",
            "textures",
            "meshes",
            "render_targets",
            "dispatches",
            "clears",
            "draw_events",
        ):
            if stats.get(key) is None and astats.get(key) is not None:
                stats[key] = astats[key]
        for key in ("event_count", "draw_calls", "vertices", "indices", "instances"):
            if stats.get(key) is None:
                stats[key] = astats.get(key)
        self.summary = stats

        items = [
            ("事件", stats.get("event_count")),
            ("Draw Calls", stats.get("draw_calls")),
            ("顶点", stats.get("vertices")),
            ("索引", stats.get("indices")),
            ("实例", stats.get("instances")),
            ("SetPass", stats.get("setpass")),
            ("Pass 切换", stats.get("pass_switches")),
            ("Pass 分组", stats.get("render_passes")),
            ("Shader", stats.get("shaders")),
            ("纹理", stats.get("textures")),
            ("网格", stats.get("meshes")),
        ]
        self.summary_label.setText(
            " | ".join(
                "{}: {}".format(label, _fmt_int(value)) for label, value in items
            )
        )

        self._render_preview(data)
        warnings = analysis.get("warnings")
        limitations = analysis.get("limitations")
        notes = []
        missing = analysis.get('missing_detail_indices')
        if isinstance(missing, list) and missing:
            ids = ', '.join(f'#{index}' for index in missing[:16])
            notes.append('详情缺失: ' + ids + (' …' if len(missing) > 16 else ''))
        if isinstance(warnings, (list, tuple)):
            notes.extend(str(item) for item in warnings if item)
        if isinstance(limitations, (list, tuple)):
            notes.extend(str(item) for item in limitations if item)
        if notes:
            self.notes_label.setText("\n".join(notes))
            self.notes_label.setHidden(False)

        passes = analysis.get("passes") or []
        self._add_tab(
            "passes",
            "Pass 分组",
            ["Pass", "渲染目标", "尺寸", "深度", "事件", "Draws", "顶点", "清屏", "序号范围"],
            [
                [
                    item.get("name") or _MISSING,
                    item.get("render_target") or _MISSING,
                    "{}×{}".format(item.get("width"), item.get("height"))
                    if item.get("width") and item.get("height")
                    else _MISSING,
                    "有" if item.get("has_depth_texture") else _MISSING,
                    _fmt_int(item.get("events")),
                    _fmt_int(item.get("draws")),
                    _fmt_int(item.get("vertices")),
                    _fmt_int(item.get("clears")),
                    "{} – {}".format(
                        _fmt_int(item.get("first_index")),
                        _fmt_int(item.get("last_index")),
                    ),
                ]
                for item in passes
                if isinstance(item, dict)
            ],
        )

        shaders = analysis.get("shaders") or []
        self._add_tab(
            "shaders",
            "Shader",
            ["名称", "事件", "Draws", "顶点", "Passes", "关键字", "属性", "纹理"],
            [
                [
                    item.get("name") or _MISSING,
                    _fmt_int(item.get("events")),
                    _fmt_int(item.get("draws")),
                    _fmt_int(item.get("vertices")),
                    _join_list(item.get("passes")),
                    _join_list(item.get("keywords")),
                    self._format_properties(item.get("properties")),
                    _join_list(item.get("textures")),
                ]
                for item in shaders
                if isinstance(item, dict)
            ],
        )

        targets = analysis.get("render_targets") or []
        self._add_tab(
            "render_targets",
            "渲染目标",
            ["名称", "尺寸", "格式", "深度", "回缓冲", "事件", "Draws"],
            [
                [
                    item.get("name") or _MISSING,
                    "{}×{}".format(item.get("width"), item.get("height"))
                    if item.get("width") and item.get("height")
                    else _MISSING,
                    _fmt_int(item.get("format")),
                    "有" if item.get("has_depth_texture") else _MISSING,
                    "是" if item.get("is_back_buffer") else _MISSING,
                    _fmt_int(item.get("events")),
                    _fmt_int(item.get("draws")),
                ]
                for item in targets
                if isinstance(item, dict)
            ],
        )

        textures = analysis.get("textures") or []
        self._add_tab(
            "textures",
            "纹理",
            ["名称", "Shader 属性", "事件", "Draws"],
            [
                [
                    item.get("name") or _MISSING,
                    _join_list(item.get("property_names")),
                    _fmt_int(item.get("events")),
                    _fmt_int(item.get("draws")),
                ]
                for item in textures
                if isinstance(item, dict)
            ],
        )

        meshes = analysis.get("meshes") or []
        self._add_tab(
            "meshes",
            "网格",
            ["名称", "顶点", "索引", "子网格", "事件", "Draws", "包围盒"],
            [
                [
                    item.get("name") or _MISSING,
                    _fmt_int(item.get("vertex_count")),
                    _fmt_int(item.get("index_count")),
                    _fmt_int(item.get("submesh_count")),
                    _fmt_int(item.get("events")),
                    _fmt_int(item.get("draws")),
                    _fmt_bounds(item.get("bounds")),
                ]
                for item in meshes
                if isinstance(item, dict)
            ],
        )

        events = data.get("events")
        events = events if isinstance(events, list) else []
        event_rows = []
        event_meta = []
        for position, event in enumerate(events):
            if not isinstance(event, dict):
                continue
            event_time, event_domain = self._event_time_info(event)
            event_meta.append(
                {
                    "position": position,
                    "row": len(event_rows),
                    "index": self._as_event_index(event.get("index", position)),
                    "time": event_time,
                    "clock_domain": event_domain,
                }
            )
            detail = event.get("detail")
            detail = detail if isinstance(detail, dict) else {}
            kind = event.get("kind")
            if not kind:
                kind = event.get("type_name") or ""
            draw_count = event.get("draws")
            if draw_count is None:
                draw_count = detail.get("draw_call_count")
            vertices = event.get("vertices")
            if vertices is None:
                vertices = detail.get("vertex_count")
            indices = event.get("indices")
            if indices is None:
                indices = detail.get("index_count")
            instances = event.get("instances")
            if instances is None:
                instances = detail.get("instance_count")
            shader = event.get("shader")
            if not shader:
                real = detail.get("real_shader_name") or detail.get("original_shader_name")
                pass_name = detail.get("pass_name") or detail.get("pass_light_mode")
                if real and pass_name:
                    shader = "{} / {}".format(real, pass_name)
                else:
                    shader = real or ""
            mesh_name = event.get("mesh_name")
            if not mesh_name:
                mesh = event.get("mesh") or detail.get("mesh")
                mesh_name = mesh.get("name") if isinstance(mesh, dict) else ""
            event_rows.append(
                [
                    _fmt_int(event.get("index", position)),
                    str(event.get("type_name") or event.get("type") or ""),
                    str(kind or ""),
                    _fmt_int(event.get("pass")),
                    str(shader or _MISSING),
                    str(mesh_name or _MISSING),
                    _fmt_int(draw_count),
                    _fmt_int(vertices),
                    _fmt_int(indices),
                    _fmt_int(instances),
                    str(event.get("event_path") or event.get("path") or _MISSING),
                    _join_list([t.get('name') for t in event.get('texture_bindings') or [] if isinstance(t, dict)]),
                    _fmt_int(event.get('mesh_subset')),
                    _fmt_value(event.get('missing_reasons') or None),
                ]
            )
        table = self._add_tab(
            'events', '事件',
            ['#', '类型', 'Kind', 'Pass', 'Shader / Pass', 'Mesh', 'Draws', '顶点', '索引', '实例',
             '事件路径', '纹理', '子网格', '缺失原因'], event_rows,
        )
        self._event_meta = event_meta
        self.event_count = len(event_rows)
        self._frame_events = [events[m['position']] for m in event_meta]
        self._search_text = [' '.join(str(value) for _, value in self._frame_fields(e)).casefold()
                             for e in self._frame_events]
        self.tabs.setCurrentWidget(table)
        self.event_search.show()
        self.event_detail_table.show()
        self.geometry_preview.show()
        table.currentCellChanged.connect(self._show_event_detail)
        if event_rows:
            table.setCurrentCell(0, 0)

    def _filter_event_rows(self, text):
        table = self.tables.get('events')
        if self.kind != 'frame' or table is None:
            return
        query = text.strip().casefold()
        first = -1
        for row, haystack in enumerate(self._search_text):
            hidden = query not in haystack
            table.setRowHidden(row, hidden)
            if not hidden and first < 0:
                first = row
        if table.currentRow() < 0 or table.isRowHidden(table.currentRow()):
            table.setCurrentCell(first, 0)

    @staticmethod
    def _frame_fields(event):
        mesh = event.get('mesh') or {}
        rows = [('事件路径', event.get('event_path') or event.get('name') or _MISSING),
                ('Mesh', mesh.get('name') or event.get('mesh_name') or _MISSING),
                ('mesh_subset', event.get('mesh_subset'))]
        rows.extend((key, value) for key, value in mesh.items() if key not in ('name', 'submeshes'))
        rows.extend((f'子网格 #{i}', value) for i, value in enumerate(mesh.get('submeshes') or []))
        rows.extend((f'纹理 #{i}', value) for i, value in enumerate(event.get('texture_bindings') or []))
        rows.extend((f'缺失: {key}', value) for key, value in (event.get('missing_reasons') or {}).items())
        return rows

    def _show_event_detail(self, row):
        event = self._frame_events[row] if 0 <= row < len(self._frame_events) else {}
        detail = event.get('detail') or {}
        self.geometry_preview.set_geometry(detail.get('geometry'))
        rows = self._frame_fields(event) if event else []
        _fill_table(self.event_detail_table, ['字段', '值'], rows)

    @staticmethod
    def _format_properties(properties):
        if not isinstance(properties, dict):
            return _MISSING
        parts = []
        for key in ("floats", "ints", "vectors", "matrices"):
            values = properties.get(key)
            if isinstance(values, (list, tuple)) and values:
                parts.append("{}: {}".format(key, ", ".join(str(v) for v in values)))
        return " | ".join(parts) if parts else _MISSING

    def _render_preview(self, data):
        self.preview_label.clear()
        self.preview_label.setHidden(True)
        self.preview_meta_label.setText("")
        self.preview_meta_label.setHidden(True)
        preview = data.get("preview")
        if not isinstance(preview, dict) or not self._root or not self._scene:
            return
        file_name = preview.get("file")
        if not file_name:
            return
        try:
            path = capture_path(self._root, self._scene, file_name)
        except Exception:
            path = None
        if path is None or not os.path.isfile(path):
            return
        if self._root and self._scene:
            scene_dir = os.path.join(self._root, self._scene)
            if not _within_directory(str(path), scene_dir):
                return
        pixmap = QPixmap(str(path))
        if pixmap.isNull():
            return
        max_width = 720
        if pixmap.width() > max_width:
            pixmap = pixmap.scaledToWidth(max_width, Qt.SmoothTransformation)
        self.preview_label.setPixmap(pixmap)
        self.preview_label.setHidden(False)
        meta = []
        if preview.get("width") and preview.get("height"):
            meta.append("{} × {}".format(preview.get("width"), preview.get("height")))
        if preview.get("event_index") is not None:
            meta.append("事件 #{}".format(preview.get("event_index")))
        self.preview_meta_label.setText(" · ".join(meta))
        self.preview_meta_label.setHidden(not bool(meta))

    # -------------------------------------------------------------------- gpu

    # --------------------------------------------------------------- unified

    def _render_unified(self, data, path=None):
        sync = data.get("sync") if isinstance(data.get("sync"), dict) else {}
        status = str(sync.get("status") or "")
        if status not in ("exact", "unverified"):
            self._show_error("综合帧同步校验未通过")
            return
        if status != "exact":
            self.notes_label.setText(
                str(
                    sync.get("reason")
                    or "普通综合抓帧：未检测到可用的 PerfCattle Helper，未执行严格同帧校验"
                )
            )
            self.notes_label.setHidden(False)
        analysis = data.get("analysis") if isinstance(data.get("analysis"), dict) else {}
        correlation = analysis.get("correlation") if isinstance(analysis.get("correlation"), dict) else {}
        matches = correlation.get('matches') if isinstance(correlation.get('matches'), list) else []
        unity_ref = (
            data.get("unity") if isinstance(data.get("unity"), dict) else {}
        )
        gpu_ref = data.get("gpu") if isinstance(data.get("gpu"), dict) else {}
        scene_dir = ""
        if self._root and self._scene:
            scene_dir = os.path.join(self._root, self._scene)
        elif path:
            scene_dir = os.path.dirname(
                os.path.dirname(os.path.abspath(str(path)))
            )
        if not scene_dir or not os.path.isdir(scene_dir):
            self._show_error("无法定位综合帧所在报告目录")
            return
        unity_rel = str(unity_ref.get("json") or "")
        gpu_rel = str(gpu_ref.get("capture_json") or "")
        unity_path = os.path.join(scene_dir, unity_rel)
        gpu_path = os.path.join(scene_dir, gpu_rel)
        if (
            not unity_rel
            or not gpu_rel
            or not _within_directory(unity_path, scene_dir)
            or not _within_directory(gpu_path, scene_dir)
        ):
            self._show_error("综合帧原始数据路径无效")
            return
        try:
            if not unity_path.lower().endswith('.frame-debugger.json'):
                raise ValueError('无效的 Unity 帧调试器文件')
            _, unity_doc = capture_data(Path(unity_path))
            with open(gpu_path, "r", encoding="utf-8-sig") as fp:
                gpu_doc = json.load(fp)
        except (OSError, ValueError) as exc:
            self._show_error("无法加载综合帧原始数据: {}".format(exc))
            return
        if not isinstance(unity_doc, dict) or not isinstance(gpu_doc, dict):
            self._show_error("综合帧原始数据格式无效")
            return

        report_arg = self._report
        if report_arg is None:
            report_arg = {
                "scene": os.path.basename(scene_dir),
                "path": os.path.dirname(scene_dir),
            }
        helper = (
            sync.get("helper")
            if isinstance(sync.get("helper"), dict)
            else {}
        )
        unity_sync = (
            sync.get("unity")
            if isinstance(sync.get("unity"), dict)
            else {}
        )
        gpu_sync = (
            sync.get("gpu") if isinstance(sync.get("gpu"), dict) else {}
        )
        self.summary = {
            "capture_token": data.get("capture_token"),
            "mode": sync.get("mode"),
            "status": sync.get("status"),
            "frame_hash": unity_sync.get("frame_hash"),
            "gpu_frame_index": gpu_sync.get("frame_index"),
            "api": data.get("api"),
        }
        self.summary_label.setHidden(False)
        self.summary_label.setText(
            " | ".join(
                [
                    "同帧校验: {} / {}".format(
                        _fmt_value(sync.get("status")),
                        _fmt_value(sync.get("mode")),
                    ),
                    "Unity frame_hash: {}".format(
                        _fmt_value(unity_sync.get("frame_hash"))
                    ),
                    "GPU frame: #{}".format(
                        _fmt_value(gpu_sync.get("frame_index"))
                    ),
                    "API: {}".format(_fmt_value(data.get("api"))),
                    "事件: {}".format(
                        _fmt_value(unity_sync.get("event_count"))
                    ),
                ]
            )
        )
        rows = [
            ["模式", sync.get("mode")],
            ["校验状态", sync.get("status")],
            ['事件关联', correlation.get('status') or '未采集'],
            ['关联说明', correlation.get('reason') or _MISSING],
        ]
        if sync.get("reason"):
            rows.append(["校验说明", sync.get("reason")])
        rows.extend([
            ["Capture Token", data.get("capture_token")],
            ["平台", data.get("platform")],
            ["API", data.get("api")],
            ["包名", data.get("package")],
            ["设备", data.get("device")],
            ["采集时间", data.get("created_at")],
            ["Helper 可用", helper.get("available")],
            ["Helper 已暂停", helper.get("paused")],
            ["单步次数", helper.get("step_count")],
            ["单步已确认", helper.get("step_confirmed")],
            ["Unity frame_hash", unity_sync.get("frame_hash")],
            ["Unity 事件数", unity_sync.get("event_count")],
            ["Unity 详情数", unity_sync.get("detail_count")],
            ["Unity 详情完整", unity_sync.get("details_complete")],
            ["GPU frame.index", gpu_sync.get("frame_index")],
            ["GPU 帧数", gpu_sync.get("frame_count")],
            ["GPU 完整", gpu_sync.get("complete")],
            ["GPU 帧结束事件", gpu_sync.get("end_event")],
            ["GPU 事件数", gpu_sync.get("event_count")],
        ])
        table = _make_table(self.tabs)
        table.setObjectName("captureTable_unified_sync")
        _fill_table(table, ["校验项", "值"], rows)
        self.tables = {"unified_sync": table}
        self.tabs.addTab(table, i18n.translate_text("同帧校验"))

        unity_detail = CaptureDetail(self.tabs)
        unity_detail.setObjectName("unifiedUnityDetail")
        unity_detail.set_document(
            unity_doc,
            kind="frame",
            report=report_arg,
            name=str(unity_ref.get("json") or ""),
            path=unity_path,
        )
        self.tabs.addTab(
            unity_detail, i18n.translate_text("Unity 渲染语义")
        )

        gpu_detail = CaptureDetail(self.tabs)
        gpu_detail.setObjectName("unifiedGpuDetail")
        gpu_detail.set_document(
            gpu_doc,
            kind="gpu",
            report=report_arg,
            name=str(gpu_ref.get("capture_json") or ""),
            path=gpu_path,
        )
        self.tabs.addTab(
            gpu_detail, i18n.translate_text("GPU API 时间线")
        )
        self.unified_unity_detail = unity_detail
        self.unified_gpu_detail = gpu_detail
        lookup = [{m['position']: m for m in child._event_meta} for child in (unity_detail, gpu_detail)]
        links = []
        for match in matches:
            if not isinstance(match, dict) or correlation.get('status') == 'timeline_only':
                continue
            u, g = match.get('unity_index'), match.get('gpu_index')
            if type(u) is int and type(g) is int and u in lookup[0] and g in lookup[1]:
                links.append([str(u), str(g), match.get('confidence'), match.get('mesh_name'),
                              _join_list(match.get('evidence'))])
        if links:
            mapping = self._add_tab('correlation', '事件关联（推断）',
                                    ['定位 Unity', '定位 GPU', '置信度', 'Mesh', '证据'], links)

            def locate(row, column):
                if column not in (0, 1):
                    return
                child = (unity_detail, gpu_detail)[column]
                meta = lookup[column][int(links[row][column])]
                child._select_event_row(meta['row'])
                child.current_event_index = meta['index']
                child.current_time = meta['time']
                child._update_position_label(meta['index'], meta['time'])
                self.tabs.setCurrentWidget(child)

            mapping.cellClicked.connect(locate)

            def cross_locate(side, row):
                candidates = [i for i, link in enumerate(links)
                              if lookup[side][int(link[side])]['row'] == row]
                if not candidates:
                    return
                mapping.selectRow(candidates[0])
                if len(candidates) == 1:
                    locate(candidates[0], 1 - side)
                else:
                    self.tabs.setCurrentWidget(mapping)

            for side, child in enumerate((unity_detail, gpu_detail)):
                events = child.tables['events']
                events.setToolTip('双击已关联的事件可定位到另一侧')
                events.cellDoubleClicked.connect(lambda row, col, side=side: cross_locate(side, row))
        self.tabs.setHidden(False)
        self.event_count = table.rowCount()

    def _render_gpu(self, data, path=None):
        self.tabs.setHidden(True)
        self.preview_label.clear()
        self.preview_label.setHidden(True)
        self.preview_meta_label.setText("")
        self.preview_meta_label.setHidden(True)
        self.notes_label.setText("")
        self.notes_label.setHidden(True)
        capture_dir = ""
        if path:
            try:
                capture_dir = os.path.dirname(os.path.abspath(str(path)))
            except (TypeError, ValueError, OSError):
                capture_dir = ""
        self.gpu_detail.set_document(data, capture_dir=capture_dir or None)
        # The embedded GPU detail renders its own status and summary; avoid
        # showing the same information twice inside the report detail card.
        self.summary_label.setText("")
        self.summary_label.setHidden(True)
        self.gpu_detail.status_label.setHidden(True)
        self.gpu_detail.setHidden(False)
        self.summary = dict(self.gpu_detail.summary)
        self.event_count = self.gpu_detail.events_table.rowCount()
        events = data.get("events") if isinstance(data.get("events"), list) else []
        event_meta = []
        for position, event in enumerate(events):
            if not isinstance(event, dict):
                continue
            event_time, event_domain = self._event_time_info(event)
            event_meta.append(
                {
                    "position": position,
                    "row": len(event_meta),
                    "index": self._as_event_index(event.get("index", position)),
                    "time": event_time,
                    "clock_domain": event_domain,
                }
            )
        self._event_meta = event_meta
        self.tables = {
            "events": self.gpu_detail.events_table,
            "resources": self.gpu_detail.resources_table,
            "buffers": self.gpu_detail.buffers_table,
        }

    # ----------------------------------------------------------------- memory

    def _render_memory(self, data):
        memory_stats = data.get("memory_stats")
        memory_stats = memory_stats if isinstance(memory_stats, dict) else {}
        pss = data.get("pss")
        pss = pss if isinstance(pss, dict) else None
        allocations = data.get("native_allocations")
        allocations = allocations if isinstance(allocations, dict) else {}
        native_objects = data.get("native_objects")
        native_objects = native_objects if isinstance(native_objects, dict) else {}
        system_memory = data.get("system_memory")
        system_memory = system_memory if isinstance(system_memory, dict) else {}
        capture = data.get("capture")
        capture = capture if isinstance(capture, dict) else {}

        top_allocations = allocations.get("top_allocations")
        top_allocations = top_allocations if isinstance(top_allocations, list) else []
        top_sites = allocations.get("top_allocation_sites")
        top_sites = top_sites if isinstance(top_sites, list) else []
        allocators = data.get("allocators")
        allocators = allocators if isinstance(allocators, list) else []
        object_top = native_objects.get("top")
        object_top = object_top if isinstance(object_top, list) else []
        object_types = data.get("native_object_types")
        object_types = object_types if isinstance(object_types, list) else []
        system_regions = system_memory.get("top_names")
        system_regions = system_regions if isinstance(system_regions, list) else []
        labels = data.get("memory_labels")
        labels = labels if isinstance(labels, list) else []

        stats = {
            "pss_total_kb": pss.get("total_kb") if pss else None,
            "unity_used_bytes": memory_stats.get("total_used_bytes"),
            "unity_reserved_bytes": memory_stats.get("total_reserved_bytes"),
            "graphics_used_bytes": memory_stats.get("graphics_used_bytes"),
            "allocation_count": allocations.get("allocation_count")
            if allocations.get("allocation_count") is not None
            else len(top_allocations),
            "native_object_count": native_objects.get("count")
            if native_objects.get("count") is not None
            else len(object_top),
            "memory_label_count": len(labels),
        }
        self.summary = stats
        items = [
            ("App PSS", "{} KB".format(stats["pss_total_kb"])
             if stats["pss_total_kb"] is not None else _MISSING),
            ("Unity 已用", _fmt_bytes(stats["unity_used_bytes"])),
            ("Unity 预留", _fmt_bytes(stats["unity_reserved_bytes"])),
            ("图形", _fmt_bytes(stats["graphics_used_bytes"])),
            ("原生对象", _fmt_int(stats["native_object_count"])),
            ("分配条目", _fmt_int(stats["allocation_count"])),
        ]
        self.summary_label.setText(
            " | ".join("{}: {}".format(label, value) for label, value in items)
        )

        overview_rows = []
        for key, value in memory_stats.items():
            if isinstance(value, (dict, list, tuple)):
                continue
            overview_rows.append([str(key), _fmt_value(value, key)])
        if pss is not None:
            overview_rows.append(["pss.total_kb", _fmt_value(pss.get("total_kb"), "pss_kb")])
            for key, value in pss.items():
                if key in ("total_kb", "parts_kb"):
                    continue
                if isinstance(value, (dict, list, tuple)):
                    continue
                overview_rows.append(["pss.{}".format(key), _fmt_value(value, key)])
        for key in ("platform", "unity_version", "captured_at", "scripting_backend"):
            if capture.get(key) is not None:
                overview_rows.append(["capture.{}".format(key), _fmt_value(capture.get(key))])
        if not overview_rows and data.get("warnings"):
            overview_rows.append(["warnings", _fmt_value(data.get("warnings"))])
        self._add_tab("memory_overview", "内存概览", ["项目", "值"], overview_rows)

        if top_allocations:
            self._add_dict_tab("top_allocations", "大型分配", top_allocations)
        if top_sites:
            self._add_dict_tab("top_allocation_sites", "分配站点", top_sites)
        if object_top:
            self._add_dict_tab("native_objects", "原生对象", object_top)
        if object_types:
            self._add_dict_tab("native_object_types", "原生对象类型", object_types)
        if allocators:
            self._add_dict_tab("allocators", "分配器", allocators)
        if system_regions:
            self._add_dict_tab("system_regions", "系统区域", system_regions)

        warnings = data.get("warnings")
        limitations = data.get("limitations")
        notes = []
        if isinstance(warnings, (list, tuple)):
            notes.extend(str(item) for item in warnings if item)
        if isinstance(limitations, (list, tuple)):
            notes.extend(str(item) for item in limitations if item)
        if notes:
            self.notes_label.setText("\n".join(notes))
            self.notes_label.setHidden(False)

    def _add_dict_tab(self, key, title, rows):
        if not isinstance(rows, list):
            return
        headers = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            for column in row:
                if column not in headers and len(headers) < 10:
                    headers.append(str(column))
        if not headers:
            return
        table_rows = []
        for row in rows[:200]:
            if not isinstance(row, dict):
                continue
            table_rows.append(
                [
                    _fmt_value(row.get(header), header)
                    for header in headers
                ]
            )
        self._add_tab(key, title, headers, table_rows)
